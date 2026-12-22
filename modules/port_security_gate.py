"""Live port security gate for the Core HTTP port.

Every HTTP request on the port passes this gate before any route runs.
The gate uses the existing security spine (``niblit_cyber_membrane`` and
``attack_sandbox``).  It does not add a second analyzer.

Rules
-----
1. Isolation: a client held by the attack sandbox gets 403 on every route
except the decoy ``/sandbox/chat``.
2. Method: only GET, HEAD, POST, PUT, PATCH, DELETE and OPTIONS pass.
3. Host: only loopback, tailnet hosts (``*.ts.net`` or 100.64.0.0/10) and the
hosts in ``NIBLIT_CONTROL_TRUSTED_HOSTS`` / ``NIBLIT_PORT_ALLOWED_HOSTS``
pass.  Anything else is a direct-access or DNS-rebinding attempt.
4. Path probe: traversal, null bytes, dotfiles (``.env``, ``.git``), admin
panels and scanner paths get 403 and the client is isolated.
5. Injection: the decoded request line goes through InputGuard.  A hit at
risk 0.8 or more gets 403 and the client is isolated.
6. Size: a body above ``NIBLIT_PORT_MAX_BODY`` gets 413.
7. Prompt surfaces (default ``/v1/inference/chat``): the prompt text goes
through ``chat_security_membrane.inspect_chat_input``.  A blocked prompt gets
the same answer as ``/chat``: 307 to ``/sandbox/chat``, or 429.

Switch: ``NIBLIT_PORT_GATE=off`` lets every request pass (rollback).
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import logging
import os
import re
import threading
import time
import urllib.parse
from collections import deque
from dataclasses import dataclass
from typing import Any, Deque, Dict, Optional, Tuple

from modules.loopback_guard import is_loopback_host

log = logging.getLogger("Niblit.PortSecurity")

_ALLOWED_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})
_TRUSTED_NO_CONTAIN = frozenset({"127.0.0.1", "::1", "localhost", "testclient", "testserver"})
_CHAT_PATHS = frozenset({"/chat", "/chat/stream", "/sandbox/chat"})
_CONTAINMENT_EXEMPT_PATHS = _CHAT_PATHS | frozenset({"/health", "/api/security/sandbox/release", "/healthz"})
_SANDBOX_PATH = "/sandbox/chat"
_RELEASE_PATH = "/api/security/sandbox/release"


def _trusted_no_contain(client: str) -> bool:
    value = str(client or "").strip().lower()
    return value in _TRUSTED_NO_CONTAIN or is_loopback_host(value)
_BODY_SCAN_LIMIT = 64 * 1024


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        return default


def _env_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in ("0", "off", "false", "no")


_PROBE_PATHS = re.compile(
    r"(?i)(/\.(env|git|svn|hg|aws|ssh|htpasswd|ds_store)(/|$)"
    r"|/(wp-admin|wp-login\.php|wp-content|wp-includes|xmlrpc\.php|phpmyadmin|pma|myadmin|cgi-bin"
    r"|actuator|jolokia|server-status|druid|solr|jenkins|manager/html|hnap1|boaform|console"
    r"|vendor/phpunit|eval-stdin\.php|etc/passwd|proc/self|openapi\.json|docs|redoc)(/|$|\?)"
    r"|(^|/)\.\.(/|$)|\\|%00)"
)


def _host_name(host_header: str) -> str:
    host = (host_header or "").strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    if ":" in host:
        host = host.rsplit(":", 1)[0]
    return host


def _host_allowed(host_header: str) -> bool:
    host = _host_name(host_header)
    if not host:
        return False
    if host in ("127.0.0.1", "localhost", "::1", "testserver"):
        return True
    try:
        addr = ipaddress.ip_address(host)
        if addr.is_loopback or addr in ipaddress.ip_network("100.64.0.0/10"):
            return True
    except ValueError:
        pass
    allowed = set()
    for env_name in ("NIBLIT_CONTROL_TRUSTED_HOSTS", "NIBLIT_PORT_ALLOWED_HOSTS"):
        for item in os.environ.get(env_name, "").split(","):
            if item.strip():
                allowed.add(_host_name(item))
    if host in allowed:
        return True
    return host.endswith(".ts.net")


@dataclass(frozen=True)
class PortDecision:
    allowed: bool
    status_code: int = 200
    reason: str = ""
    threat: str = ""
    retry_after: int = 0
    redirect: str = ""


class PortSecurityGate:
    """Request gate for one HTTP port.  Pure checks; no network calls."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._events: Deque[Dict[str, Any]] = deque(maxlen=300)
        self._seen = 0
        self._blocked = 0
        self._by_threat: Dict[str, int] = {}
        self._max_body = _env_int("NIBLIT_PORT_MAX_BODY", 25 * 1024 * 1024)
        surfaces = os.environ.get("NIBLIT_PORT_PROMPT_SURFACES", "/v1/inference/chat,/v1/local-inference/chat")
        self._prompt_surfaces = {p.strip() for p in surfaces.split(",") if p.strip()}

    def enabled(self) -> bool:
        return _env_flag("NIBLIT_PORT_GATE", True)

    def is_prompt_surface(self, path: str) -> bool:
        return path in self._prompt_surfaces

    @staticmethod
    def _sandbox():
        try:
            from modules.attack_sandbox import get_attack_sandbox
            return get_attack_sandbox()
        except Exception:
            return None

    @staticmethod
    def _membrane():
        try:
            from modules.niblit_cyber_membrane import get_cyber_membrane
            return get_cyber_membrane()
        except Exception:
            return None

    def _note(self, client: str, threat: str, method: str, path: str, status: int) -> None:
        with self._lock:
            self._blocked += 1
            self._by_threat[threat] = self._by_threat.get(threat, 0) + 1
            self._events.append({
                "ts": round(time.time(), 1),
                "ip_hash": hashlib.sha256(client.encode()).hexdigest()[:12],
                "threat": threat,
                "method": method,
                "path": path[:160],
                "status": status,
            })

    def _block(self, client: str, threat: str, status: int, reason: str,
               method: str, path: str, contain: bool = False,
               retry: int = 0) -> PortDecision:
        if contain and not _trusted_no_contain(client):
            sandbox = self._sandbox()
            if sandbox is not None:
                try:
                    held = sandbox.contain(client, threat, f"{method} {path}"[:200])
                    retry = retry or max(1, int(held.until - time.time()))
                except Exception:
                    log.warning("Port gate containment failed", exc_info=True)
        self._note(client, threat, method, path, status)
        log.warning("Port gate blocked %s %s %s: %s (%s)", client, method, path[:120], threat, status)
        return PortDecision(False, status, reason, threat, retry)

    def evaluate(self, *, method: str, path: str, query: str = "", host: str = "",
                 ip: str = "unknown", content_length: int = 0) -> PortDecision:
        with self._lock:
            self._seen += 1
        if not self.enabled():
            return PortDecision(True)
        client = ip or "unknown"
        m = (method or "").upper()
        p = path or "/"

        sandbox = self._sandbox()
        if sandbox is not None and p not in _CONTAINMENT_EXEMPT_PATHS and not _trusted_no_contain(client):
            held = sandbox.is_contained(client)
            if held is not None:
                retry = max(1, int(held.until - time.time()))
                return self._block(client, "port_isolated", 403,
                                   "Client is isolated by the port security gate.",
                                   m, p, retry=retry)

        if m not in _ALLOWED_METHODS:
            return self._block(client, "bad_method", 405,
                               f"Method {m} is not allowed on this port.", m, p)

        if not _host_allowed(host):
            return self._block(client, "bad_host", 421,
                               "Host header is not allowed on this port.", m, p)

        raw = f"{p}?{query}" if query else p
        decoded = raw
        for _ in range(2):
            decoded = urllib.parse.unquote(decoded)
        if "\x00" in decoded or any(ord(c) < 32 for c in decoded):
            return self._block(client, "control_chars", 400,
                               "Request path has control characters.", m, p, contain=True)
        if _PROBE_PATHS.search(decoded):
            return self._block(client, "path_probe", 403,
                               "Request path is a known exploit probe.", m, p, contain=True)

        if content_length and content_length > self._max_body:
            return self._block(client, "oversize_body", 413, "Request body is too large.", m, p)

        if p not in _CHAT_PATHS and p != _RELEASE_PATH:
            mem = self._membrane()
            if mem is None:
                return self._block(client, "security_unavailable", 503,
                                   "Security membrane is unavailable; request refused.", m, p)
            try:
                res = mem.inspect_input(
                    ip=client, command=f"{m} {decoded}",
                    skip_layers={"session", "stealth", "tracker", "integrity"},
                    ignore_categories={"ssrf"},
                )
            except Exception:
                log.warning("Port gate membrane scan failed; failing closed", exc_info=True)
                return self._block(client, "security_unavailable", 503,
                                   "Security membrane scan failed; request refused.", m, p)
            if not res.allowed:
                threat = res.threat_type or "injection"
                if threat == "firewall_block":
                    return self._block(client, threat, 429, res.reason or "Blocked by firewall.", m, p, retry=300)
                return self._block(client, threat, 403,
                                   "Request blocked by the security membrane: " + (res.reason or threat),
                                   m, p, contain=True)
        return PortDecision(True)

    def inspect_prompt_surface(self, path: str, body: bytes, ip: str, session_id: str = ""):
        """Run the prompt text of a JSON prompt surface through the chat gate."""
        from modules.chat_security_membrane import ChatGuardDecision, inspect_chat_input

        try:
            data = json.loads(body.decode("utf-8", errors="replace"))
        except ValueError:
            return ChatGuardDecision(False, "", "Prompt body is not valid JSON.", "security_unavailable", 400)
        texts = []
        if isinstance(data, dict):
            for key in ("text", "prompt", "input"):
                if isinstance(data.get(key), str):
                    texts.append(data[key])
            messages = data.get("messages")
            if isinstance(messages, list):
                for msg in messages:
                    if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                        texts.append(msg["content"])
        text = "\n".join(texts)
        if not text.strip():
            return ChatGuardDecision(True, text)
        return inspect_chat_input(text, ip=ip or "unknown", session_id=session_id or (ip or "unknown"))

    def release(self, ip: str) -> bool:
        """Remove an isolation hold and reset the firewall block for one client."""
        client = (ip or "").strip().lower() or "unknown"
        released = False
        sandbox = self._sandbox()
        if sandbox is not None:
            released = sandbox.release(client) or released
        mem = self._membrane()
        if mem is not None:
            client_hash = hashlib.sha256(client.encode()).hexdigest()[:12]
            try:
                released = mem.adaptive_firewall.release_client(client_hash) or released
            except Exception:
                log.warning("Port gate firewall release failed", exc_info=True)
        log.warning("Port gate release %s: %s", client, released)
        return released

    def status(self) -> Dict[str, Any]:
        sandbox = self._sandbox()
        contained = 0
        if sandbox is not None:
            try:
                contained = sandbox.status().get("contained_now", 0)
            except Exception:
                contained = 0
        with self._lock:
            return {
                "enabled": self.enabled(),
                "requests_seen": self._seen,
                "blocked_total": self._blocked,
                "by_threat": dict(self._by_threat),
                "contained_now": contained,
                "prompt_surfaces": sorted(self._prompt_surfaces),
                "max_body_bytes": self._max_body,
                "recent": list(self._events)[-10:],
            }


async def _send_json(send, status: int, payload: Dict[str, Any], extra: Optional[Dict[str, str]] = None) -> None:
    raw = json.dumps(payload).encode("utf-8")
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(raw)).encode())]
    for key, value in (extra or {}).items():
        headers.append((key.encode("latin-1"), str(value).encode("latin-1")))
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": raw})


async def _read_body(receive, limit: int) -> Tuple[bytes, bool, Any]:
    """Read the full body up to *limit* bytes.  Returns (body, too_big, replay_receive)."""
    chunks = bytearray()
    too_big = False
    while True:
        message = await receive()
        if message.get("type") == "http.disconnect":
            break
        chunk = message.get("body", b"") or b""
        chunks.extend(chunk)
        if len(chunks) > limit:
            too_big = True
            break
        if not message.get("more_body"):
            break
    body = bytes(chunks)
    sent = False

    async def replay():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        # After the buffered body, keep forwarding the real channel. Reporting
        # http.disconnect here made outer middleware think the client left
        # while the endpoint was still waiting on an upstream stream.
        try:
            return await receive()
        except Exception:
            return {"type": "http.disconnect"}

    return body, too_big, replay


class PortSecurityGateMiddleware:
    """ASGI middleware: port gate first, prompt-surface check for JSON prompts."""

    def __init__(self, app):
        self.app = app
        self.gate = get_port_security_gate()

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not self.gate.enabled():
            return await self.app(scope, receive, send)

        headers = {k.decode("latin-1").lower(): v.decode("latin-1")
                   for k, v in scope.get("headers", [])}
        client = scope.get("client") or ("unknown", 0)
        ip = client[0] or "unknown"
        path = scope.get("path") or "/"
        query = (scope.get("query_string") or b"").decode("latin-1")
        method = (scope.get("method") or "GET").upper()
        try:
            length = int(headers.get("content-length", "0") or 0)
        except ValueError:
            length = 0

        try:
            decision = self.gate.evaluate(method=method, path=path, query=query,
                                          host=headers.get("host", ""), ip=ip,
                                          content_length=length)
        except Exception:
            log.warning("Port gate evaluate failed; failing closed", exc_info=True)
            decision = PortDecision(False, 503, "Port security gate is unavailable.", "security_unavailable")
        if not decision.allowed:
            extra = {"retry-after": str(decision.retry_after)} if decision.retry_after else None
            return await _send_json(send, decision.status_code,
                                    {"error": "port_blocked", "threat": decision.threat,
                                     "detail": decision.reason}, extra)

        if method == "POST" and self.gate.is_prompt_surface(path):
            body, too_big, replay = await _read_body(receive, self.gate._max_body)
            if too_big:
                return await _send_json(send, 413, {"error": "port_blocked", "threat": "oversize_body",
                                                    "detail": "Request body is too large."})
            from modules.chat_security_membrane import ChatGuardDecision
            try:
                surface = self.gate.inspect_prompt_surface(path, body, ip,
                                                           headers.get("x-niblit-research-session", ""))
            except Exception:
                log.warning("Prompt surface inspection failed; failing closed", exc_info=True)
                surface = ChatGuardDecision(False, "", "Prompt security membrane is unavailable.", "security_unavailable", 503)
            if not surface.allowed:
                extra = {"location": surface.redirect} if surface.redirect else None
                return await _send_json(
                    send, surface.status_code,
                    {"reply": f"Request blocked by the security membrane: {surface.reason}.",
                     "error": "security_redirect" if surface.redirect else "security_blocked",
                     "threat": surface.threat}, extra)
            return await self.app(scope, replay, send)

        return await self.app(scope, receive, send)


_instance: Optional[PortSecurityGate] = None
_instance_lock = threading.Lock()


def get_port_security_gate() -> PortSecurityGate:
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = PortSecurityGate()
    return _instance
