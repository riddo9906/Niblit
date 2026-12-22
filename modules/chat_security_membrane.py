"""Security membrane gate for the live Core chat surface.

The old ``app.py`` chat route called both membranes directly.  The live Core
(``server.py``) never did.  This module is the one place where the live chat
routes (``/chat`` and ``/chat/stream``) reach the membranes, so the call and
its rules can be tested without starting the Core.

Rules
-----
* Layer A ``security_membrane``: per-client rate limit, payload size and
  command-probe streak.  A blocked request returns 429.
* Layer B ``niblit_cyber_membrane`` InputGuard: blocks a message when the
  attack risk is high (0.8 in general, 0.7 for prompt injection and SSTI).
  The ``ssrf`` and ``shell`` groups are ignored here: a chat message may name
  a local URL (http://127.0.0.1:8801) or show a code snippet with ``$(...)``,
  and neither is a URL fetch or a shell command.  A blocked request returns
  429 for a firewall block, else 400/307.
* OutputGuard: API keys and tokens in the reply are replaced with
  ``[REDACTED:<type>]`` before the reply leaves the Core.
* Text cleaning keeps the message readable: null bytes and control
  characters are removed; no HTML escaping is applied to chat text.

Membrane failures fail closed: if Layer A, Layer B or OutputGuard is
unavailable or raises, the chat surface refuses the request with a clear 503
instead of letting the message through.  The port gate's existing
``NIBLIT_PORT_GATE=off`` switch remains the only explicit rollback switch.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any

from modules.loopback_guard import is_loopback_host

log = logging.getLogger("Niblit.ChatSecurity")

CHAT_IGNORED_CATEGORIES = frozenset({"ssrf", "shell"})
_CHAT_THRESHOLD_OVERRIDES = {"prompt_injection": 0.70, "ssti": 0.70}
_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_SANDBOX_CHAT_PATH = "/sandbox/chat"


@dataclass(frozen=True)
class ChatGuardDecision:
    allowed: bool
    text: str = ""
    reason: str = ""
    threat: str = ""
    status_code: int = 200
    redirect: str = ""


def clean_chat_text(text: str) -> str:
    """Remove null bytes and control characters; keep the text readable."""
    if not isinstance(text, str):
        return ""
    return _CONTROL_CHARS.sub("", text)


def _trusted_local(client: str) -> bool:
    value = str(client or "").strip().lower()
    if value in {"localhost", "testclient", "testserver"}:
        return True
    return is_loopback_host(value)


def _membrane_failure(reason: str) -> ChatGuardDecision:
    return ChatGuardDecision(False, "", reason, "security_unavailable", 503)


def inspect_chat_input(
    text: str,
    ip: str = "unknown",
    session_id: str = "",
) -> ChatGuardDecision:
    """Run Layer A and Layer B on one chat message."""
    raw = text if isinstance(text, str) else ""
    client = ip or "unknown"
    local_client = _trusted_local(client)
    sandbox = None
    held = None
    try:
        from modules.attack_sandbox import get_attack_sandbox

        sandbox = get_attack_sandbox()
        if not local_client:
            held = sandbox.is_contained(client)
    except Exception:
        log.warning("Chat attack sandbox unavailable; failing closed", exc_info=True)
        return _membrane_failure("Attack sandbox is unavailable.")
    if held is not None:
        try:
            sandbox.record(client, raw, "contained_attempt")
        except Exception:
            log.warning("Chat attack sandbox record failed", exc_info=True)
        return ChatGuardDecision(
            False, raw, "Client is in the attack sandbox.", "sandbox_contained", 307,
            _SANDBOX_CHAT_PATH,
        )
    try:
        from modules.security_membrane import get_security_membrane

        result = get_security_membrane().inspect(ip=client, payload=raw, command=raw)
        if not result.allowed:
            log.warning("Chat security layer A blocked %s: %s", client, result.reason)
            return ChatGuardDecision(
                False, raw, f"Request blocked: {result.reason}", "rate_limit", 429
            )
    except Exception:
        log.warning("Chat security layer A unavailable; failing closed", exc_info=True)
        return _membrane_failure("Chat security layer A is unavailable.")
    try:
        from modules.niblit_cyber_membrane import get_cyber_membrane

        result = get_cyber_membrane().inspect_input(
            ip=client,
            session_id=session_id,
            command=raw,
            payload=raw,
            ignore_categories=set(CHAT_IGNORED_CATEGORIES),
        )
        threat = result.threat_type or "blocked"
        threshold = _CHAT_THRESHOLD_OVERRIDES.get(threat, 0.80)
        if not result.allowed or (result.risk_score >= threshold and threat in _CHAT_THRESHOLD_OVERRIDES):
            log.warning("Chat security layer B blocked %s: %s", client, result.reason or threat)
            if threat == "firewall_block":
                return ChatGuardDecision(False, raw, result.reason, threat, 429)
            if not local_client and sandbox is not None:
                try:
                    sandbox.contain(client, threat, raw)
                except Exception:
                    log.warning("Chat attack sandbox contain failed", exc_info=True)
                return ChatGuardDecision(
                    False, raw, result.reason or f"Input blocked: {threat} detected", threat,
                    307, _SANDBOX_CHAT_PATH,
                )
            # Loopback/trusted local clients are refused and redirected for
            # this message, but never isolated or added to the sandbox hold.
            return ChatGuardDecision(
                False, raw, result.reason or f"Input blocked: {threat} detected", threat,
                307 if sandbox is not None else 400,
                _SANDBOX_CHAT_PATH if sandbox is not None else "",
            )
    except Exception:
        log.warning("Chat security layer B unavailable; failing closed", exc_info=True)
        return _membrane_failure("Chat security membrane is unavailable.")
    return ChatGuardDecision(True, clean_chat_text(raw))


def _scrub(text: str):
    from modules.niblit_cyber_membrane import get_cyber_membrane

    clean, redacted = get_cyber_membrane().inspect_output(text)
    if redacted:
        log.warning("Chat OutputGuard redacted: %s", ",".join(redacted))
    return clean, redacted


def redact_chat_reply(response: Any) -> Any:
    """Scrub secrets from the ``reply`` of a chat response; fail closed on error."""
    from fastapi.responses import JSONResponse

    def _failure() -> JSONResponse:
        return JSONResponse(
            {"reply": "", "error": "security_unavailable",
             "detail": "OutputGuard is unavailable; the reply was withheld."},
            status_code=503,
        )

    if isinstance(response, JSONResponse):
        try:
            payload = json.loads(bytes(response.body).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return response
        if not isinstance(payload, dict) or not isinstance(payload.get("reply"), str):
            return response
        try:
            clean, redacted = _scrub(payload["reply"])
        except Exception:
            log.warning("Chat OutputGuard unavailable; failing closed", exc_info=True)
            return _failure()
        if not redacted:
            return response
        payload["reply"] = clean
        return JSONResponse(payload, status_code=response.status_code)
    if isinstance(response, dict) and isinstance(response.get("reply"), str):
        try:
            clean, redacted = _scrub(response["reply"])
        except Exception:
            log.warning("Chat OutputGuard unavailable; failing closed", exc_info=True)
            return _failure()
        if not redacted:
            return response
        updated = dict(response)
        updated["reply"] = clean
        return updated
    return response
