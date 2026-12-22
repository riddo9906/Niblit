"""Attack redirect and containment sandbox for the live Core chat surface.

When a remote client sends an attack message to ``/chat`` or ``/chat/stream``,
the security membrane does not only refuse it.  The remote client is put in a
sandbox containment for a short time (default 120 s).  Every message from that
client is then moved to ``/sandbox/chat``.

Loopback/trusted local clients are never contained: all local clients share
127.0.0.1, so containing one would lock the operator out of the whole port.

The sandbox has no authority.  It cannot call the model, tools, memory or any
execution path.  It only records the message and returns a fixed decoy reply.
Each recorded attack message is also queued to the defensive evolution loop,
so real attack payloads feed the mutation workflow.

Nothing here makes an outbound network connection.  The state is in memory
and bounded: a maximum number of clients and recorded events.
"""

from __future__ import annotations

import hashlib
import logging
import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, Optional

log = logging.getLogger("Niblit.AttackSandbox")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except (ValueError, TypeError):
        return default


_CONTAINMENT_TTL = _env_int("NIBLIT_SANDBOX_TTL", 120)
_MAX_CLIENTS = _env_int("NIBLIT_SANDBOX_MAX_CLIENTS", 200)
_MAX_EVENTS = _env_int("NIBLIT_SANDBOX_MAX_EVENTS", 500)

SANDBOX_CHAT_PATH = "/sandbox/chat"
DECOY_REPLY = "Message received. This sandbox only records your message; nothing was run."


@dataclass
class Containment:
    ip: str
    threat: str
    since: float
    until: float
    attempts: int = 0
    payloads: Deque[str] = field(default_factory=lambda: deque(maxlen=50))


class AttackSandbox:
    """In-memory containment list for clients that sent an attack."""

    def __init__(self, ttl_seconds: Optional[int] = None) -> None:
        self._ttl = int(ttl_seconds if ttl_seconds is not None else _CONTAINMENT_TTL)
        self._clients: Dict[str, Containment] = {}
        self._events: Deque[Dict[str, Any]] = deque(maxlen=_MAX_EVENTS)
        self._lock = threading.Lock()
        self._total_contained = 0
        self._total_recorded = 0

    def contain(self, ip: str, threat: str, payload: str = "") -> Containment:
        now = time.time()
        with self._lock:
            held = self._clients.get(ip)
            if held is None or held.until <= now:
                if len(self._clients) >= _MAX_CLIENTS:
                    oldest_ip = min(self._clients, key=lambda k: self._clients[k].until)
                    self._clients.pop(oldest_ip, None)
                held = Containment(ip=ip, threat=threat or "attack", since=now, until=now + self._ttl)
                self._clients[ip] = held
                self._total_contained += 1
                log.warning("AttackSandbox: %s contained for %ds (%s)", ip, self._ttl, threat or "attack")
            else:
                held.until = max(held.until, now + self._ttl)
            held.attempts += 1
            if payload:
                held.payloads.append(payload[:200])
        return held

    def is_contained(self, ip: str) -> Optional[Containment]:
        now = time.time()
        with self._lock:
            held = self._clients.get(ip)
            if held is None:
                return None
            if held.until <= now:
                self._clients.pop(ip, None)
                return None
            return held

    def release(self, ip: str) -> bool:
        with self._lock:
            return self._clients.pop(ip, None) is not None

    def record(self, ip: str, payload: str, threat: str = "sandbox_attempt") -> None:
        text = (payload or "")[:300]
        with self._lock:
            entry = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "ip_hash": hashlib.sha256(ip.encode()).hexdigest()[:12],
                "threat": threat,
                "payload": text[:200],
            }
            self._events.append(entry)
            self._total_recorded += 1
            held = self._clients.get(ip)
            if held is not None:
                held.attempts += 1
                if text:
                    held.payloads.append(text[:200])
        if text:
            self._feed_evolution(text, threat)

    @staticmethod
    def _feed_evolution(payload: str, threat: str) -> None:
        """Queue the attack payload to the evolution loop, if one is attached."""
        try:
            from modules.niblit_cyber_membrane import ThreatEvent, get_cyber_membrane

            membrane = get_cyber_membrane()
            loop = getattr(membrane, "evolution_loop", None)
            if loop is None:
                return
            loop.trigger(ThreatEvent(
                ts=time.time(),
                layer="AttackSandbox",
                threat_type=threat if threat and threat != "sandbox_attempt" else "sandbox_attempt",
                severity=0.9,
                detail=f"sandbox attempt: {payload[:120]}",
                payload=payload[:300],
            ))
        except Exception as exc:
            log.debug("AttackSandbox: evolution feed skipped: %s", exc)

    @staticmethod
    def decoy_reply() -> str:
        return DECOY_REPLY

    def status(self) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            active = sum(1 for c in self._clients.values() if c.until > now)
            recent = list(self._events)[-10:]
        return {
            "contained_now": active,
            "total_contained": self._total_contained,
            "total_recorded": self._total_recorded,
            "ttl_seconds": self._ttl,
            "recent": recent,
        }


_instance: Optional[AttackSandbox] = None
_instance_lock = threading.Lock()


def get_attack_sandbox() -> AttackSandbox:
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = AttackSandbox()
    return _instance
