"""B13: Lean quantitative analysis as one governed Core capability.

Lean already computes the evidence and ``modules.lean_analysis_client`` already
speaks its versioned contract. What was missing was *governance*: Lean analysis
was reachable from Core's market and trading-session code paths but it was not a
discoverable capability with a declared schema, an owning workspace boundary, an
audit record and one execution path.

This module adds exactly that, and nothing else:

* it does **not** re-implement any indicator, and it does not open its own HTTP
  socket — it calls the existing client;
* it does **not** introduce a second registry, permission store or dispatcher —
  the capability is registered on the same ``LlmToolLoop`` that Chat, Command
  and every workspace already use, so schema validation, the permission check
  and the audit trail are the existing ones;
* it grants no trading authority. The result is evidence; execution stays with
  Core's decision and approval path, which this capability cannot call.

Failure is a status, never a fabricated number. If Lean is unreachable, refuses
the candles or answers off-contract, the caller receives an explicit
``unavailable`` / ``rejected`` / ``invalid_response`` result naming the reason,
and the audit record says the same thing.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import time
from typing import Any, Mapping, Sequence

CAPABILITY_ID = "quant.lean_analysis"
TOOL_NAME = "run_lean_analysis"
CAPABILITY_VERSION = "1.0.0"
CONTRACT = "niblit.lean-analysis/1"
PERMISSION = "analysis:run"

# Chat and Command are the two surfaces whose purpose is to expose every
# governed capability. Every other workspace must declare the capability in
# ``modules.workspace_registry`` to be permitted; there is no second list.
GOVERNED_SURFACES = ("chat", "command")

MAX_CANDLES = 500
MAX_ALGORITHMS = 20
DEFAULT_WORKSPACE = "chat"
DEFAULT_ACTOR = "core.governed_loop"

_SYMBOL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,31}$")
_TIMEFRAME = re.compile(r"^[0-9]{1,4}[smhdw]$")
_ALGORITHM = re.compile(r"^[a-z0-9_]{1,64}$")

log = logging.getLogger("Niblit.LeanAnalysisCapability")

FUNCTION_SCHEMA: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": (
            "Run Niblit's deterministic Lean quantitative analysis over closed "
            "candles. Returns features and per-algorithm signals with algorithm "
            "versions, dataset/feature digests and evidence ids. Evidence only: "
            "it cannot place, approve or authorise an order."
        ),
        "parameters": {
            "type": "object",
            # The schema declares structure and types; the content rules below
            # (symbol/timeframe syntax, candle count, algorithm-id normalisation)
            # stay in ``_validate`` so a refusal keeps its specific, audited
            # reason. A schema-level copy would pre-empt that with a generic
            # validation message and skip the audit record.
            "properties": {
                "symbol": {"type": "string"},
                "timeframe": {"type": "string", "default": "5m"},
                "candles": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "timestamp": {"type": "number"},
                            "open": {"type": "number"},
                            "high": {"type": "number"},
                            "low": {"type": "number"},
                            "close": {"type": "number"},
                            "volume": {"type": "number", "minimum": 0},
                        },
                        "required": ["timestamp", "open", "high", "low", "close"],
                        "additionalProperties": False,
                    },
                },
                "algorithm_ids": {
                    "type": "array", "items": {"type": "string"},
                },
                "max_age_seconds": {
                    "type": "integer", "minimum": 1, "maximum": 2_592_000,
                },
                "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
            },
            "required": ["symbol", "candles"],
            "additionalProperties": False,
        },
    },
}


def allowed_workspaces() -> list[str]:
    """Workspaces that may invoke the capability, derived from the registry."""
    from modules.workspace_registry import WORKSPACES

    declared = {str(item["id"]) for item in WORKSPACES
                if CAPABILITY_ID in (item.get("capabilities") or [])}
    return sorted(declared | set(GOVERNED_SURFACES))


def governed_metadata() -> dict[str, Any]:
    return {
        "provider": "niblit.core",
        "provider_type": "native",
        "scope": "quant",
        "category": "Quantitative · Lean Algorithms",
        "keywords": ["lean", "quantitative", "technical", "indicator", "signal",
                     "analysis", "rsi", "ema", "bollinger", "supertrend", "macd"],
        "risk_class": "none",
        "side_effect_level": "read_only",
        "requires_authorization": False,
        "permissions": [PERMISSION],
        "allowed_workspaces": allowed_workspaces(),
        "version": CAPABILITY_VERSION,
        "contract": CONTRACT,
    }


def available(_core: Any = None) -> bool:
    """The capability exists only when a Lean endpoint is configured."""
    from modules import lean_analysis_client

    return lean_analysis_client.enabled()


def register(loop: Any) -> str:
    """Register the capability and its governance metadata on the given loop."""
    from modules import core_tool_runtime

    metadata = governed_metadata()
    loop.register_capability(TOOL_NAME, run_lean_analysis, FUNCTION_SCHEMA,
                             metadata=metadata)
    core_tool_runtime.GOVERNED_COMMAND_METADATA[TOOL_NAME] = {
        **metadata, "availability": available,
    }
    # Read-only analysis needs no operator grant; the declared permission is
    # still published so a policy layer can require it if that changes.
    core_tool_runtime.COMMAND_PERMISSION_ACTIONS.pop(TOOL_NAME, None)
    return TOOL_NAME


# ── request validation (refusals happen before any network call) ─────────────
def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _validate(arguments: Mapping[str, Any]) -> tuple[dict[str, Any] | None, str, dict[str, Any]]:
    """Return (payload, reason, detail). ``payload`` is None when refused."""
    if not isinstance(arguments, Mapping):
        return None, "arguments_not_an_object", {}

    symbol = arguments.get("symbol")
    if not isinstance(symbol, str) or not _SYMBOL.match(symbol.strip()):
        return None, "invalid_symbol", {"symbol": type(symbol).__name__}
    symbol = symbol.strip()

    timeframe = arguments.get("timeframe", "5m")
    if not isinstance(timeframe, str) or not _TIMEFRAME.match(timeframe):
        return None, "invalid_timeframe", {"timeframe": timeframe}

    raw_candles = arguments.get("candles")
    if not isinstance(raw_candles, (list, tuple)) or not raw_candles:
        return None, "no_candles", {}
    if len(raw_candles) > MAX_CANDLES:
        # The client truncates to the last 500 rows; truncating silently would
        # shorten the dataset the analysis claims to describe, so refuse.
        return None, "too_many_candles", {"count": len(raw_candles), "max": MAX_CANDLES}

    candles: list[dict[str, float]] = []
    previous_timestamp: float | None = None
    for index, candle in enumerate(raw_candles):
        if not isinstance(candle, Mapping):
            return None, "invalid_candle", {"index": index, "reason": "not_an_object"}
        row: dict[str, float] = {}
        for key in ("timestamp", "open", "high", "low", "close"):
            value = _number(candle.get(key))
            if value is None:
                return None, "invalid_candle", {"index": index, "field": key,
                                                "reason": "missing_or_non_finite"}
            row[key] = value
        volume = candle.get("volume")
        if volume is None:
            row["volume"] = 0.0
        else:
            parsed = _number(volume)
            if parsed is None or parsed < 0:
                return None, "invalid_candle", {"index": index, "field": "volume"}
            row["volume"] = parsed
        if row["high"] < row["low"]:
            return None, "invalid_ohlc", {"index": index, "reason": "high_below_low"}
        if row["high"] < max(row["open"], row["close"]) or \
                row["low"] > min(row["open"], row["close"]):
            return None, "invalid_ohlc", {"index": index, "reason": "body_outside_range"}
        if previous_timestamp is not None and row["timestamp"] <= previous_timestamp:
            reason = ("duplicate_timestamp"
                      if row["timestamp"] == previous_timestamp else "unordered_candles")
            return None, reason, {"index": index, "timestamp": row["timestamp"]}
        previous_timestamp = row["timestamp"]
        candles.append(row)

    algorithm_ids = arguments.get("algorithm_ids") or []
    if not isinstance(algorithm_ids, (list, tuple)):
        return None, "invalid_algorithm_ids", {}
    cleaned: list[str] = []
    for item in algorithm_ids:
        if not isinstance(item, str) or not _ALGORITHM.match(item):
            return None, "invalid_algorithm_ids", {"value": type(item).__name__}
        if item not in cleaned:
            cleaned.append(item)
    if len(cleaned) > MAX_ALGORITHMS:
        return None, "too_many_algorithms", {"count": len(cleaned), "max": MAX_ALGORITHMS}

    max_age = arguments.get("max_age_seconds")
    if max_age is not None:
        if isinstance(max_age, bool) or not isinstance(max_age, int) or max_age < 1:
            return None, "invalid_max_age", {"value": max_age}
        last = candles[-1]["timestamp"]
        now = time.time()
        if last - now > 300:
            return None, "future_market_data", {"last_timestamp": last}
        if now - last > max_age:
            return None, "stale_market_data", {"age_seconds": round(now - last, 1),
                                               "max_age_seconds": max_age}

    request_id = arguments.get("request_id")
    if request_id is not None and (not isinstance(request_id, str) or len(request_id) > 128):
        return None, "invalid_request_id", {}

    payload = {
        "symbol": symbol,
        "timeframe": timeframe,
        "candles": candles,
        "algorithm_ids": cleaned,
        "request_id": (request_id or "").strip(),
    }
    return payload, "", {}


# ── audit ────────────────────────────────────────────────────────────────────
def _record(*, status: str, workspace_id: str, actor_id: str, request_id: str,
            trace_id: str | None, latency_ms: float, symbol: str, timeframe: str,
            bars: int, error: str = "") -> bool:
    detail = {
        "capability_id": CAPABILITY_ID,
        "capability_version": CAPABILITY_VERSION,
        "workspace_id": workspace_id,
        "actor_id": actor_id,
        "request_id": request_id,
        "symbol": symbol,
        "timeframe": timeframe,
        "bars": bars,
        "outcome": status,
        "permission": PERMISSION,
        **({"error": error} if error else {}),
    }
    try:
        from modules.capability_registry import get_capability_registry

        registry = get_capability_registry()
        registry.record_execution(
            tool_id=CAPABILITY_ID, status=status, trace_id=trace_id,
            workspace_id=workspace_id, actor_id=actor_id,
            duration_ms=round(latency_ms, 1), error=error or None,
        )
        registry._audit("capability.invoked", CAPABILITY_ID, status,
                        json.dumps(detail, sort_keys=True))
        return True
    except Exception as exc:  # an audit store failure must not fake a result
        log.warning("Lean capability audit could not be recorded: %s", type(exc).__name__)
        return False


# ── capability ───────────────────────────────────────────────────────────────
def run_lean_analysis(**arguments: Any) -> dict[str, Any]:
    """Governed capability entry point. Never raises; failure is a status."""
    from modules import core_tool_runtime, lean_analysis_client, telemetry

    scope = core_tool_runtime.current_command_scope()
    workspace_id = str(scope.get("workspace_id") or DEFAULT_WORKSPACE)
    actor_id = str(scope.get("actor_id") or DEFAULT_ACTOR)
    request_id = str(scope.get("request_id") or "")

    base: dict[str, Any] = {
        "capability_id": CAPABILITY_ID,
        "capability_version": CAPABILITY_VERSION,
        "contract": CONTRACT,
        "workspace_id": workspace_id,
        "actor_id": actor_id,
        "risk_class": "none",
        "side_effect_level": "read_only",
        "authority": "evidence_only",
    }

    if workspace_id not in allowed_workspaces():
        return {**base, "status": "denied", "error": "workspace_not_permitted",
                "detail": {"workspace_id": workspace_id,
                           "allowed_workspaces": allowed_workspaces()},
                "audit_recorded": _record(
                    status="denied", workspace_id=workspace_id, actor_id=actor_id,
                    request_id=request_id, trace_id=None, latency_ms=0.0,
                    symbol="", timeframe="", bars=0, error="workspace_not_permitted")}

    payload, reason, detail = _validate(arguments)
    if payload is None:
        return {**base, "status": "rejected", "error": reason, "detail": detail,
                "audit_recorded": _record(
                    status="rejected", workspace_id=workspace_id, actor_id=actor_id,
                    request_id=request_id, trace_id=None, latency_ms=0.0,
                    symbol=str(arguments.get("symbol") or ""),
                    timeframe=str(arguments.get("timeframe") or ""),
                    bars=len(arguments.get("candles") or []) if isinstance(
                        arguments.get("candles"), (list, tuple)) else 0,
                    error=reason)}

    symbol, timeframe = payload["symbol"], payload["timeframe"]
    candles = payload["candles"]
    started = time.perf_counter()
    try:
        with telemetry.span("governed_lean_analysis", **{
            "niblit.capability_id": CAPABILITY_ID,
            "niblit.capability_version": CAPABILITY_VERSION,
            "niblit.workspace": workspace_id,
            "niblit.symbol": symbol,
            "niblit.timeframe": timeframe,
            "niblit.bars": len(candles),
        }):
            outcome = lean_analysis_client.analyze(
                candles, symbol=symbol, timeframe=timeframe,
                request_id=request_id,
                algorithm_ids=payload["algorithm_ids"] or None,
            )
    except Exception as exc:  # the client is total; this is defence in depth
        outcome = lean_analysis_client.LeanAnalysisOutcome(
            lean_analysis_client.STATUS_UNAVAILABLE,
            f"lean_analysis_client_error:{type(exc).__name__}",
            request_id, latency_ms=(time.perf_counter() - started) * 1000)
    latency_ms = outcome.latency_ms or (time.perf_counter() - started) * 1000
    trace_id = telemetry.current_trace_id()

    audit = _record(status=outcome.status, workspace_id=workspace_id,
                    actor_id=actor_id, request_id=outcome.request_id or request_id,
                    trace_id=trace_id, latency_ms=latency_ms, symbol=symbol,
                    timeframe=timeframe, bars=len(candles),
                    error="" if outcome.status == lean_analysis_client.STATUS_OK
                    else outcome.reason)

    provenance = {
        "client": lean_analysis_client.CLIENT,
        "endpoint_host": outcome.endpoint_host,
        "http_status": outcome.http_status,
        "body_sha256": outcome.body_sha256,
        "latency_ms": round(latency_ms, 3),
        "trace_id": trace_id or "",
    }

    if outcome.status != lean_analysis_client.STATUS_OK:
        partial = outcome.result or {}
        return {**base, "status": outcome.status, "error": outcome.reason,
                "request_id": outcome.request_id or request_id,
                "detail": outcome.detail,
                "reasons": partial.get("reasons", []),
                "bars_used": partial.get("bars_used", 0),
                "required_bars": partial.get("required_bars", 0),
                "retryable":
                    outcome.status == lean_analysis_client.STATUS_UNAVAILABLE,
                "provenance": provenance, "audit_recorded": audit}

    result = outcome.result or {}
    return {
        **base,
        "status": "ok",
        "request_id": result.get("request_id", outcome.request_id),
        "symbol": result.get("symbol", symbol),
        "timeframe": result.get("timeframe", timeframe),
        "bars_used": result.get("bars_used", 0),
        "required_bars": result.get("required_bars", 0),
        "algorithm_versions": result.get("algorithm_versions", {}),
        "features": result.get("features", {}),
        "signals": result.get("signals", []),
        "evidence_ids": result.get("evidence_ids", []),
        "dataset_sha256": result.get("dataset_sha256", ""),
        "feature_sha256": result.get("feature_sha256", ""),
        "parameters": result.get("parameters", {}),
        "reasons": result.get("reasons", []),
        "computed_at": result.get("computed_at"),
        "provenance": provenance,
        "limitations": [
            "Deterministic quantitative evidence only; not a recommendation.",
            "Indicators describe the supplied candles; data quality is the caller's.",
            "This capability cannot place, approve or authorise an order.",
        ],
        "audit_recorded": audit,
    }


__all__ = ["CAPABILITY_ID", "TOOL_NAME", "CAPABILITY_VERSION", "CONTRACT",
           "FUNCTION_SCHEMA", "allowed_workspaces", "governed_metadata",
           "available", "register", "run_lean_analysis"]
