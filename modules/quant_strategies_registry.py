"""Read-only bridge for the external quant-strategies repository (paper only).

Niblit Core has no external strategy/bot registry: ``modules/user_registry``
does not exist and ``modules/strategy_manager.py`` only evaluates the six
built-in demo rules. This module is the smallest safe addition: it reads the
declarative record in ``config/quant_strategies_registry.json`` and exposes
group resolution, capability IDs and guarded (paper-only) invocation.

It never imports broker code. Every execution path goes through the adapter's
PaperExecutionGuard which requires ``NIBLIT_TRADING_BACKEND == "paper"``.
"""
from __future__ import annotations

import json
import os
import re
import sys
import uuid
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REGISTRY_FILE = ROOT / "config" / "quant_strategies_registry.json"
CONTRACT = "niblit.quant-strategies-registry/1"
GROUPS = (".agents", ".claude-plugin", "assets", "astra", "bots", "skills", "strategies")

# Demand-driven paper activation: one call, bounded bars, no default count.
PAPER_RUN_CONTRACT = "niblit.quant.paper-run/1"
PAPER_RUN_EVENT = "core.quant.paper_run"
MAX_PAPER_BARS = 20
RULE_FETCH_TIMEFRAME = "D1"
RULE_FETCH_COUNT = 400
DEFAULT_MT5_ADAPTER_URL = "http://127.0.0.1:8793"
ASSET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,15}$")
_PAPER_RUN_FIELDS = frozenset({"strategy", "asset", "bars", "request_id",
                                "mode", "backend", "trading_backend"})
_ORDER_KEYS = frozenset({"order", "place_order", "submit_order", "create_order",
                         "broker", "exchange_order", "exchange", "api_key", "secret",
                         "private_key", "withdraw", "transfer", "quantity", "qty",
                         "side", "limit_price", "notional", "live"})


def registry_path() -> Path:
    configured = os.environ.get("NIBLIT_QUANT_REGISTRY_FILE", "").strip()
    return Path(configured) if configured else REGISTRY_FILE


def load_registry() -> dict[str, Any]:
    path = registry_path()
    if not path.is_file():
        return {"error": "quant_registry_missing", "path": str(path)}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return {"error": "quant_registry_unreadable", "detail": type(exc).__name__}
    if data.get("contract") != CONTRACT:
        return {"error": "quant_registry_contract_mismatch"}
    return data


def _adapter(registry: dict[str, Any]):
    root = Path(os.environ.get("NIBLIT_QUANT_STRATEGIES_ROOT") or str(registry.get("root") or (Path(__file__).resolve().parents[1] / "quant-strategies")))
    if not root.is_dir():
        raise FileNotFoundError(f"quant-strategies root missing: {root}")
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from niblit_adapter import registry as quant_registry  # type: ignore
    return quant_registry


def resolve_groups() -> dict[str, Any]:
    registry = load_registry()
    if "error" in registry:
        return registry
    resolved = {}
    for group in GROUPS:
        entry = (registry.get("groups") or {}).get(group) or {}
        path = Path(str(entry.get("path") or ""))
        resolved[group] = {
            "path": str(path),
            "exists": path.is_dir(),
            "file_count": entry.get("file_count", 0),
        }
    return {"contract": CONTRACT, "groups": resolved,
            "all_resolved": all(v["exists"] for v in resolved.values())}


def list_capabilities() -> dict[str, Any]:
    registry = load_registry()
    if "error" in registry:
        return registry
    return {
        "contract": CONTRACT,
        "version": registry.get("version"),
        "capabilities": {
            "strategies": list(registry.get("strategies") or []),
            "bots": list(registry.get("bots") or []),
            "skills": list(registry.get("skills") or []),
            "astra": list(registry.get("astra") or []),
        },
        "counts": {
            "strategies": len(registry.get("strategies") or []),
            "bots": len(registry.get("bots") or []),
            "skills": len(registry.get("skills") or []),
            "astra": len(registry.get("astra") or []),
        },
        "paper_guard": registry.get("paper_guard"),
    }


def paper_status() -> dict[str, Any]:
    backend = os.environ.get("NIBLIT_TRADING_BACKEND")
    return {
        "required_backend": "paper",
        "observed_backend": backend,
        "paper_locked": backend == "paper",
        "live_order_path": "absent",
    }


def astra_worker():
    """Return the bounded Astra paper worker under Core orchestration."""
    registry = load_registry()
    if "error" in registry:
        raise RuntimeError(registry["error"])
    _adapter(registry)
    from niblit_adapter.astra_worker import AstraPaperWorker  # type: ignore
    return AstraPaperWorker()


def run_guarded(component: str, args: list[str] | None = None,
                timeout: int = 120) -> dict[str, Any]:
    """Run one quant strategy/bot only when the paper guard passes."""
    registry = load_registry()
    if "error" in registry:
        return {"ok": False, **registry}
    if os.environ.get("NIBLIT_TRADING_BACKEND") != "paper":
        return {"ok": False, "refused": True,
                "reason": "paper_guard_refused: NIBLIT_TRADING_BACKEND must be 'paper'"}
    adapter = _adapter(registry)
    return adapter.run_component(component, args or [], timeout=timeout)


class MarketDataError(Exception):
    """Raised when Core's MT5 adapter has no usable completed bars for an asset."""

    def __init__(self, reason: str, status: int = 503):
        super().__init__(reason)
        self.reason = reason
        self.status = status


def _adapter_get(path: str, params: dict[str, Any]) -> dict[str, Any]:
    """Read one JSON resource from the loopback MT5 adapter (port 8793)."""
    import httpx

    base = (os.environ.get("NIBLIT_MT5_ADAPTER_URL") or DEFAULT_MT5_ADAPTER_URL).strip().rstrip("/")
    try:
        with httpx.Client(base_url=base, timeout=10.0, trust_env=False) as client:
            response = client.get(path, params=params)
    except Exception as exc:
        raise MarketDataError(
            f"market_data_unavailable: MT5 adapter unreachable ({type(exc).__name__})", 503) from exc
    try:
        body = response.json()
    except ValueError as exc:
        raise MarketDataError("market_data_unavailable: MT5 adapter returned non-JSON", 503) from exc
    if response.status_code >= 400 or not isinstance(body, dict):
        detail = body.get("error") if isinstance(body, dict) else f"http_{response.status_code}"
        if response.status_code == 404:
            raise MarketDataError(
                f"market_data_unavailable: MT5 adapter has no bars for this asset ({detail})", 404)
        if response.status_code == 403:
            raise MarketDataError(
                f"market_data_unavailable: MT5 adapter refused the Core read ({detail})", 503)
        raise MarketDataError(
            f"market_data_unavailable: MT5 adapter error {response.status_code} ({detail})", 503)
    return body


def _fetch_completed_bars(asset: str, count: int = RULE_FETCH_COUNT) -> list[dict[str, Any]]:
    """Fetch completed daily bars for one asset from Core's MT5 adapter.

    ``start_pos=1`` skips the bar that is still forming, so only completed
    bars are used.  Raises MarketDataError when no usable bars exist.
    """
    body = _adapter_get(f"/v1/rates/{asset}", {
        "timeframe": RULE_FETCH_TIMEFRAME, "count": int(count), "start_pos": 1})
    candles = body.get("candles")
    if not isinstance(candles, list) or not candles:
        raise MarketDataError(
            f"market_data_unavailable: MT5 adapter returned no usable bars for {asset}", 404)
    bars: list[dict[str, Any]] = []
    for row in candles:
        try:
            stamp = int(row["time"])
            open_ = float(row["open"])
            high = float(row["high"])
            low = float(row["low"])
            close = float(row["close"])
        except (KeyError, TypeError, ValueError):
            continue
        if stamp <= 0 or min(open_, high, low, close) <= 0:
            continue
        if high < max(open_, close) or low > min(open_, close) or high < low:
            continue
        bars.append({"time": stamp, "open": open_, "high": high, "low": low, "close": close})
    if not bars:
        raise MarketDataError(
            f"market_data_unavailable: MT5 adapter returned no usable bars for {asset}", 404)
    bars.sort(key=lambda item: item["time"])
    return bars


def _paper_rules():
    registry = load_registry()
    if "error" in registry:
        raise RuntimeError(registry["error"])
    _adapter(registry)
    from niblit_adapter import paper_rules  # type: ignore
    return paper_rules


def _audit_paper_run(subject: str, outcome: str, detail: dict[str, Any]) -> bool:
    """Write one row to the canonical Core governance audit store."""
    try:
        from modules.capability_registry import get_capability_registry
        get_capability_registry().queue_audit(
            PAPER_RUN_EVENT, subject, outcome,
            json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str))
        return True
    except Exception:
        return False


def _resolve_strategy(registry: dict[str, Any], value: str) -> tuple[str | None, str | None]:
    components = registry.get("components") or {}
    entry = components.get(value)
    if isinstance(entry, dict) and entry.get("kind") == "strategy":
        return value, entry.get("capability_id")
    for name, comp in components.items():
        if comp.get("kind") == "strategy" and comp.get("capability_id") == value:
            return name, value
    return None, None


def run_paper_activation(payload: dict[str, Any] | None) -> dict[str, Any]:
    """One bounded paper run: strategy X on asset Y for N bars. No defaults.

    Called only on demand. It never defaults the bar count, never accepts an
    order or live flag, never starts a loop or timer, and fails closed when
    ``NIBLIT_TRADING_BACKEND`` is not ``paper``. Every outcome (refusal or
    result) is recorded through ``capability_registry.audit_events``.
    """
    payload = payload if isinstance(payload, dict) else {}
    request_id = str(payload.get("request_id") or "")[:80]
    subject = request_id or "quant-paper-run"
    base = {"contract": PAPER_RUN_CONTRACT, "ok": False, "refused": True,
            "mode": "paper_simulation", "execution_authorized": False,
            "live_order_path": "absent", "max_bars": MAX_PAPER_BARS}
    summary = {"request_id": request_id,
               "strategy": payload.get("strategy"), "asset": payload.get("asset"),
               "bars": payload.get("bars")}

    def refuse(reason: str, status: int, **extra: Any) -> dict[str, Any]:
        record = {**base, "reason": reason, "http_status": status, **extra}
        audited = _audit_paper_run(subject, "refused", {**summary, "reason": reason})
        return {**record, "audited": audited}

    # 1. Paper guard first: fail closed on any non-paper backend or live flag.
    registry = load_registry()
    if "error" in registry:
        return refuse(str(registry.get("error")), 503)
    try:
        adapter = _adapter(registry)
        from niblit_adapter.paper_guard import PaperExecutionGuard, PaperGuardError  # type: ignore
        PaperExecutionGuard("core:quant.paper-run").assert_paper()
    except (PaperGuardError, FileNotFoundError, ImportError) as exc:
        return refuse(str(exc), 403)

    # 2. Refuse explicit live mode and any order or broker field.
    for field in ("mode", "backend", "trading_backend"):
        if field in payload and str(payload.get(field)).strip().lower() != "paper":
            return refuse(f"live_mode_refused: {field} must be 'paper' or omitted", 403)
    for key in payload:
        lowered = str(key).strip().lower()
        if lowered in _ORDER_KEYS or "order" in lowered:
            return refuse(f"order_field_refused: {key} is not accepted; this hook never places orders", 403)
    unknown = sorted(k for k in payload if k not in _PAPER_RUN_FIELDS)
    if unknown:
        return refuse(f"unknown_field_refused: {unknown}", 400)

    # 3. Validate inputs. Bars is mandatory and bounded; never defaulted.
    strategy_value = payload.get("strategy")
    if not isinstance(strategy_value, str) or not strategy_value.strip():
        return refuse("strategy_required", 400)
    name, capability_id = _resolve_strategy(registry, strategy_value.strip())
    if not name:
        return refuse("unknown_strategy", 400, strategy=strategy_value)
    asset_value = payload.get("asset")
    if not isinstance(asset_value, str) or not ASSET_RE.match(asset_value.strip()):
        return refuse("invalid_asset", 400)
    # Keep the broker symbol exactly as given: MT5 symbols are case sensitive
    # (EURUSDm and EURUSDM are different names). The pattern check above already
    # refuses anything unsafe.
    asset = asset_value.strip()
    if "bars" not in payload or payload.get("bars") is None:
        return refuse("bars_required_no_default", 400)
    bars = payload.get("bars")
    if isinstance(bars, bool) or not isinstance(bars, int):
        return refuse("bars_must_be_integer", 400)
    if bars < 1 or bars > MAX_PAPER_BARS:
        return refuse(f"bars_out_of_bounds: must be 1..{MAX_PAPER_BARS}", 400,
                      bars_requested=bars)

    # 4. Mechanical rule check: prose-only or multi-asset strategies are refused.
    try:
        rules = _paper_rules()
    except Exception as exc:
        return refuse(f"no_runnable_rule: paper rules unavailable ({type(exc).__name__})", 503)
    rule = rules.rule_for(name)
    if rule is None:
        return refuse(
            f"no_runnable_rule: {name} has no runnable rule; {rules.refusal_reason(name)}",
            400, strategy=name, asset=asset, bars_requested=bars)

    # 5. Fetch real completed bars from Core's MT5 adapter. No bars, no signal.
    try:
        bars_data = _fetch_completed_bars(asset)
    except MarketDataError as exc:
        return refuse(exc.reason, exc.status, strategy=name, asset=asset,
                      bars_requested=bars)
    except Exception as exc:
        return refuse(f"market_data_unavailable: {type(exc).__name__}", 503,
                      strategy=name, asset=asset, bars_requested=bars)
    min_bars = int(rule.get("min_bars") or 1)
    if len(bars_data) < min_bars:
        return refuse(
            f"insufficient_market_history: {name} needs {min_bars} completed bars, "
            f"got {len(bars_data)}", 422, strategy=name, asset=asset, bars_requested=bars)
    try:
        rule_signals = rule["fn"](bars_data, bars)
    except Exception as exc:
        reason = f"paper_run_failed: {type(exc).__name__}"
        audited = _audit_paper_run(subject, "error", {**summary, "strategy": name,
                                                       "reason": reason})
        return {**base, "reason": reason, "http_status": 500, "audited": audited}
    if len(rule_signals) != bars:
        return refuse(
            f"paper_run_failed: rule returned {len(rule_signals)} signals for {bars} bars", 500)

    # 6. Bounded paper loop: exactly N rule signals, each routed to the paper ledger.
    run_id = f"qpr-{uuid.uuid4().hex[:12]}"
    signals: list[dict[str, Any]] = []
    ledger_to = None
    try:
        for index, item in enumerate(rule_signals, start=1):
            signal = {"strategy": name, "capability_id": capability_id, "asset": asset,
                      "bar": index, "side": item["side"], "reason": item["reason"],
                      "bar_time": item["bar_time"],
                      "bar_time_epoch": item["bar_time_epoch"],
                      "run_id": run_id, "source": PAPER_RUN_EVENT}
            routed = adapter.simulate_paper_signal(f"core:paper-run:{name}", signal)
            ledger_to = routed.get("routed_to", ledger_to)
            signals.append({"bar": index, "side": item["side"], "reason": item["reason"],
                            "bar_time": item["bar_time"],
                            "sha256": routed.get("sha256")})
    except PaperGuardError as exc:
        return refuse(str(exc), 403, run_id=run_id, bars_completed=len(signals))
    except Exception as exc:
        reason = f"paper_run_failed: {type(exc).__name__}"
        audited = _audit_paper_run(subject, "error", {**summary, "run_id": run_id,
                                                       "reason": reason})
        return {**base, "reason": reason, "http_status": 500, "run_id": run_id,
                "bars_completed": len(signals), "audited": audited}

    data_info = {"source": "mt5_adapter", "endpoint": f"/v1/rates/{asset}",
                 "timeframe": RULE_FETCH_TIMEFRAME, "completed_bars": len(bars_data),
                 "window_start": rule_signals[0]["bar_time"],
                 "window_end": rule_signals[-1]["bar_time"]}
    record = {"contract": PAPER_RUN_CONTRACT, "ok": True, "refused": False,
              "run_id": run_id, "strategy": name, "capability_id": capability_id,
              "rule": rule.get("rule"), "data": data_info,
              "asset": asset, "bars_requested": bars, "bars_completed": len(signals),
              "max_bars": MAX_PAPER_BARS, "mode": "paper_simulation",
              "execution_authorized": False, "live_order_path": "absent",
              "ledger": ledger_to, "signals": signals}
    side_counts: dict[str, int] = {}
    for item in signals:
        side_counts[item["side"]] = side_counts.get(item["side"], 0) + 1
    audited = _audit_paper_run(subject, "ok", {
        **summary, "run_id": run_id, "strategy": name, "capability_id": capability_id,
        "asset": asset, "bars_requested": bars, "bars_completed": len(signals),
        "data_source": "mt5_adapter", "sides": side_counts,
        "ledger": ledger_to, "mode": "paper_simulation", "execution_authorized": False})
    record["audited"] = audited
    record["http_status"] = 200
    return record
