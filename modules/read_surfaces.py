"""Read-only governed surfaces for MCS cognition, MCS risk and research state.

All functions here are read-only. They call existing local read routes only:
MCS /mcs/view and /trading/risk/status, and Core's /internet/research routes.
No order, dispatch, approval or mutation path exists in this module.
"""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote

import httpx

MCS_BASE_ENV = "NIBLIT_MCS_URL"
DEFAULT_MCS_BASE = "http://127.0.0.1:8798"
CORE_BASE_ENV = "NIBLIT_CORE_URL"
DEFAULT_CORE_BASE = "http://127.0.0.1:8801"
MAX_RISK_RESPONSE_CHARS = 12000
MAX_COGNITION_RESPONSE_CHARS = 12000
MAX_RESEARCH_RESPONSE_CHARS = 16000


def _mcs_base() -> str:
    return (os.getenv(MCS_BASE_ENV) or DEFAULT_MCS_BASE).strip().rstrip("/")


def _core_base() -> str:
    return (os.getenv(CORE_BASE_ENV) or DEFAULT_CORE_BASE).strip().rstrip("/")


def _bounded(value: Any, limit: int) -> Any:
    text = str(value)
    return text[:limit]


def _request_json(method: str, url: str, *, json_body: dict[str, Any] | None = None,
                  timeout: float = 20.0) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            response = client.request(method, url, json=json_body)
    except Exception as exc:
        return {"ok": False, "status": "unavailable", "error": type(exc).__name__,
                "detail": _bounded(str(exc), 300), "url": url}
    try:
        payload = response.json()
    except ValueError:
        payload = {"raw": _bounded(response.text, 4000)}
    if isinstance(payload, dict):
        result = dict(payload)
    else:
        result = {"data": payload}
    result["http_status"] = response.status_code
    result["ok"] = 200 <= response.status_code < 300
    if not result["ok"]:
        result.setdefault("status", "error")
        result.setdefault("error", "http_error")
    return result


def mcs_market_cognition(symbol: str = "BTCUSDm", timeframe: str = "5m",
                         summarize: bool = False) -> dict[str, Any]:
    """Read one bounded MCS market-cognition view. Read-only; no order path."""
    symbol_text = str(symbol or "BTCUSDm").strip()
    timeframe_text = str(timeframe or "5m").strip()
    if not symbol_text or len(symbol_text) > 40:
        return {"ok": False, "status": "rejected", "error": "invalid_symbol",
                "read_only": True}
    if not timeframe_text or len(timeframe_text) > 8:
        return {"ok": False, "status": "rejected", "error": "invalid_timeframe",
                "read_only": True}
    payload = _request_json(
        "POST", f"{_mcs_base()}/mcs/view",
        json_body={
            "symbol": symbol_text,
            "timeframe": timeframe_text,
            "summarize": bool(summarize),
        },
        timeout=25.0,
    )
    payload["read_only"] = True
    payload["order_path"] = False
    payload["surface"] = "mcs.market_cognition"
    return payload


def mcs_risk_analysis() -> dict[str, Any]:
    """Read the MCS risk-engine status. Read-only; no order or sizing authority."""
    payload = _request_json("GET", f"{_mcs_base()}/trading/risk/status", timeout=15.0)
    payload["read_only"] = True
    payload["order_path"] = False
    payload["surface"] = "mcs.risk_analysis"
    return payload


def research_state(research_id: str = "", limit: int = 10) -> dict[str, Any]:
    """Read Core's stored internet research state. Read-only; never starts work."""
    try:
        bounded_limit = max(1, min(int(limit or 10), 25))
    except (TypeError, ValueError):
        bounded_limit = 10
    rid = str(research_id or "").strip()
    if rid:
        if len(rid) > 120:
            return {"ok": False, "status": "rejected", "error": "invalid_research_id",
                    "read_only": True}
        url = f"{_core_base()}/internet/research/{quote(rid, safe='')}"
    else:
        url = f"{_core_base()}/internet/research?limit={bounded_limit}"
    payload = _request_json("GET", url, timeout=15.0)
    payload["read_only"] = True
    payload["order_path"] = False
    payload["surface"] = "research.state"
    if not rid and payload.get("ok") and isinstance(payload.get("records"), list):
        payload["records"] = payload["records"][:bounded_limit]
    return payload


MCS_MARKET_COGNITION_SCHEMA = {
    "type": "function",
    "function": {
        "name": "mcs_market_cognition_read",
        "description": (
            "Read one bounded MCS market-cognition view for a symbol and timeframe. "
            "Read-only market cognition; never places, sizes, approves or dispatches an order."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "symbol": {"type": "string", "maxLength": 40, "default": "BTCUSDm"},
                "timeframe": {"type": "string", "maxLength": 8, "default": "5m"},
                "summarize": {"type": "boolean", "default": False},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}

MCS_RISK_ANALYSIS_SCHEMA = {
    "type": "function",
    "function": {
        "name": "mcs_risk_analysis_read",
        "description": (
            "Read the MCS risk-engine status and portfolio risk view. Read-only; "
            "never places, sizes, approves or dispatches an order."
        ),
        "parameters": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
    },
}

RESEARCH_STATE_SCHEMA = {
    "type": "function",
    "function": {
        "name": "research_state_read",
        "description": (
            "Read Core's stored research state: recent research records and status, "
            "or one research record by id. Read-only; never starts or cancels research."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "research_id": {"type": "string", "maxLength": 120, "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 25, "default": 10},
            },
            "required": [],
            "additionalProperties": False,
        },
    },
}


def register_read_surfaces(loop: Any) -> list[str]:
    """Register the read-only MCS, risk and research state tools on Core's loop."""
    handlers = (
        ("mcs_market_cognition_read",
         lambda **arguments: mcs_market_cognition(
             symbol=str(arguments.get("symbol", "BTCUSDm") or "BTCUSDm"),
             timeframe=str(arguments.get("timeframe", "5m") or "5m"),
             summarize=bool(arguments.get("summarize", False)),
         ),
         MCS_MARKET_COGNITION_SCHEMA),
        ("mcs_risk_analysis_read",
         lambda **arguments: mcs_risk_analysis(),
         MCS_RISK_ANALYSIS_SCHEMA),
        ("research_state_read",
         lambda **arguments: research_state(
             research_id=str(arguments.get("research_id", "") or ""),
             limit=arguments.get("limit", 10),
         ),
         RESEARCH_STATE_SCHEMA),
    )
    registered: list[str] = []
    for name, handler, schema in handlers:
        loop.register_capability(name, handler, schema)
        registered.append(name)
    return registered


__all__ = [
    "mcs_market_cognition",
    "mcs_risk_analysis",
    "research_state",
    "register_read_surfaces",
]
