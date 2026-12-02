"""Core-owned, position-free MT5 account projection.

This projection deliberately does not request or inspect positions, orders,
history, account login identifiers, broker server names, or terminal paths.
"""
from __future__ import annotations

import math
from typing import Any, Mapping

CONTRACT = "niblit.mt5-account-projection/1"


def project_mt5_account(source: Mapping[str, Any]) -> dict[str, Any]:
    """Return a minimal account telemetry view without position enumeration."""
    if not isinstance(source, Mapping):
        raise TypeError("MT5 account source must be a mapping")

    status = str(source.get("status") or "ok")
    if status in {"unavailable", "error"}:
        return {
            "contract": CONTRACT,
            "status": status,
            "error": str(source.get("error") or "account_unavailable")[:240],
            "environment": "UNKNOWN",
            "positions_read": False,
            "source": "niblit_core_mt5_account_projection",
        }

    classification = str(source.get("classification") or "UNKNOWN").upper()
    if classification not in {"DEMO", "LIVE", "BLOCKED", "UNKNOWN"}:
        classification = "UNKNOWN"

    result: dict[str, Any] = {
        "contract": CONTRACT,
        "status": status,
        "classification": classification,
        "environment": classification,
        "positions_read": False,
        "source": "niblit_core_mt5_account_projection",
    }
    connected = source.get("connected")
    if isinstance(connected, bool):
        result["connected"] = connected
    currency = source.get("currency")
    if isinstance(currency, str) and 0 < len(currency) <= 12:
        result["currency"] = currency
    for key in ("balance", "equity", "margin_free"):
        value = source.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            number = float(value)
            if math.isfinite(number):
                result[key] = number
    leverage = source.get("leverage")
    if isinstance(leverage, int) and not isinstance(leverage, bool) and leverage > 0:
        result["leverage"] = leverage
    return result


__all__ = ["CONTRACT", "project_mt5_account"]
