"""R27: per-principal rate limits and quotas for the external surface.

There is one counter of record for tool traffic: Core's external router. Both
transports converge there (the MCP gateway forwards every authenticated tool call
to ``/v1/external``), so MCP cannot exceed a principal's allowance by taking a
different path.

Policy comes from ``config/external_principals.json``::

    "limits": {"requests_per_minute": 120, "requests_per_day": 2000}

A principal without ``limits`` uses the environment defaults
(``NIBLIT_EXTERNAL_RATE_LIMIT_PER_MINUTE``, default 120, and
``NIBLIT_EXTERNAL_DAILY_QUOTA``, default 2000). ``0`` disables that dimension.

Counters are in-process fixed windows (one minute, one UTC day). That is
deliberate: an external connector runs against one Core, and a shared counter
store would be a second authority. The consequence is stated in the docs: a Core
restart resets the windows, so limits bound accidental or hostile bursts, not
long-term billing.

The minute window counts requests; the daily window counts *units*, so one call
costs its tool's ``quota_weight`` (``config/external_exposure.json``, default 1).
A research cycle costs far more than a status read, which is the point: the quota
reflects work done, not requests answered.

A refusal is a ``429`` carrying ``Retry-After`` and a stable code:
``rate_limited`` (minute window) or ``quota_exceeded`` (daily window).
"""

from __future__ import annotations

import math
import os
import threading
import time
from dataclasses import dataclass
from typing import Any

CONTRACT = "niblit.external-limits/1"

RATE_LIMIT_ENV = "NIBLIT_EXTERNAL_RATE_LIMIT_PER_MINUTE"
DAILY_QUOTA_ENV = "NIBLIT_EXTERNAL_DAILY_QUOTA"
DEFAULT_REQUESTS_PER_MINUTE = 120
DEFAULT_REQUESTS_PER_DAY = 2000

#: The gateway's own authorization endpoints never reach Core, so they carry
#: their own per-client window instead of the per-principal tool counter.
GATEWAY_RATE_LIMIT_ENV = "NIBLIT_MCP_RATE_LIMIT_PER_MINUTE"
DEFAULT_GATEWAY_REQUESTS_PER_MINUTE = 120

RATE_LIMITED = "rate_limited"
QUOTA_EXCEEDED = "quota_exceeded"


def _env_int(name: str, default: int) -> int:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


@dataclass(frozen=True)
class Limits:
    requests_per_minute: int
    requests_per_day: int

    def as_dict(self) -> dict[str, int]:
        return {"requests_per_minute": self.requests_per_minute,
                "requests_per_day": self.requests_per_day}


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str | None = None
    window: str | None = None
    limit: int = 0
    used: int = 0
    retry_after: int = 0

    @property
    def detail(self) -> str:
        if self.allowed:
            return ""
        if self.window == "day":
            return (f"the daily quota of {self.limit} units is exhausted; "
                    f"retry in {self.retry_after}s")
        return (f"more than {self.limit} requests in a minute; retry in "
                f"{self.retry_after}s")

    def as_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "reason": self.reason, "window": self.window,
                "limit": self.limit, "used": self.used,
                "retry_after": self.retry_after}


_lock = threading.Lock()
_windows: dict[str, dict[str, Any]] = {}


def default_limits() -> Limits:
    return Limits(_env_int(RATE_LIMIT_ENV, DEFAULT_REQUESTS_PER_MINUTE),
                  _env_int(DAILY_QUOTA_ENV, DEFAULT_REQUESTS_PER_DAY))


def gateway_limits() -> Limits:
    """The gateway's own bound: per minute only, no daily quota of its own."""
    return Limits(_env_int(GATEWAY_RATE_LIMIT_ENV,
                           DEFAULT_GATEWAY_REQUESTS_PER_MINUTE), 0)


def limits_for(principal_id: str) -> Limits:
    """A principal's declared limits, falling back to the environment defaults."""
    defaults = default_limits()
    try:
        from modules import external_identity

        declared = external_identity.policy()["principals"].get(principal_id) or {}
    except Exception:
        return defaults
    declared = declared.get("limits") if isinstance(declared, dict) else None
    if not isinstance(declared, dict):
        return defaults

    def value(key: str, fallback: int) -> int:
        raw = declared.get(key)
        if raw is None:
            return fallback
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return fallback

    return Limits(value("requests_per_minute", defaults.requests_per_minute),
                  value("requests_per_day", defaults.requests_per_day))


def _day(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def _seconds_until_utc_midnight(now: float) -> int:
    day = time.gmtime(now)
    remaining = 86400 - (day.tm_hour * 3600 + day.tm_min * 60 + day.tm_sec)
    return max(1, remaining)


def _window(identifier: str, now: float) -> dict[str, Any]:
    state = _windows.get(identifier)
    if state is None:
        state = {"minute_start": now, "minute_count": 0,
                 "day": _day(now), "day_count": 0}
        _windows[identifier] = state
    if now - float(state["minute_start"]) >= 60:
        state["minute_start"], state["minute_count"] = now, 0
    today = _day(now)
    if state["day"] != today:
        state["day"], state["day_count"] = today, 0
    return state


def check(identifier: str, *, cost: int = 1, count_request: bool = True,
          limits: Limits | None = None, now: float | None = None) -> Decision:
    """Count one request (minute window) costing ``cost`` quota units (daily).

    ``count_request=False`` charges only quota units: the router uses it to add a
    tool's weight to the unit the request already counted when it authenticated.
    """
    policy = limits or limits_for(identifier)
    units = max(0, int(cost))
    if units <= 0 and not count_request:
        return Decision(allowed=True)
    if policy.requests_per_minute <= 0 and policy.requests_per_day <= 0:
        return Decision(allowed=True)
    moment = time.time() if now is None else now
    with _lock:
        state = _window(identifier, moment)
        if count_request and policy.requests_per_minute > 0 and (
                state["minute_count"] >= policy.requests_per_minute):
            return Decision(False, RATE_LIMITED, "minute",
                            policy.requests_per_minute, state["minute_count"],
                            max(1, math.ceil(60 - (moment - state["minute_start"]))))
        if units and policy.requests_per_day > 0 and (
                state["day_count"] + units > policy.requests_per_day):
            return Decision(False, QUOTA_EXCEEDED, "day", policy.requests_per_day,
                            state["day_count"],
                            _seconds_until_utc_midnight(moment))
        if count_request:
            state["minute_count"] += 1
        state["day_count"] += units
        return Decision(True, used=state["minute_count"])


def release(identifier: str, units: int = 1) -> None:
    """Give quota units back for a call refused before it did any work."""
    amount = max(0, int(units))
    if amount <= 0:
        return
    with _lock:
        state = _window(identifier, time.time())
        state["day_count"] = max(0, state["day_count"] - amount)


def peek(identifier: str, *, limits: Limits | None = None,
         now: float | None = None) -> dict[str, Any]:
    """Current usage without counting a call (diagnostics)."""
    policy = limits or limits_for(identifier)
    moment = time.time() if now is None else now
    with _lock:
        state = _window(identifier, moment)
        minute_used, day_used = state["minute_count"], state["day_count"]
    return {**policy.as_dict(), "used_minute": minute_used, "used_day": day_used,
            "remaining_minute": (max(0, policy.requests_per_minute - minute_used)
                                 if policy.requests_per_minute else None),
            "remaining_day": (max(0, policy.requests_per_day - day_used)
                              if policy.requests_per_day else None)}


def reset() -> None:
    """Test hook: forget every window."""
    with _lock:
        _windows.clear()


__all__ = [
    "CONTRACT",
    "Decision",
    "Limits",
    "check",
    "default_limits",
    "gateway_limits",
    "limits_for",
    "peek",
    "reset",
]
