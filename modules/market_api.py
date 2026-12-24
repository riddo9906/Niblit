"""Core Market API: the backend the Desktop Market Desk already calls.

Every value returned here either comes from a real source (a market data
provider, the Lean service, the trading runtime, the evaluation job store or a
recorded database row), or is reported as unavailable with the reason. There is
no synthetic market data under a real-data label.

Sources, named explicitly:

* **Market data** — ``modules.market_data_providers.MarketDataProviders``
  (yfinance / ccxt / twelvedata / oanda / alpaca). The provider that answered is
  recorded in ``data_quality``.
* **Assessment** — ``modules.strategy_manager.assess_with_context`` over the live
  registry in ``modules.demo_strategy.STRATEGIES``, optionally enriched by Lean
  quantitative evidence via ``modules.lean_analysis_client``.
* **Positions/orders/sessions** — ``modules.core_trading_sessions`` rows. When
  the trading runtime is not installed in this Core process the endpoints say so
  instead of returning empty lists that look like a flat account.
* **Evaluation** — ``modules.evaluation_jobs`` (Core orchestration) over the Lean
  ``niblit.lean-evaluation/1`` contract.
* **Risk** — ``modules.portfolio_risk`` pure calculations.

Authorisation is the control-plane boundary (``modules.control_api.guard``) so
the desk and the control plane cannot drift apart.
"""

from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Mapping, Sequence

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from . import control_api as control
from . import portfolio_risk
from .market_policy import (MarketPolicyError, MarketPolicyStore, StrategyRegistry,
                            default_path, eligibility)

CONTRACT = "niblit.market-api/1"

router = APIRouter(prefix="/market", tags=["market"])

DEFAULT_TIMEFRAME = "5m"
DEFAULT_BARS = 300


# ── shared state ─────────────────────────────────────────────────────────────
def _policy_store() -> MarketPolicyStore:
    return MarketPolicyStore(default_path())


def _strategy_registry() -> StrategyRegistry:
    return StrategyRegistry(default_path())


def _trading() -> Any:
    """Return Core's trading control or refuse. Never fabricate a flat account."""
    try:
        from modules.core_trading_sessions import install_core_trading

        core = control_state_core()
        control_runtime = install_core_trading(core) if core is not None else None
    except Exception as exc:
        raise HTTPException(503, detail={
            "code": "trading_runtime_unavailable",
            "detail": f"Core trading sessions are not available: {type(exc).__name__}",
        }) from exc
    if control_runtime is None:
        raise HTTPException(503, detail={
            "code": "trading_runtime_unavailable",
            "detail": "Core trading sessions did not initialise (memory runtime or broker "
                      "binding missing). Market state cannot be reported as flat.",
        })
    return control_runtime


def control_state_core() -> Any:
    """The already-bound Core instance, or None. Never constructs one.

    Market reads must not boot the runtime: ``server.get_core()`` builds a full
    NiblitCore, which starts schedulers and providers, so a GET could turn into
    a side-effecting initialisation. Only a Core the host process (or a test)
    has bound is eligible; otherwise the caller refuses with 503.
    """
    bound = _BOUND_CORE[0]
    if bound is not None:
        return bound
    try:
        import server  # the FastAPI host that also owns the trading routes

        return server.bound_core()
    except Exception:
        return None


_BOUND_CORE: list[Any] = [None]


def bind_core(core: Any) -> None:
    """Attach the process Core explicitly (tests, alternative hosts)."""
    _BOUND_CORE[0] = core


# ── market data ──────────────────────────────────────────────────────────────
def _normalise_bars(raw: Any) -> tuple[list[dict[str, Any]], str]:
    """Convert provider output to plain bar dicts. Returns (bars, provider note)."""
    if raw is None:
        return [], "provider returned nothing"
    if isinstance(raw, str):
        return [], raw
    if isinstance(raw, list):
        bars = []
        for row in raw:
            try:
                if isinstance(row, Mapping):
                    timestamp = float(row["timestamp"])
                    open_ = float(row["open"])
                    high = float(row["high"])
                    low = float(row["low"])
                    close = float(row["close"])
                    volume = float(row.get("volume") or 0.0)
                elif isinstance(row, (list, tuple)) and len(row) >= 5:
                    # CCXT OHLCV is a positional array: [ms, o, h, l, c, v].
                    timestamp = float(row[0])
                    open_, high, low, close = (float(row[index]) for index in range(1, 5))
                    volume = float(row[5]) if len(row) > 5 and row[5] is not None else 0.0
                else:
                    continue
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            bars.append({"timestamp": _seconds(timestamp), "open": open_, "high": high,
                         "low": low, "close": close, "volume": volume})
        return bars, "list"
    # pandas DataFrame: index is the timestamp when it is a DatetimeIndex
    try:
        import pandas as pd  # noqa: F401  (availability probe only)

        frame = raw
        bars = []
        for index, row in frame.iterrows():
            try:
                stamp = index.timestamp() if hasattr(index, "timestamp") else float(index)
            except (ValueError, OSError):
                continue
            try:
                bars.append({
                    "timestamp": float(stamp),
                    "open": float(row["Open"] if "Open" in frame.columns else row["open"]),
                    "high": float(row["High"] if "High" in frame.columns else row["high"]),
                    "low": float(row["Low"] if "Low" in frame.columns else row["low"]),
                    "close": float(row["Close"] if "Close" in frame.columns else row["close"]),
                    "volume": float((row["Volume"] if "Volume" in frame.columns else 0.0) or 0.0),
                })
            except (KeyError, TypeError, ValueError):
                continue
        return bars, "dataframe"
    except ImportError:
        return [], "unsupported provider payload"
    except Exception as exc:  # malformed frame
        return [], f"provider payload rejected: {type(exc).__name__}"


_INTERVAL_ALIASES = {
    "m1": "1m", "m5": "5m", "m15": "15m", "m30": "30m",
    "h1": "1h", "h4": "1h", "d1": "1d",
}


def _seconds(timestamp: float) -> float:
    """Normalise an epoch timestamp to seconds; providers differ by unit."""
    if timestamp > 1e11:  # milliseconds (CCXT, JavaScript-style epochs)
        return timestamp / 1000.0
    if timestamp > 1e14:  # microseconds
        return timestamp / 1e6
    return timestamp


def _interval(timeframe: str) -> str:
    value = (timeframe or DEFAULT_TIMEFRAME).strip().lower()
    return _INTERVAL_ALIASES.get(value, value if value in {"1m", "5m", "15m", "30m", "1h", "1d"} else "5m")


def fetch_bars(symbol: str, *, source: str = "recorded", timeframe: str = DEFAULT_TIMEFRAME,
               bars: int = DEFAULT_BARS) -> dict[str, Any]:
    """Fetch bars from a named source. Never invents values for a real source."""
    if source in ("recorded", "market_data", "auto"):
        from modules.market_data_providers import get_market_data_providers

        provider = get_market_data_providers()
        raw = provider.fetch(symbol, provider="auto", interval=_interval(timeframe),
                             bars=max(60, min(int(bars), 5000)))
        rows, note = _normalise_bars(raw)
        if not rows:
            return {"status": "unavailable", "source": "market_data_providers",
                    "detail": note, "bars": [], "timeframe": timeframe}
        rows.sort(key=lambda bar: bar["timestamp"])
        return {"status": "available", "source": f"market_data_providers:{note}",
                "detail": "", "bars": rows, "timeframe": timeframe}
    if source == "mt5":
        runtime = _trading()
        adapter = getattr(runtime, "adapters", {}).get("mt5")
        market_bars = getattr(adapter, "market_bars", None) if adapter is not None else None
        if not callable(market_bars):
            return {"status": "unavailable", "source": "mt5",
                    "detail": "position-free MT5 market-data capability is not bound",
                    "bars": [], "timeframe": timeframe}
        try:
            raw = market_bars(symbol, timeframe=_interval(timeframe), bars=max(1, min(int(bars), 5000)))
            rows, note = _normalise_bars(raw)
        except Exception as exc:
            return {"status": "unavailable", "source": "mt5",
                    "detail": f"position-free market-data read failed: {type(exc).__name__}",
                    "bars": [], "timeframe": timeframe}
        if not rows:
            return {"status": "unavailable", "source": "mt5",
                    "detail": note or "market-data reader returned no closed bars", "bars": [],
                    "timeframe": timeframe}
        return {"status": "available", "source": "mt5:closed_bars_only", "detail": "",
                "bars": rows, "timeframe": timeframe}
    if source == "simulated":
        return {"status": "unavailable", "source": "simulated",
                "detail": "Simulated bars are not served by Core: a synthetic series must never be "
                          "presented next to real market evidence.",
                "bars": [], "timeframe": timeframe}
    return {"status": "unavailable", "source": source, "detail": f"unknown source: {source}",
            "bars": [], "timeframe": timeframe}


def _lean_evidence(bars: Sequence[Mapping[str, Any]], symbol: str,
                   timeframe: str) -> dict[str, Any]:
    try:
        from modules import lean_analysis_client

        outcome = lean_analysis_client.analyze(bars, symbol=symbol, timeframe=timeframe)
        return outcome.trace()
    except Exception as exc:
        return {"status": "unavailable", "reason": f"{type(exc).__name__}", "client": "none"}


# ── trading runtime projections ──────────────────────────────────────────────
def _orders_impl(runtime: Any) -> list[dict[str, Any]]:
    """Project Core's order rows into the desk's contract."""
    return _project_orders(runtime.status())


def _project_orders(status: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for order in status.get("orders", []):
        payload = order.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        payload = payload if isinstance(payload, dict) else {}
        prepared = payload.get("prepared") or {}
        result = order.get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                result = {}
        result = result if isinstance(result, dict) else {}
        if _is_protected_broker_ticket(
            order.get("id"), payload.get("position_id"), payload.get("ticket"), payload.get("broker_ticket"),
            prepared.get("position_ticket"), result.get("ticket"), result.get("broker_ticket"),
        ):
            continue
        rows.append({
            "order_id": order.get("id"),
            "client_order_id": order.get("id"),
            "strategy_id": payload.get("strategy") or (payload.get("decision") or {}).get("strategy") or "unknown",
            "symbol": order.get("symbol"),
            "side": order.get("action"),
            "volume": prepared.get("volume"),
            "requested_price": prepared.get("entry") or prepared.get("price"),
            "stop_loss": prepared.get("stop_loss"),
            "take_profit": prepared.get("take_profit"),
            "state": order.get("state"),
            "broker_ticket": result.get("ticket"),
            "fill_price": result.get("fill_price"),
            "rejection_reason": result.get("reason"),
            "created_at": _iso(order.get("updated")),
        })
    return rows


PROTECTED_BROKER_TICKETS = frozenset({"622748453"})


def protected_broker_ticket_ids() -> frozenset[str]:
    """The broker tickets Core refuses to act on. One source for every caller."""
    return PROTECTED_BROKER_TICKETS


def _mt5_position_boundary() -> HTTPException:
    return HTTPException(409, detail={
        "code": "mt5_protected_position_boundary",
        "detail": "MT5 position-aware actions are disabled until Core provides a ticket-filtered projection. No broker positions were queried.",
    })


def _is_protected_broker_ticket(*values: Any) -> bool:
    return any(value is not None and str(value).strip() in PROTECTED_BROKER_TICKETS
               for value in values)


def _positions(status: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for order in status.get("orders", []):
        if order.get("action") != "open" or order.get("state") not in ("open", "partial"):
            continue
        payload = order.get("payload")
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = {}
        payload = payload if isinstance(payload, dict) else {}
        prepared = payload.get("prepared") or {}
        result = order.get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                result = {}
        result = result if isinstance(result, dict) else {}
        # Exclude protected broker tickets at the ingestion boundary, before
        # constructing a response row or serialising any position fields.
        if _is_protected_broker_ticket(
            order.get("id"), payload.get("position_id"), payload.get("ticket"),
            payload.get("broker_ticket"), prepared.get("position_ticket"),
            prepared.get("broker_ticket"), result.get("ticket"), result.get("position_id"),
        ):
            continue
        rows.append({
            "position_id": payload.get("position_id") or order.get("id"),
            "order_id": order.get("id"),
            "strategy_id": payload.get("strategy") or "unknown",
            "symbol": order.get("symbol"),
            "side": prepared.get("side") or order.get("action"),
            "volume": prepared.get("volume"),
            "entry_price": prepared.get("entry") or prepared.get("price"),
            "stop_loss": prepared.get("stop_loss"),
            "take_profit": prepared.get("take_profit"),
            "broker_ticket": payload.get("ticket"),
            "state": order.get("state"),
            "opened_at": _iso(order.get("updated")),
            "closed_at": None,
            "close_price": None,
            "realised_pnl": None,
        })
    return rows


def _iso(timestamp: Any) -> str | None:
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(timestamp)))
    except (TypeError, ValueError, OSError):
        return None


def _session(status: Mapping[str, Any]) -> dict[str, Any] | None:
    sessions = status.get("sessions") or []
    if not sessions:
        return None
    latest = sessions[0]
    spec = latest.get("spec") or {}
    events = latest.get("events") or []
    return {
        "session_id": latest.get("id"),
        "started_at": _iso(latest.get("created")),
        "status": latest.get("state"),
        "ticks": int(latest.get("ticks") or 0),
        "evaluations": len([event for event in events if event.get("kind") == "decision"]),
        "signals": len([event for event in events if event.get("kind") == "signal"]),
        "orders": len([order for order in status.get("orders", [])
                       if order.get("session_id") == latest.get("id")]),
        "running": latest.get("state") == "active",
        "adapter": spec.get("adapter"),
        "symbol": spec.get("symbol"),
    }


def _account(status: Mapping[str, Any]) -> dict[str, Any]:
    accounts = status.get("mt5_accounts") or {}
    profile = accounts.get("active") if isinstance(accounts.get("active"), dict) else None
    raw_observation = accounts.get("observation")
    observed = (raw_observation if isinstance(raw_observation, dict)
                and raw_observation.get("available") else None)
    if accounts.get("connected") and profile:
        mode = (observed.get("mode") if observed and observed.get("mode") in ("demo", "live", "contest")
                else profile.get("environment"))
        return {"connected": bool(observed.get("connected", True)) if observed else True,
                "mode": mode,
                "equity": observed.get("equity") if observed else None,
                "balance": observed.get("balance") if observed else None,
                "currency": observed.get("currency") if observed else None,
                "trade_allowed": bool(observed.get("trade_allowed")) if observed else False,
                "error": None, "identity": "redacted",
                "source": ("mt5 adapter account projection" if observed
                           else "mt5 verified connection profile (account metrics unavailable)")}
    if accounts.get("connected") and not profile:
        return {"connected": False, "mode": None, "equity": None, "balance": None,
                "currency": None, "trade_allowed": False,
                "error": "MT5 reports connected without an active verified account profile",
                "identity": "redacted", "source": "none"}
    remote = status.get("remote_demo") or {}
    if remote.get("configured"):
        return {"connected": bool(remote.get("broker_verified")),
                "mode": "demo", "equity": None, "balance": None, "currency": None,
                "trade_allowed": False,
                "error": None if remote.get("broker_verified") else "remote demo gateway is not verified",
                "identity": "redacted", "source": "remote demo gateway"}
    return {"connected": False, "mode": None, "equity": None, "balance": None,
            "currency": None, "trade_allowed": False,
            "error": accounts.get("error") or "no broker account is bound in this Core process",
            "identity": "redacted", "source": "none"}


# ── overview ─────────────────────────────────────────────────────────────────
def _availability_status() -> dict[str, Any] | None:
    try:
        return _trading().status()
    except HTTPException:
        return None


def overview_snapshot() -> dict[str, Any]:
    """Build the read-only Market Desk overview without an HTTP guard.

    Called by the guarded HTTP route and by Core's governed read-only
    ``market_desk_read`` capability. It never places, sizes, approves or
    changes an order.
    """
    policy_doc = _policy_store().get()
    policy = policy_doc["policy"]
    strategies = _strategy_registry().records()
    status = _availability_status()
    if status is None:
        return {
            "contract": CONTRACT,
            "account": {"connected": False, "error": "trading runtime unavailable; no flat "
                                                     "account is assumed", "source": "none"},
            "policy": policy,
            "policy_version": policy_doc["version"],
            "exposure": {"open_positions": 0, "pending_orders": 0, "per_strategy": {},
                         "per_symbol": {}, "available": False},
            "performance": _performance(None),
            "session": None,
            "broker_positions": {"available": False, "error": "trading runtime unavailable"},
            "strategies": strategies,
            "data_status": "unavailable",
        }
    positions = _positions(status)
    orders = _project_orders(status)
    per_strategy: dict[str, int] = {}
    per_symbol: dict[str, int] = {}
    for position in positions:
        per_strategy[position["strategy_id"]] = per_strategy.get(position["strategy_id"], 0) + 1
        per_symbol[position["symbol"]] = per_symbol.get(position["symbol"], 0) + 1
    broker = _broker_positions(status)
    return {
        "contract": CONTRACT,
        "account": _account(status),
        "policy": policy,
        "policy_version": policy_doc["version"],
        "exposure": {
            "open_positions": len(positions),
            "pending_orders": len([order for order in orders if order["state"] in ("prepared", "sending", "submitted")]),
            "per_strategy": per_strategy,
            "per_symbol": per_symbol,
            "available": True,
        },
        "performance": _performance(status),
        "session": _session(status),
        "broker_positions": broker,
        "strategies": strategies,
        "data_status": "available",
    }


@router.get("/overview")
def overview(request: Request) -> dict[str, Any]:
    control.guard(request)
    return overview_snapshot()


def _broker_positions(status: Mapping[str, Any]) -> dict[str, Any]:
    """Fail closed until a ticket-filtered broker-position projection exists.

    MT5Bridge.snapshot() enumerates every broker position and pending order.
    This endpoint must never call it while a protected ticket is excluded.
    """
    return {
        "available": False,
        "positions": [],
        "error": "broker position enumeration is disabled; use Core's position-free account projection",
        "source": "disabled_protected_position_boundary",
    }


def _performance(status: Mapping[str, Any] | None) -> dict[str, Any]:
    if status is None:
        return {"closed_trades": 0, "wins": 0, "losses": 0, "win_rate": None, "net_pnl": 0.0,
                "profit_factor": None, "signals_generated": 0, "evaluations": 0,
                "order_states": {}, "note": "no trading runtime: no performance is reported"}
    orders = status.get("orders", [])
    events = status.get("events", [])
    closed = [order for order in orders if order.get("state") == "closed"]
    pnls: list[float] = []
    for order in closed:
        result = order.get("result")
        if isinstance(result, str):
            try:
                result = json.loads(result)
            except ValueError:
                result = {}
        if isinstance(result, dict) and isinstance(result.get("realised_pnl"), (int, float)):
            pnls.append(float(result["realised_pnl"]))
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    states: dict[str, int] = {}
    for order in orders:
        states[order.get("state")] = states.get(order.get("state"), 0) + 1
    return {
        "closed_trades": len(pnls), "wins": len(wins), "losses": len(losses),
        "win_rate": (len(wins) / len(pnls)) if pnls else None,
        "net_pnl": round(sum(pnls), 10),
        "profit_factor": (gross_profit / gross_loss) if gross_loss > 0 else None,
        "signals_generated": len([event for event in events if event.get("kind") == "signal"]),
        "evaluations": len([event for event in events if event.get("kind") == "decision"]),
        "order_states": states,
        "note": ("closed trades only; pnl is the broker result recorded on the order"
                 if pnls else "no closed trade has recorded a realised result"),
    }


# ── policy ───────────────────────────────────────────────────────────────────
@router.get("/policy")
def get_policy(request: Request) -> dict[str, Any]:
    control.guard(request)
    return _policy_store().get()["policy"]


class PolicyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_mode: str | None = None
    demo_only: bool | None = None
    max_concurrent_strategies: int | None = None
    max_concurrent_positions: int | None = None
    max_pending_orders: int | None = None
    risk_per_trade_pct: float | None = None
    max_daily_loss_pct: float | None = None
    max_portfolio_exposure_pct: float | None = None
    min_confidence: float | None = None
    min_risk_reward: float | None = None
    allowed_symbols: list[str] | None = None
    allowed_sides: list[str] | None = None
    monitor_seconds: int | None = None
    observation_interval_seconds: int | None = None


@router.put("/policy")
def update_policy(body: PolicyPatch, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    patch = {key: value for key, value in body.model_dump().items() if value is not None}
    if patch.get("execution_mode") == "auto":
        raise HTTPException(409, detail={
            "code": "auto_mode_requires_core_approval",
            "detail": "Market Desk cannot enable automatic execution. Keep observe/manual; demo/live activation remains a separate Core-owned approval.",
        })
    try:
        document = _policy_store().patch(patch, actor=control._actor(request))
    except MarketPolicyError as exc:
        raise HTTPException(422, detail={"code": "policy_rejected", "detail": str(exc)}) from exc
    control.audit(request, "market.policy.update", "market-policy", "ok",
                  {"version": document["version"], "fields": sorted(patch)})
    return document["policy"]


@router.get("/policy/history")
def policy_history(request: Request, limit: int = 50) -> dict[str, Any]:
    control.guard(request)
    return {"history": _policy_store().history(limit), "version": _policy_store().get()["version"]}


# ── strategies ───────────────────────────────────────────────────────────────
@router.get("/strategies")
def strategies(request: Request) -> dict[str, Any]:
    control.guard(request)
    return {"strategies": _strategy_registry().records()}


class StrategyPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: str | None = None
    execution_enabled: bool | None = None
    risk_budget_pct: float | None = None


@router.patch("/strategies/{strategy_id}")
def patch_strategy(strategy_id: str, body: StrategyPatch, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    patch = {key: value for key, value in body.model_dump().items() if value is not None}
    if not patch:
        raise HTTPException(422, detail={"code": "empty_patch", "detail": "no fields supplied"})
    try:
        record = _strategy_registry().patch(strategy_id, patch, actor=control._actor(request))
    except MarketPolicyError as exc:
        raise HTTPException(422, detail={"code": "strategy_rejected", "detail": str(exc)}) from exc
    control.audit(request, "market.strategy.patch", strategy_id, "ok", patch)
    return record


# ── observation ──────────────────────────────────────────────────────────────
class ObserveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str = Field(default="recorded", max_length=40)
    symbols: list[str] = Field(default_factory=list, max_length=24)
    timeframe: str = Field(default=DEFAULT_TIMEFRAME, max_length=8)
    bars: int = Field(default=DEFAULT_BARS, ge=60, le=5000)


@router.post("/observe")
def observe(body: ObserveBody, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    policy_doc = _policy_store().get()
    policy = policy_doc["policy"]
    symbols = body.symbols or policy["allowed_symbols"][:6]
    if body.source == "simulated":
        raise HTTPException(409, detail={
            "code": "synthetic_data_refused",
            "detail": "Core will not generate a synthetic series and present it beside real market "
                      "evidence. Use a real provider, or run the evaluation engine on a recorded dataset.",
        })
    evaluations: list[dict[str, Any]] = []
    opportunities: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    data_quality: dict[str, Any] = {"source": body.source, "timeframe": body.timeframe,
                                    "symbols_requested": len(symbols), "policy_version": policy_doc["version"]}
    for symbol in symbols[:12]:
        fetched = fetch_bars(symbol, source=body.source, timeframe=body.timeframe, bars=body.bars)
        if fetched["status"] != "available":
            errors.append({"symbol": symbol, "error": fetched["detail"]})
            continue
        bars = fetched["bars"]
        evidence = _lean_evidence(bars, symbol, body.timeframe)
        try:
            from modules.strategy_manager import assess_with_context

            decision = assess_with_context(bars, {"symbol": symbol,
                                                  "timeframe": body.timeframe,
                                                  "source": fetched["source"]})
        except Exception as exc:
            errors.append({"symbol": symbol, "error": f"assessment failed: {type(exc).__name__}"})
            continue
        evaluation_id = "evaluation-" + uuid.uuid4().hex[:12]
        state = "signal" if decision.get("side") in ("buy", "sell") else "abstain"
        evaluations.append({
            "at": _iso(bars[-1]["timestamp"]) or _iso(time.time()),
            "strategy_id": decision.get("strategy") or "auto",
            "symbol": symbol,
            "state": state,
            "confidence": decision.get("confidence"),
            "detail": {
                "reasoning": [decision.get("reason") or decision.get("selection_reason") or ""],
                "signal": None,
                "features": {"strategy_evidence": decision.get("evidence") or {},
                             "quantitative": evidence,
                             "candidates": decision.get("candidates") or [],
                             "selection_reason": decision.get("selection_reason"),
                             "assessment_complete": decision.get("assessment_complete"),
                             "bar_timestamp": decision.get("bar"),
                             "evaluation_id": evaluation_id,
                             "data_source": fetched["source"]},
            },
        })
        if state != "signal":
            continue
        entry = _first(decision, "entry", "price")
        stop = _first(decision, "stop_loss", "stop")
        target = _first(decision, "take_profit", "target")
        risk_reward = None
        if entry is not None and stop is not None and target is not None:
            risk = abs(float(entry) - float(stop))
            reward = abs(float(target) - float(entry))
            risk_reward = round(reward / risk, 4) if risk > 0 else None
        opportunity = {
            "signal_id": "signal-" + uuid.uuid4().hex[:16],
            "evaluation_id": evaluation_id,
            "strategy_id": decision.get("strategy") or "auto",
            "symbol": symbol,
            "timeframe": body.timeframe,
            "side": decision["side"],
            "entry": entry,
            "stop_loss": stop,
            "take_profit": target,
            "risk_reward": risk_reward,
            "confidence": decision.get("confidence"),
            "reasons": [decision.get("reason") or ""],
            "invalidation": [decision.get("invalidation") or "stop loss or changed regime"],
            "created_at": _iso(bars[-1]["timestamp"]) or _iso(time.time()),
            "data_source": fetched["source"],
            "quantitative_evidence_id": (evidence or {}).get("evidence_ids"),
        }
        verdict = eligibility(policy, opportunity)
        opportunity.update({"eligible": verdict["eligible"],
                            "eligibility_reason": ("; ".join(verdict["reasons"]) if verdict["reasons"]
                                                   else "within the persisted policy")})
        opportunities.append(opportunity)
    data_quality["symbols_evaluated"] = len(evaluations)
    data_quality["symbols_failed"] = len(errors)
    control.audit(request, "market.observe", f"{body.source}:{len(symbols)}", "ok",
                  {"evaluations": len(evaluations), "signals": len(opportunities),
                   "errors": len(errors)})
    return {"contract": CONTRACT, "evaluations": evaluations, "opportunities": opportunities,
            "errors": errors, "data_quality": data_quality, "policy_version": policy_doc["version"]}


def _first(decision: Mapping[str, Any], *keys: str) -> float | None:
    for key in keys:
        value = decision.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return None


@router.post("/tick")
def tick(request: Request) -> dict[str, Any]:
    """One observation pass over the policy's symbols. Never submits an order."""
    control.guard(request, mutation=True)
    policy = _policy_store().get()["policy"]
    body = ObserveBody(source="recorded", symbols=policy["allowed_symbols"][:6],
                       timeframe=DEFAULT_TIMEFRAME, bars=DEFAULT_BARS)
    result = observe(body, request)
    return {"opportunities": result["opportunities"], "errors": result["errors"],
            "execution": "none: a tick is an observation, not an execution",
            "data_quality": result["data_quality"]}


# ── orders, positions, history, account ──────────────────────────────────────
@router.get("/orders")
def orders(request: Request) -> dict[str, Any]:
    control.guard(request)
    return {"orders": _orders_impl(_trading())}


@router.get("/positions")
def positions(request: Request) -> dict[str, Any]:
    control.guard(request)
    runtime = _trading()
    status = runtime.status()
    return {"positions": _positions(status), "broker": _broker_positions(status)}


@router.get("/history")
def history(request: Request) -> dict[str, Any]:
    control.guard(request)
    status = _trading().status()
    return {"evaluations": _evaluations_from_events(status),
            "orders": _project_orders(status),
            "positions": _positions(status),
            "sessions": status.get("sessions", [])[:20]}


def _evaluations_from_events(status: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows = []
    for event in status.get("events", []):
        if event.get("kind") not in ("decision", "signal"):
            continue
        payload = event.get("payload") or {}
        rows.append({
            "at": _iso(event.get("created")) or "",
            "strategy_id": payload.get("strategy") or "unknown",
            "symbol": payload.get("symbol") or "",
            "state": "signal" if event.get("kind") == "signal" else "evaluated",
            "confidence": payload.get("confidence"),
            "detail": {"reasoning": [payload.get("reason") or ""], "signal": None,
                       "features": payload.get("evidence") or {}},
        })
    return rows


@router.get("/account")
def account(request: Request) -> dict[str, Any]:
    control.guard(request)
    runtime = _trading()
    status = runtime.status()
    result = _account(status)
    result["controls"] = _controls(status)
    adapter = getattr(runtime, "adapters", {}).get("mt5")
    if adapter is not None and callable(getattr(adapter, "account_projection", None)):
        try:
            result["mt5"] = adapter.account_projection()
        except Exception as exc:
            # Do not leak terminal paths, account identifiers or provider errors.
            result["mt5"] = {"connected": False, "available": False, "error": type(exc).__name__}
    else:
        result["mt5"] = {
            "connected": False,
            "available": False,
            "error": "MT5 account telemetry adapter is not bound",
        }
    return result


def _controls(status: Mapping[str, Any]) -> dict[str, Any]:
    from modules.trading_session_api import demo_control_policy

    return demo_control_policy(status)


@router.post("/session/start")
def session_start(request: Request) -> dict[str, Any]:
    """Start observation. A session is not an execution grant."""
    control.guard(request, mutation=True)
    runtime = _trading()
    policy = _policy_store().get()["policy"]
    started = []
    errors = []
    adapter = "mt5" if "mt5" in getattr(runtime, "adapters", {}) else next(
        iter(getattr(runtime, "adapters", {}) or {}), None)
    if adapter is None:
        raise HTTPException(409, detail={"code": "no_adapter",
                                         "detail": "no trading adapter is bound in this Core process"})
    if adapter == "mt5":
        raise _mt5_position_boundary()
    for symbol in policy["allowed_symbols"][:6]:
        try:
            runtime.observe(adapter, symbol)
            started.append({"adapter": adapter, "symbol": symbol})
        except Exception as exc:
            errors.append({"symbol": symbol, "error": f"{type(exc).__name__}"})
    control.audit(request, "market.session.start", adapter, "ok" if started else "refused",
                  {"started": len(started), "errors": len(errors)})
    if not started:
        raise HTTPException(409, detail={"code": "session_not_started", "errors": errors})
    return {"observation_started": True, "execution_started": False,
            "observers": started, "errors": errors,
            "detail": "observation only; execution requires a scoped activation handshake"}


@router.post("/session/stop")
def session_stop(request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    runtime = _trading()
    runtime.stop(None)
    control.audit(request, "market.session.stop", "all", "ok")
    return {"stopped": True, "detail": "observation workers stopped; open positions are untouched"}


@router.post("/reconcile")
def reconcile(request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    runtime = _trading()
    results = []
    for adapter_name, adapter in (getattr(runtime, "adapters", {}) or {}).items():
        if adapter_name == "mt5":
            results.append({"adapter": "mt5", "available": False,
                            "error": "blocked by protected-position boundary; no MT5 reconciliation query was made"})
            continue
        if not callable(getattr(adapter, "reconcile", None)):
            continue
        try:
            results.append({"adapter": adapter_name, "result": adapter.reconcile(None)})
        except Exception as exc:
            results.append({"adapter": adapter_name, "error": f"{type(exc).__name__}"})
    reconciled = any("result" in item for item in results)
    control.audit(request, "market.reconcile", "adapters",
                  "ok" if reconciled else "blocked", {"adapted": len(results)})
    return {"reconciled": reconciled, "results": results}


# ── execution (two-phase, never implicit) ────────────────────────────────────
class ExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    signal: dict[str, Any]
    confirm: bool = False


@router.post("/execute")
def execute(body: ExecuteBody, request: Request) -> dict[str, Any]:
    """Prepare a scoped proposal. Activation stays an explicit second step."""
    control.guard(request, mutation=True)
    if not body.confirm:
        raise HTTPException(409, detail={"code": "confirmation_required",
                                         "detail": "an execution requires explicit confirmation"})
    policy = _policy_store().get()["policy"]
    if policy["execution_mode"] == "observe":
        raise HTTPException(409, detail={
            "code": "observe_mode",
            "detail": "execution mode is observe; change the persisted policy before submitting",
        })
    verdict = eligibility(policy, body.signal)
    if not verdict["eligible"]:
        raise HTTPException(409, detail={"code": "policy_refused", "reasons": verdict["reasons"]})
    runtime = _trading()
    adapter = body.signal.get("adapter") or ("mt5" if "mt5" in getattr(runtime, "adapters", {}) else None)
    if adapter is None:
        raise HTTPException(409, detail={"code": "no_adapter", "detail": "no trading adapter is bound"})
    if adapter == "mt5":
        raise _mt5_position_boundary()
    try:
        proposal = runtime.propose(adapter, str(body.signal.get("symbol")),
                                   int(policy["monitor_seconds"]),
                                   {"risk_per_trade_pct": policy["risk_per_trade_pct"]})
    except Exception as exc:
        raise HTTPException(409, detail={"code": "proposal_refused",
                                         "detail": f"{type(exc).__name__}"}) from exc
    control.audit(request, "market.execute.propose", str(body.signal.get("symbol")), "prepared",
                  {"adapter": adapter})
    return {"submitted": False, "requires_activation": True, "proposal": proposal,
            "detail": "a proposal is a review artefact; activation requires its id, spec_hash and "
                      "the explicit ACTIVATE_BOUNDED_DEMO_SESSION acknowledgement"}


class ActivateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    spec_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    acknowledgement: str


@router.post("/session/activate")
def session_activate(body: ActivateBody, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    if body.acknowledgement != "ACTIVATE_BOUNDED_DEMO_SESSION":
        raise HTTPException(409, detail={"code": "acknowledgement_required",
                                         "detail": "exact acknowledgement literal required"})
    runtime = _trading()
    try:
        proposal = runtime.session(body.id)
    except ValueError:
        proposal = None
    if proposal and proposal.get("spec", {}).get("adapter") == "mt5":
        raise _mt5_position_boundary()
    try:
        result = runtime.activate(body.id, body.spec_hash)
    except PermissionError as exc:
        raise HTTPException(403, detail={"code": "activation_denied", "detail": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(409, detail={"code": "activation_refused", "detail": str(exc)}) from exc
    control.audit(request, "market.session.activate", body.id, "ok")
    return {"activated": True, "session": result}


class CloseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    volume: float | None = Field(default=None, gt=0)


class ModifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    stop_loss: float | None = None
    take_profit: float | None = None


@router.post("/positions/{position_id}/close")
def close_position(position_id: str, body: CloseBody, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    raise _mt5_position_boundary()


@router.post("/positions/{position_id}/modify")
def modify_position(position_id: str, body: ModifyBody, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    raise HTTPException(409, detail={
        "code": "modify_not_implemented_by_owner",
        "detail": "CoreTradingSessions has no stop/target amendment path; a stop change must not be "
                  "invented at the API layer. Use the broker terminal or add an adapter operation.",
    })


# ── correlation and exposure ─────────────────────────────────────────────────
@router.get("/correlation")
def correlation(request: Request, source: str = "recorded", timeframe: str = "1d",
                symbols: str = "", bars: int = 400) -> dict[str, Any]:
    control.guard(request)
    policy = _policy_store().get()["policy"]
    selected = [part.strip() for part in symbols.split(",") if part.strip()] or policy["allowed_symbols"][:6]
    if len(selected) < 2:
        raise HTTPException(422, detail={"code": "insufficient_instruments",
                                         "detail": "correlation needs at least two instruments"})
    closes: dict[str, list[float]] = {}
    provenance: dict[str, Any] = {}
    failures: list[dict[str, str]] = []
    for symbol in selected:
        fetched = fetch_bars(symbol, source=source, timeframe=timeframe, bars=bars)
        if fetched["status"] != "available":
            failures.append({"symbol": symbol, "error": fetched["detail"]})
            continue
        closes[symbol] = [bar["close"] for bar in fetched["bars"]]
        provenance[symbol] = {"bars": len(fetched["bars"]),
                              "source": fetched["source"],
                              "last_timestamp": fetched["bars"][-1]["timestamp"]}
    if len(closes) < 2:
        raise HTTPException(409, detail={"code": "correlation_unavailable",
                                         "detail": "fewer than two instruments produced bars",
                                         "failures": failures})
    try:
        returns = portfolio_risk.returns_from_prices(closes)
        matrix = portfolio_risk.correlation_matrix(returns)
    except portfolio_risk.RiskInputError as exc:
        raise HTTPException(409, detail={"code": "correlation_rejected",
                                         "detail": str(exc), "failures": failures}) from exc
    return {
        "contract": CONTRACT,
        "data_status": "available" if not failures else "partial",
        "source": source,
        "timeframe": timeframe,
        "provenance": provenance,
        "failures": failures,
        **matrix,
        "price_series": closes,
    }


@router.get("/snapshot")
def snapshot(request: Request, symbol: str = "BTCUSDm", source: str = "recorded",
             timeframe: str = "5m") -> dict[str, Any]:
    control.guard(request)
    fetched = fetch_bars(symbol, source=source, timeframe=timeframe, bars=120)
    if fetched["status"] != "available":
        raise HTTPException(409, detail={"code": "snapshot_unavailable",
                                         "detail": fetched["detail"], "symbol": symbol})
    latest = fetched["bars"][-1]
    evidence = _lean_evidence(fetched["bars"], symbol, timeframe)
    return {
        "contract": CONTRACT,
        "snapshot_id": "snapshot-" + uuid.uuid4().hex[:12],
        "symbol": symbol,
        "timeframe": timeframe,
        "timestamp": _iso(latest["timestamp"]),
        "source": fetched["source"],
        "data_status": "available",
        "latest_bar": {key: latest[key] for key in ("open", "high", "low", "close", "volume")},
        "bars": len(fetched["bars"]),
        "quantitative_evidence_id": (evidence or {}).get("evidence_ids"),
        "quantitative_status": (evidence or {}).get("status"),
    }


class ExposureBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    positions: list[dict[str, Any]] = Field(min_length=1, max_length=500)
    instrument_metadata: dict[str, dict[str, Any]]
    prices: dict[str, float]
    currency_rates: dict[str, float] = Field(default_factory=lambda: {"USD": 1.0})
    equity: float | None = Field(default=None, gt=0)
    base_currency: str = "USD"
    max_position_notional: float | None = Field(default=None, gt=0)
    return_series: dict[str, list[float]] = Field(default_factory=dict)
    volatilities: dict[str, float] = Field(default_factory=dict)


@router.post("/exposure")
def exposure(body: ExposureBody, request: Request) -> dict[str, Any]:
    """Pure exposure calculation. Inputs are supplied, so provenance is exact."""
    control.guard(request)
    try:
        report = portfolio_risk.exposure_report(
            body.positions,
            instrument_metadata=body.instrument_metadata,
            prices=body.prices,
            currency_rates=body.currency_rates,
            base_currency=body.base_currency,
            equity=body.equity,
            max_position_notional=body.max_position_notional,
        )
    except portfolio_risk.RiskInputError as exc:
        raise HTTPException(422, detail={"code": "exposure_rejected", "detail": str(exc)}) from exc
    result: dict[str, Any] = {"contract": CONTRACT, "exposure": report,
                              "calculation_timestamp": _iso(time.time())}
    if body.return_series and body.volatilities:
        try:
            matrix = portfolio_risk.correlation_matrix(body.return_series)
            result["correlated"] = portfolio_risk.correlated_exposure(
                report, matrix, vol_annualised=body.volatilities)
            result["correlation"] = matrix
        except portfolio_risk.RiskInputError as exc:
            result["correlated"] = {"available": False, "reason": str(exc)}
    return result


@router.get("/exposure")
def exposure_from_runtime(request: Request) -> dict[str, Any]:
    """Exposure derived from the broker's own positions, with stated assumptions."""
    control.guard(request)
    status = _trading().status()
    broker = _broker_positions(status)
    if not broker.get("available"):
        raise HTTPException(409, detail={"code": "exposure_unavailable",
                                         "detail": broker.get("error") or "no broker positions"})
    positions = []
    for row in broker.get("positions") or []:
        if not isinstance(row, Mapping):
            continue
        positions.append({
            "position_id": row.get("ticket") or row.get("id"),
            "strategy_id": row.get("comment") or "broker",
            "symbol": row.get("symbol"),
            "side": "buy" if float(row.get("type", 0) or 0) == 0 else "sell",
            "volume": row.get("volume"),
        })
    symbols = {position["symbol"] for position in positions if position.get("symbol")}
    metadata = {symbol: {"contract_size": 1.0, "quote_currency": _quote_currency(symbol),
                         "asset_class": _asset_class(symbol)}
                for symbol in symbols}
    prices: dict[str, float] = {}
    missing: list[str] = []
    for symbol in symbols:
        fetched = fetch_bars(symbol, source="recorded", timeframe="5m", bars=60)
        if fetched["status"] == "available":
            prices[symbol] = fetched["bars"][-1]["close"]
        else:
            missing.append(symbol)
    if missing:
        raise HTTPException(409, detail={
            "code": "exposure_unavailable",
            "detail": "no market price for " + ", ".join(sorted(missing)) +
                      "; an unconverted position is never silently dropped",
        })
    try:
        report = portfolio_risk.exposure_report(
            positions, instrument_metadata=metadata, prices=prices,
            currency_rates={"USD": 1.0}, base_currency="USD")
    except portfolio_risk.RiskInputError as exc:
        raise HTTPException(409, detail={"code": "exposure_rejected", "detail": str(exc)}) from exc
    return {"contract": CONTRACT, "exposure": report,
            "assumptions": {
                "instrument_mapping": "contract size 1 and quote currency inferred from the symbol; "
                                      "supply POST /market/exposure for validated metadata",
                "price_source": "latest recorded 5m close from the configured provider",
                "currency_conversion": "USD only; other currencies are refused",
            },
            "calculation_timestamp": _iso(time.time())}


def _quote_currency(symbol: str) -> str:
    upper = (symbol or "").upper()
    for code in ("USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD"):
        if upper.endswith(code) or upper.endswith(code + "M") or upper.endswith(code + "C"):
            return code
    return "USD"


def _asset_class(symbol: str) -> str:
    upper = (symbol or "").upper()
    if upper.endswith(("M", "C")) and any(token in upper for token in ("BTC", "ETH", "SOL")):
        return "crypto"
    if "XAU" in upper or "XAG" in upper:
        return "metal"
    return "forex"


# ── evaluation jobs ──────────────────────────────────────────────────────────
class BacktestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str = Field(min_length=1, max_length=40)
    source: str = Field(default="recorded", max_length=40)
    timeframe: str = Field(default="5m", max_length=8)
    bar_count: int = Field(default=500, ge=120, le=5000)
    split: str = Field(default="full", pattern="^(full|development|validation|holdout)$")
    parameters: dict[str, Any] = Field(default_factory=dict)


def _job_store() -> Any:
    from modules.evaluation_jobs import EvaluationJobStore, default_store_path

    return EvaluationJobStore(default_store_path())


@router.post("/backtest")
def backtest(body: BacktestBody, request: Request) -> dict[str, Any]:
    """Submit an evaluation job. Returns the durable job id immediately."""
    control.guard(request, mutation=True)
    fetched = fetch_bars(body.symbol, source=body.source, timeframe=body.timeframe,
                         bars=body.bar_count)
    if fetched["status"] != "available":
        raise HTTPException(409, detail={"code": "dataset_unavailable",
                                         "detail": fetched["detail"], "symbol": body.symbol})
    try:
        job = _job_store().submit(
            symbol=body.symbol, timeframe=body.timeframe, candles=fetched["bars"],
            split=body.split, parameters=body.parameters,
            source=fetched["source"], requested_by=control._actor(request),
        )
    except Exception as exc:
        message = str(exc)
        if message.startswith("dataset_rejected") or message.startswith("candles are not"):
            raise HTTPException(422, detail={"code": "dataset_rejected", "detail": message}) from exc
        raise
    control.audit(request, "market.backtest.submit", body.symbol, "accepted",
                  {"job_id": job["job_id"], "bars": len(fetched["bars"])})
    return {"job_id": job["job_id"], "state": job["state"], "symbol": body.symbol,
            "split": body.split, "bars": len(fetched["bars"]),
            "dataset_sha256": job["dataset_sha256"],
            "status_url": f"/market/evaluations/{job['job_id']}"}


@router.get("/evaluations")
def evaluations(request: Request, limit: int = 25) -> dict[str, Any]:
    control.guard(request)
    return {"evaluations": _job_store().list(limit), "contract": "niblit.lean-evaluation/1"}


@router.get("/evaluations/{job_id}")
def evaluation_status(job_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    from modules.evaluation_jobs import JobNotFound

    try:
        job = _job_store().status(job_id)
        job["events"] = _job_store().events(job_id)
    except JobNotFound as exc:
        raise HTTPException(404, detail={"code": "evaluation_not_found", "detail": str(exc)}) from exc
    return job


@router.get("/evaluations/{job_id}/results")
def evaluation_results(job_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    from modules.evaluation_jobs import JobNotComplete, JobNotFound

    try:
        return _job_store().results(job_id)
    except JobNotFound as exc:
        raise HTTPException(404, detail={"code": "evaluation_not_found", "detail": str(exc)}) from exc
    except JobNotComplete as exc:
        raise HTTPException(409, detail={"code": "evaluation_not_complete", "detail": str(exc)}) from exc


@router.post("/evaluations/{job_id}/cancel")
def evaluation_cancel(job_id: str, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    from modules.evaluation_jobs import JobNotFound, JobRejected

    try:
        job = _job_store().cancel(job_id)
    except JobNotFound as exc:
        raise HTTPException(404, detail={"code": "evaluation_not_found", "detail": str(exc)}) from exc
    except JobRejected as exc:
        raise HTTPException(409, detail={"code": "cancellation_refused", "detail": str(exc)}) from exc
    control.audit(request, "market.evaluation.cancel", job_id, "ok")
    return job


# ── governance policy lifecycle ──────────────────────────────────────────────
def _governance() -> Any:
    from modules.policy_lifecycle import PolicyStore

    base = control.data_dir()
    return PolicyStore(base / "policies.sqlite3")


class PolicyCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_id: str = Field(min_length=1, max_length=120)
    owner: str = Field(min_length=1, max_length=120)
    version: str = Field(default="1.0.0", max_length=32)
    scope: dict[str, Any] = Field(default_factory=dict)
    rules: dict[str, Any] = Field(min_length=1)
    effective_from: float | None = None
    expires_at: float | None = None


class PolicyTransition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to_state: str = Field(max_length=24)
    reason: str | None = Field(default=None, max_length=500)
    rules: dict[str, Any] | None = None


class PaperDemoExecuteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    paper_run_id: str | None = Field(default=None, min_length=4, max_length=80)
    position_id: str | None = Field(default=None, min_length=4, max_length=80)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=120,
                                        pattern=r"^[A-Za-z0-9._:-]+$")


class PaperDemoCloseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    execution_id: str | None = Field(default=None, min_length=4, max_length=120)
    position_ticket: int | None = Field(default=None, gt=0)
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=120,
                                        pattern=r"^[A-Za-z0-9._:-]+$")


class PaperRunBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: Literal["EURUSDm"] = "EURUSDm"
    timeframe: Literal["5m"] = "5m"
    side: Literal["long", "short"]
    volume: float = Field(gt=0, le=0.10, allow_inf_nan=False)
    stop_loss: float = Field(gt=0, allow_inf_nan=False)
    take_profit: float = Field(gt=0, allow_inf_nan=False)
    idempotency_key: str = Field(min_length=8, max_length=120, pattern=r"^[A-Za-z0-9._:-]+$")
    bar_count: int = Field(default=500, ge=120, le=5000)
    split: Literal["full", "development", "validation", "holdout"] = "holdout"
    parameters: dict[str, Any] = Field(default_factory=dict)


def _paper_ledger() -> Any:
    from .paper_loop import PaperRunLedger, default_ledger_path

    return PaperRunLedger(default_ledger_path())


@router.get("/paper/runs")
def paper_runs(request: Request, limit: int = 20) -> dict[str, Any]:
    """List recent paper runs and the ledger chain state for the Market Desk."""
    control.guard(request)
    ledger = _paper_ledger()
    return {"runs": ledger.recent(limit), "ledger": ledger.verify_chain()}


@router.get("/paper/quote")
def paper_quote(request: Request) -> dict[str, Any]:
    """Fresh MT5 tick for the Market Desk paper-loop form; never invents a price."""
    control.guard(request)
    from . import paper_loop

    try:
        return paper_loop.default_quote_provider(paper_loop.SYMBOL)
    except paper_loop.PaperLoopError as exc:
        raise HTTPException(exc.status_code, detail={"code": exc.code, "detail": exc.message}) from exc


@router.post("/paper/run")
def paper_run(body: PaperRunBody, request: Request) -> dict[str, Any]:
    """Run one deterministic paper cycle and store its durable proof record."""
    control.guard(request, mutation=True)
    from . import paper_loop

    actor = control._actor(request)
    try:
        result = paper_loop.run_paper(
            symbol=body.symbol, timeframe=body.timeframe, side=body.side,
            volume=body.volume, stop_loss=body.stop_loss, take_profit=body.take_profit,
            idempotency_key=body.idempotency_key, bar_count=body.bar_count,
            split=body.split, parameters=body.parameters, actor=actor,
        )
    except paper_loop.PaperLoopError as exc:
        control.audit(request, "market.paper.run", body.idempotency_key, "refused",
                      {"code": exc.code, "run_id": exc.run_id,
                       "status": exc.status_code})
        detail: dict[str, Any] = {"code": exc.code, "detail": exc.message}
        if exc.run_id:
            detail["run_id"] = exc.run_id
        if exc.ledger:
            detail["ledger"] = exc.ledger
        raise HTTPException(exc.status_code, detail=detail) from exc
    evaluation = result.get("evaluation") or {}
    outcome = str(result.get("status") or "unknown")
    control.audit(request, "market.paper.run", body.idempotency_key, outcome,
                  {"run_id": result.get("run_id"), "status": outcome,
                   "duplicate": bool(result.get("duplicate")),
                   "dataset_sha256": evaluation.get("dataset_sha256"),
                   "result_sha256": evaluation.get("result_sha256")})
    return result


@router.get("/paper/demo-executions")
def paper_demo_executions(request: Request, limit: int = 20) -> dict[str, Any]:
    """List recent governed demo executions and their hash-chain state."""
    control.guard(request)
    from .demo_execution import DemoExecutionLedger, default_execution_ledger_path

    ledger = DemoExecutionLedger(default_execution_ledger_path())
    return {"executions": ledger.recent(limit), "ledger": ledger.verify_chain()}


@router.get("/paper/demo-executions/{execution_id}")
def paper_demo_execution_status(execution_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    from .demo_execution import DemoExecutionLedger, default_execution_ledger_path

    found = DemoExecutionLedger(default_execution_ledger_path()).get(execution_id)
    if found is None:
        raise HTTPException(404, detail={"code": "demo_execution_not_found",
                                         "detail": f"no demo execution {execution_id}"})
    return {**found["payload"], "duplicate": False, "ledger": found["ledger"]}


@router.post("/paper/demo-execute")
def paper_demo_execute(body: PaperDemoExecuteBody, request: Request) -> dict[str, Any]:
    """Place one governed demo order for an open paper position and read it back."""
    control.guard(request, mutation=True)
    from . import demo_execution

    actor = control._actor(request)
    audit_key = body.idempotency_key or "demo-execute"
    try:
        result = demo_execution.execute_paper_demo(
            paper_run_id=body.paper_run_id, position_id=body.position_id,
            idempotency_key=body.idempotency_key, actor=actor,
        )
    except demo_execution.DemoExecutionError as exc:
        control.audit(request, "market.paper.demo_execute", audit_key, "refused",
                      {"code": exc.code, "status": exc.status_code,
                       "execution_id": exc.execution_id})
        detail: dict[str, Any] = {"code": exc.code, "detail": exc.message}
        if exc.execution_id:
            detail["execution_id"] = exc.execution_id
        if exc.execution:
            detail["execution"] = exc.execution
        raise HTTPException(exc.status_code, detail=detail) from exc
    outcome = str(result.get("status") or "unknown")
    control.audit(request, "market.paper.demo_execute",
                  str(result.get("idempotency_key") or audit_key), outcome,
                  {"execution_id": result.get("execution_id"),
                   "paper_position_id": result.get("paper_position_id"),
                   "status": outcome, "duplicate": bool(result.get("duplicate")),
                   "symbol": (result.get("request") or {}).get("symbol"),
                   "side": (result.get("request") or {}).get("side"),
                   "volume": (result.get("request") or {}).get("volume"),
                   "ticket_id": result.get("ticket_id"),
                   "trace_id": result.get("trace_id"),
                   "fill": result.get("fill"),
                   "readback_verified": result.get("readback_verified")})
    return result


@router.get("/paper/demo-closes")
def paper_demo_closes(request: Request, limit: int = 20) -> dict[str, Any]:
    """List recent governed demo closes and their hash-chain state."""
    control.guard(request)
    from .demo_close import DemoCloseLedger, default_close_ledger_path

    ledger = DemoCloseLedger(default_close_ledger_path())
    return {"closes": ledger.recent(limit), "ledger": ledger.verify_chain()}


@router.get("/paper/demo-closes/{close_id}")
def paper_demo_close_status(close_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    from .demo_close import DemoCloseLedger, default_close_ledger_path

    found = DemoCloseLedger(default_close_ledger_path()).get(close_id)
    if found is None:
        raise HTTPException(404, detail={"code": "demo_close_not_found",
                                         "detail": f"no demo close {close_id}"})
    return {**found["payload"], "duplicate": False, "ledger": found["ledger"]}


@router.post("/paper/demo-close")
def paper_demo_close(body: PaperDemoCloseBody, request: Request) -> dict[str, Any]:
    """Close one open demo position through Core and Cloud and read it back."""
    control.guard(request, mutation=True)
    from . import demo_close

    actor = control._actor(request)
    audit_key = body.idempotency_key or "demo-close"
    try:
        result = demo_close.execute_demo_close(
            execution_id=body.execution_id, position_ticket=body.position_ticket,
            idempotency_key=body.idempotency_key, actor=actor,
        )
    except demo_close.DemoCloseError as exc:
        control.audit(request, "market.paper.demo_close", audit_key, "refused",
                      {"code": exc.code, "status": exc.status_code,
                       "close_id": exc.close_id})
        detail: dict[str, Any] = {"code": exc.code, "detail": exc.message}
        if exc.close_id:
            detail["close_id"] = exc.close_id
        if exc.close:
            detail["close"] = exc.close
        raise HTTPException(exc.status_code, detail=detail) from exc
    outcome = str(result.get("status") or "unknown")
    control.audit(request, "market.paper.demo_close",
                  str(result.get("idempotency_key") or audit_key), outcome,
                  {"close_id": result.get("close_id"),
                   "execution_id": result.get("execution_id"),
                   "position_ticket": result.get("position_ticket"),
                   "status": outcome, "duplicate": bool(result.get("duplicate")),
                   "trace_id": result.get("trace_id"),
                   "fill": result.get("fill"),
                   "readback_verified": result.get("readback_verified")})
    return result


@router.get("/paper/runs/{run_id}")
def paper_run_status(run_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    found = _paper_ledger().get(run_id)
    if found is None:
        raise HTTPException(404, detail={"code": "paper_run_not_found",
                                         "detail": f"no paper run {run_id}"})
    return {**found["payload"], "duplicate": False, "ledger": found["ledger"]}


class PaperLifecycleBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str = Field(min_length=8, max_length=120, pattern=r"^[A-Za-z0-9._:-]+$")


def _refuse_paper(request: Request, action: str, key: str, exc: Any) -> None:
    control.audit(request, action, key, "refused",
                  {"code": exc.code, "run_id": exc.run_id, "status": exc.status_code})
    detail: dict[str, Any] = {"code": exc.code, "detail": exc.message}
    if exc.run_id:
        detail["run_id"] = exc.run_id
    if exc.ledger:
        detail["ledger"] = exc.ledger
    raise HTTPException(exc.status_code, detail=detail) from exc


@router.post("/paper/open")
def paper_open(body: PaperRunBody, request: Request) -> dict[str, Any]:
    """Open one held paper position and store its durable proof record."""
    control.guard(request, mutation=True)
    from . import paper_loop

    actor = control._actor(request)
    try:
        result = paper_loop.open_paper(
            symbol=body.symbol, timeframe=body.timeframe, side=body.side,
            volume=body.volume, stop_loss=body.stop_loss, take_profit=body.take_profit,
            idempotency_key=body.idempotency_key, bar_count=body.bar_count,
            split=body.split, parameters=body.parameters, actor=actor,
        )
    except paper_loop.PaperLoopError as exc:
        _refuse_paper(request, "market.paper.open", body.idempotency_key, exc)
    outcome = str(result.get("status") or "unknown")
    evaluation = result.get("evaluation") or {}
    control.audit(request, "market.paper.open", body.idempotency_key, outcome,
                  {"run_id": result.get("run_id"), "status": outcome,
                   "duplicate": bool(result.get("duplicate")),
                   "position_id": (result.get("result") or {}).get("position_id"),
                   "dataset_sha256": evaluation.get("dataset_sha256"),
                   "result_sha256": evaluation.get("result_sha256")})
    return result


@router.post("/paper/positions/{position_id}/mark")
def paper_position_mark(position_id: str, body: PaperLifecycleBody, request: Request) -> dict[str, Any]:
    """Apply one fresh quote to a held paper position."""
    control.guard(request, mutation=True)
    from . import paper_loop

    actor = control._actor(request)
    try:
        result = paper_loop.mark_paper(position_id, body.idempotency_key, actor=actor)
    except paper_loop.PaperLoopError as exc:
        _refuse_paper(request, "market.paper.mark", body.idempotency_key, exc)
    outcome = str(result.get("status") or "unknown")
    result_body = result.get("result") or {}
    control.audit(request, "market.paper.mark", body.idempotency_key, outcome,
                  {"run_id": result.get("run_id"), "position_id": position_id,
                   "status": outcome, "duplicate": bool(result.get("duplicate")),
                   "last_mark": result_body.get("last_mark"),
                   "unrealized_pnl": result_body.get("unrealized_pnl")})
    return result


@router.post("/paper/positions/{position_id}/close")
def paper_position_close(position_id: str, body: PaperLifecycleBody, request: Request) -> dict[str, Any]:
    """Close a held paper position at the current simulated quote."""
    control.guard(request, mutation=True)
    from . import paper_loop

    actor = control._actor(request)
    try:
        result = paper_loop.close_paper(position_id, body.idempotency_key, actor=actor)
    except paper_loop.PaperLoopError as exc:
        _refuse_paper(request, "market.paper.close", body.idempotency_key, exc)
    outcome = str(result.get("status") or "unknown")
    result_body = result.get("result") or {}
    control.audit(request, "market.paper.close", body.idempotency_key, outcome,
                  {"run_id": result.get("run_id"), "position_id": position_id,
                   "status": outcome, "duplicate": bool(result.get("duplicate")),
                   "exit_price": result_body.get("exit_price"),
                   "realized_pnl": result_body.get("realized_pnl")})
    return result


@router.get("/policies")
def governance_policies(request: Request) -> dict[str, Any]:
    control.guard(request)
    return {"policies": _governance().list()}


@router.post("/policies")
def governance_create(body: PolicyCreate, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    from modules.policy_lifecycle import PolicyConflict, PolicyValidationError

    try:
        policy = _governance().create(policy_id=body.policy_id, owner=body.owner,
                                      scope=body.scope, rules=body.rules,
                                      actor=control._actor(request), version=body.version,
                                      effective_from=body.effective_from,
                                      expires_at=body.expires_at)
    except PolicyConflict as exc:
        raise HTTPException(409, detail={"code": "policy_exists", "detail": str(exc)}) from exc
    except PolicyValidationError as exc:
        raise HTTPException(422, detail={"code": "policy_rejected", "detail": str(exc)}) from exc
    control.audit(request, "governance.policy.create", body.policy_id, "draft")
    return policy


@router.get("/policies/{policy_id}")
def governance_policy(policy_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    from modules.policy_lifecycle import PolicyNotFound

    try:
        return _governance().get(policy_id)
    except PolicyNotFound as exc:
        raise HTTPException(404, detail={"code": "policy_not_found", "detail": str(exc)}) from exc


@router.post("/policies/{policy_id}/transitions")
def governance_transition(policy_id: str, body: PolicyTransition, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    from modules.policy_lifecycle import (InvalidPolicyTransition, PolicyNotFound,
                                          PolicyValidationError)

    try:
        policy = _governance().transition(policy_id, body.to_state,
                                          actor=control._actor(request),
                                          reason=body.reason, rules=body.rules)
    except PolicyNotFound as exc:
        raise HTTPException(404, detail={"code": "policy_not_found", "detail": str(exc)}) from exc
    except InvalidPolicyTransition as exc:
        raise HTTPException(409, detail={"code": "invalid_transition", "detail": str(exc)}) from exc
    except PolicyValidationError as exc:
        raise HTTPException(422, detail={"code": "policy_rejected", "detail": str(exc)}) from exc
    control.audit(request, "governance.policy.transition", policy_id, body.to_state)
    return policy


@router.get("/policies/{policy_id}/history")
def governance_history(policy_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    from modules.policy_lifecycle import PolicyNotFound

    try:
        return {"policy_id": policy_id, "transitions": _governance().history(policy_id)}
    except PolicyNotFound as exc:
        raise HTTPException(404, detail={"code": "policy_not_found", "detail": str(exc)}) from exc


__all__ = ["CONTRACT", "bind_core", "fetch_bars", "router"]
