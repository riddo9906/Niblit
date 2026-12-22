"""Fail-closed security guard for the local inference layer.

Uses existing Core pieces: modules/port_security_gate.py,
modules/niblit_cyber_membrane.py, modules/chat_security_membrane.py (via the
gate prompt surface) and modules/capability_registry.py (audit trail).
A missing or failing security part refuses the call with security_unavailable.
Logs never contain prompts, headers or configuration values.
"""
from __future__ import annotations

import ipaddress, json, logging
from typing import Any, Optional
from urllib.parse import urlsplit
from .contract import HarnessError

log = logging.getLogger("niblit.local_inference.security")
LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1", "testclient", "testserver"})


def _strip_host(value: str) -> str:
    host = (value or "").strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.split(":", 1)[0] if host.count(":") == 1 else host


def is_loopback_host(value: str) -> bool:
    host = _strip_host(value)
    if not host:
        return False
    if host in LOOPBACK:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_backend_url(url: str) -> str:
    raw = (url or "").strip().rstrip("/")
    p = urlsplit(raw)
    if p.scheme != "http" or not p.port or p.username or p.password \
            or p.path not in ("", "/") or p.query or p.fragment \
            or not is_loopback_host(p.hostname or ""):
        raise HarnessError(
            "non_loopback_refused",
            "local inference backends must be loopback http URLs (127.0.0.1/::1) with no credentials, path or query",
            status=400,
        )
    return raw


class SecurityGuard:
    def check_caller(self, *, client_host: str, host_header: str) -> None:
        if not is_loopback_host(client_host or ""):
            raise HarnessError("non_loopback_refused", "the local inference layer accepts loopback callers only", status=403)
        if host_header and not is_loopback_host(host_header):
            raise HarnessError("non_loopback_refused", "Host header must be loopback for the local inference layer", status=403)

    def check_input(self, *, ip: str, host: str, messages: list[dict[str, Any]], session_id: str = "") -> None:
        body = json.dumps({"messages": messages}, ensure_ascii=False).encode("utf-8")
        try:
            from modules.port_security_gate import get_port_security_gate
            gate = get_port_security_gate()
            d = gate.evaluate(method="POST", path="/v1/local-inference/chat", query="",
                              host=host or "127.0.0.1", ip=ip or "127.0.0.1", content_length=len(body))
            if not d.allowed:
                raise HarnessError("security_refused", f"port security gate refused the request: {d.reason or d.threat}", status=403)
            surface = gate.inspect_prompt_surface("/v1/local-inference/chat", body, ip or "127.0.0.1", session_id)
            if not surface.allowed:
                raise HarnessError("security_refused", f"chat security membrane refused the prompt: {surface.reason or surface.threat}", status=403)
            from modules.niblit_cyber_membrane import get_cyber_membrane
            r = get_cyber_membrane().inspect_input(
                ip=ip or "127.0.0.1", session_id=session_id or "", command="local-inference chat",
                payload={"messages": messages}, skip_layers={"session", "stealth", "tracker", "integrity"},
                ignore_categories={"ssrf"})
            if not r.allowed:
                raise HarnessError("security_refused", f"cyber membrane refused the prompt: {r.reason or r.threat_type}", status=403)
        except HarnessError:
            raise
        except Exception as exc:
            log.warning("local inference input security unavailable: %s", type(exc).__name__)
            raise HarnessError("security_unavailable", "security checks are unavailable; the local inference layer refuses the request", status=503) from None

    def scrub_output(self, text: str) -> str:
        if not isinstance(text, str) or not text:
            return ""
        try:
            from modules.niblit_cyber_membrane import get_cyber_membrane
            clean, _ = get_cyber_membrane().inspect_output(text)
            return clean if isinstance(clean, str) else ""
        except Exception as exc:
            log.warning("local inference output guard unavailable: %s", type(exc).__name__)
            raise HarnessError("security_unavailable", "output security guard is unavailable; the reply is withheld", status=503) from None

    def audit(self, *, request_id: str, backend: str, model: str, outcome: str, code: Optional[str] = None) -> None:
        detail = json.dumps({"request_id": request_id, "backend": backend, "model": model,
                             "outcome": outcome, "code": code or ""}, sort_keys=True, separators=(",", ":"))
        try:
            from modules.capability_registry import get_capability_registry
            get_capability_registry().queue_audit("core.local_inference.call", request_id, outcome, detail)
        except Exception as exc:
            log.warning("local inference audit unavailable: %s", type(exc).__name__)
            raise HarnessError("security_unavailable", "audit trail is unavailable; the local inference layer refuses the request", status=503) from None

    def status(self) -> dict[str, Any]:
        out: dict[str, Any] = {"ok": True, "fail_closed": True}
        try:
            from modules.port_security_gate import get_port_security_gate
            g = get_port_security_gate().status()
            out["port_gate"] = {"enabled": g.get("enabled"), "blocked_total": g.get("blocked_total"),
                                "requests_seen": g.get("requests_seen"), "contained_now": g.get("contained_now")}
        except Exception as exc:
            out["ok"] = False
            out["port_gate"] = {"error": type(exc).__name__}
        try:
            from modules.niblit_cyber_membrane import get_cyber_membrane
            m = get_cyber_membrane().status()
            out["cyber_membrane"] = {"firewall": m.get("firewall"), "sessions": m.get("sessions"),
                                     "tracker_observations": m.get("tracker_observations"),
                                     "evolution_loop": m.get("evolution_loop")}
        except Exception as exc:
            out["ok"] = False
            out["cyber_membrane"] = {"error": type(exc).__name__}
        return out
