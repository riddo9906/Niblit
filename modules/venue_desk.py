"""Unified multi-venue desk for Niblit Core.

Core is the only authorization authority. This module:

  * reads MT5 state through the isolated adapter service contract,
  * reads Binance Spot / USDⓈ-M Testnet public market data (keyless),
  * reads Freqtrade state through its REST API (read-only),
  * owns the persistent trade-intent lifecycle and approval binding,
  * revalidates every precondition immediately before an MT5 demo submission,
  * refuses live/unknown accounts, stale data and duplicate submissions.

No credentials are logged or returned. Nothing here can enable live trading.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter(prefix="/api/venues", tags=["venues"])

MT5_ADAPTER_URL = os.getenv("NIBLIT_MT5_ADAPTER_URL", "http://127.0.0.1:8793")
FREQTRADE_API_URL = os.getenv("NIBLIT_FREQTRADE_API_URL", "http://127.0.0.1:8080")
# R25: the Freqtrade API is credential-protected. Credentials are resolved from
# the environment or from Freqtrade's own config file (a reference, never a
# literal): they are used only to sign a loopback request and are never logged,
# returned through the API or included in a capability observation.
FREQTRADE_CONFIG = os.getenv("NIBLIT_FREQTRADE_CONFIG", "")
DATA_DIR = Path(os.getenv("NIBLIT_DATA_DIR", r"D:\NiblitAIOS\r21-data"))
INTENT_DB = DATA_DIR / "trading_intents.db"

ACTIVE_STATES = {"AWAITING_APPROVAL", "APPROVED", "SUBMITTING", "BROKER_ACCEPTED",
                 "OPEN", "RECONCILED", "REJECTED", "FAILED", "CANCELLED", "EXPIRED"}


# --------------------------------------------------------------------- helpers

def _db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(INTENT_DB, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("""CREATE TABLE IF NOT EXISTS intents (
        intent_id TEXT PRIMARY KEY,
        venue TEXT NOT NULL,
        account TEXT NOT NULL,
        environment TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        volume REAL NOT NULL,
        sl REAL, tp REAL,
        entry_reference REAL,
        risk_usd REAL,
        state TEXT NOT NULL,
        payload TEXT NOT NULL,
        plan_hash TEXT NOT NULL,
        approval TEXT,
        execution TEXT,
        idempotency_key TEXT NOT NULL UNIQUE,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS control (
        key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at REAL NOT NULL)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS audit (
        id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
        actor TEXT, action TEXT NOT NULL, intent_id TEXT, detail TEXT)""")
    return conn


def _audit(conn, action, *, actor=None, intent_id=None, detail=None):
    conn.execute("INSERT INTO audit(at,actor,action,intent_id,detail) VALUES(?,?,?,?,?)",
                 (time.time(), actor, action, intent_id, json.dumps(detail or {}, default=str)))
    conn.commit()


def _emergency_active(conn) -> bool:
    row = conn.execute("SELECT value FROM control WHERE key='emergency_stop'").fetchone()
    return bool(row and row["value"] == "active")


def _adapter() -> httpx.Client:
    return httpx.Client(base_url=MT5_ADAPTER_URL, timeout=25, trust_env=False)


def _adapter_failure(response=None, error=None):
    """Map adapter transport/auth/terminal states to distinct fail-closed diagnostics."""
    if error is not None:
        if isinstance(error, httpx.ConnectError):
            code, state = "adapter_unreachable", "listener_missing"
        elif isinstance(error, httpx.TimeoutException):
            code, state = "adapter_timeout", "listener_unresponsive"
        else:
            code, state = "adapter_transport_error", "transport_failed"
        return HTTPException(status_code=503, detail={
            "code": code, "state": state, "dependency": "mt5_adapter",
            "error_type": type(error).__name__, "backend_default": "paper", "dispatched": False,
        })

    try:
        body = response.json()
    except (ValueError, TypeError):
        body = {"error": "invalid_adapter_response"}
    if response.status_code in (401, 403):
        return HTTPException(status_code=503, detail={
            "code": "adapter_unauthorized", "state": "core_handshake_rejected",
            "dependency_status": response.status_code, "backend_default": "paper", "dispatched": False,
        })
    if response.status_code == 503:
        upstream = str(body.get("error") or "adapter_dependency_unavailable")
        state = ("terminal_unattached" if upstream == "terminal_unavailable" else
                 "account_unavailable" if upstream == "account_unavailable" else
                 "adapter_dependency_unavailable")
        return HTTPException(status_code=503, detail={
            "code": upstream, "state": state, "dependency": "mt5_adapter",
            "backend_default": "paper", "dispatched": False,
        })
    return HTTPException(status_code=response.status_code, detail=body)


def _adapter_get(path: str, **params):
    try:
        with _adapter() as client:
            response = client.get(path, params=params)
    except httpx.HTTPError as exc:
        raise _adapter_failure(error=exc) from exc
    if response.status_code >= 400:
        raise _adapter_failure(response=response)
    return response.json()


def _adapter_post(path: str, payload: dict):
    try:
        with _adapter() as client:
            response = client.post(path, json=payload)
    except httpx.HTTPError as exc:
        raise _adapter_failure(error=exc) from exc
    if response.status_code >= 400:
        raise _adapter_failure(response=response)
    return response.json()


def _freqtrade_credential() -> tuple[str, str] | None:
    """Resolve Freqtrade API credentials without ever exposing them.

    Only the *presence* of credentials is observable. The values live in the
    environment or in Freqtrade's own config file and are handed straight to
    the HTTP basic-auth header; they never enter a response body or a log line.
    """
    user = os.getenv("NIBLIT_FREQTRADE_USERNAME", "")
    password = os.getenv("NIBLIT_FREQTRADE_PASSWORD", "")
    if user and password:
        return user, password
    if FREQTRADE_CONFIG:
        try:
            block = json.loads(Path(FREQTRADE_CONFIG).read_text(encoding="utf-8"))
            api = block.get("api_server") or {}
            if api.get("username") and api.get("password"):
                return str(api["username"]), str(api["password"])
        except (OSError, ValueError):
            return None
    return None


def _freqtrade_public() -> dict:
    """Read-only Freqtrade health. Credentials are never returned or logged."""
    try:
        with httpx.Client(base_url=FREQTRADE_API_URL, timeout=8, trust_env=False) as client:
            ping = client.get("/api/v1/ping")
        return {"reachable": ping.status_code == 200, "http_status": ping.status_code}
    except httpx.HTTPError as exc:
        return {"reachable": False, "error": type(exc).__name__}


def _freqtrade_get(path: str) -> dict:
    """Authenticated read-only GET against the documented Freqtrade REST API."""
    credentials = _freqtrade_credential()
    if credentials is None:
        return {"error": "credentials_unavailable"}
    try:
        with httpx.Client(base_url=FREQTRADE_API_URL, timeout=10, trust_env=False,
                          auth=httpx.BasicAuth(*credentials)) as client:
            response = client.get(path)
    except httpx.HTTPError as exc:
        return {"error": f"transport:{type(exc).__name__}"}
    if response.status_code == 401:
        return {"error": "unauthorized"}
    if response.status_code >= 400:
        return {"error": f"http_{response.status_code}"}
    try:
        return {"body": response.json()}
    except ValueError:
        return {"error": "non_json_response"}


def _binance_snapshot(symbol: str, product: str) -> dict:
    """Keyless public Testnet market data. Never fabricates a price.

    Spot, USD-M and COIN-M are distinct products with distinct contracts and
    distinct symbol grammars; they are never normalised into one another.
    COIN-M quotes inverse contracts on ``/dapi`` and its native symbol form is
    ``BTC/USD:BTC`` (base/settle), so a caller asking for ``BTC/USDT`` is told
    what actually happened rather than silently receiving a converted price.
    """
    import ccxt

    native_symbol = symbol
    if product == "spot":
        exchange = ccxt.binance({"defaultType": "spot", "enableRateLimit": True, "timeout": 15000})
        exchange.set_sandbox_mode(True)
        env_label = "TESTNET"
        contract = {"type": "spot", "settlement": "quote", "inverse": False}
    elif product == "usdm":
        exchange = ccxt.binance({"defaultType": "future", "enableRateLimit": True, "timeout": 15000,
                                 "hostname": "testnet.binancefuture.com"})
        env_label = "TESTNET"
        contract = {"type": "perpetual", "settlement": "quote", "inverse": False}
    elif product == "coinm":
        exchange = ccxt.binancecoinm({"defaultType": "future", "enableRateLimit": True,
                                      "timeout": 15000})
        exchange.set_sandbox_mode(True)
        env_label = "TESTNET"
        contract = {"type": "inverse_perpetual", "settlement": "base", "inverse": True}
        # USD-M style ``BTC/USDT`` is not a COIN-M market. Translate the
        # request explicitly and report that the native market was used.
        base = symbol.split("/")[0]
        native_symbol = f"{base}/USD:{base}"
    else:
        raise HTTPException(status_code=400, detail="product must be spot, usdm or coinm")
    try:
        ticker = exchange.fetch_ticker(native_symbol)
        return {"venue": "binance", "product": product, "environment": env_label,
                "symbol": native_symbol, "requested_symbol": symbol,
                "contract": contract,
                "last": ticker.get("last"), "bid": ticker.get("bid"),
                "ask": ticker.get("ask"), "timestamp": ticker.get("timestamp"),
                "retrieved_at": time.time(), "source": "ccxt_public_rest",
                "credentials_present": False,
                "execution": "NOT_CONFIGURED",
                "note": "Public Testnet market data only; not exchange execution."}
    except Exception as exc:  # noqa: BLE001 - transport variance is data, not a crash
        raise HTTPException(status_code=502, detail=f"Binance {product} market read failed: "
                                                   f"{type(exc).__name__}: {str(exc)[:200]}") from exc


# ----------------------------------------------------------------------- models

class IntentRequest(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    side: Literal["buy", "sell"]
    volume: float = Field(gt=0)
    stop_distance: float = Field(gt=0, description="Absolute price distance for the stop loss")
    take_profit_distance: float | None = Field(default=None, gt=0)
    max_spread_points: float = Field(default=2000, gt=0)
    requested_by: str = Field(min_length=1, max_length=120)
    note: str = Field(default="", max_length=400)


class ApprovalRequest(BaseModel):
    operator: str = Field(min_length=1, max_length=120)
    plan_hash: str = Field(min_length=64, max_length=64)


class ExecuteRequest(BaseModel):
    operator: str = Field(min_length=1, max_length=120)
    plan_hash: str = Field(min_length=64, max_length=64)


class ControlRequest(BaseModel):
    operator: str = Field(min_length=1, max_length=120)
    reason: str = Field(default="", max_length=300)


# --------------------------------------------------------------------- overview

@router.get("/overview")
def overview():
    """One governed view of every integrated venue. Distinguishes real state per environment."""
    result: dict[str, Any] = {"checked_at": time.time(), "venues": {}}

    try:
        health = _adapter_get("/health")
        account = _adapter_get("/v1/account")
        terminal = _adapter_get("/v1/terminal")
        positions = _adapter_get("/v1/positions")
        result["venues"]["mt5"] = {
            "status": "healthy", "adapter_url": MT5_ADAPTER_URL,
            "account_classification": account["classification"],
            "trade_mode": account.get("trade_mode"), "currency": account["currency"],
            "balance": account["balance"], "equity": account["equity"],
            "margin_free": account["margin_free"], "leverage": account["leverage"],
            "terminal_trade_allowed": terminal["trade_allowed"],
            "terminal_tradeapi_disabled": terminal["tradeapi_disabled"],
            "open_positions": positions["count"],
            "environment": "DEMO" if account["classification"] == "DEMO" else "BLOCKED",
            "backend_default": "paper", "dispatched": False,
            "live_execution": "DISABLED",
        }
    except HTTPException as exc:
        result["venues"]["mt5"] = {"status": "unavailable", "detail": exc.detail,
                                   "environment": "UNKNOWN", "live_execution": "DISABLED"}

    with _db() as conn:
        result["emergency_stop"] = "active" if _emergency_active(conn) else "inactive"
        counts = conn.execute("SELECT state, COUNT(*) n FROM intents GROUP BY state").fetchall()
        result["intents"] = {row["state"]: row["n"] for row in counts}

    result["venues"]["freqtrade"] = {
        **_freqtrade_public(), "environment": "DRY_RUN",
        "mode": "dry_run", "live_execution": "DISABLED",
        "note": "Freqtrade dry-run simulates fills; it is not exchange Testnet execution.",
    }

    result["venues"]["binance"] = {
        "spot": {"environment": "TESTNET", "execution": "NOT_CONFIGURED",
                 "credentials_present": False, "market_data": "available"},
        "usdm": {"environment": "TESTNET", "execution": "NOT_CONFIGURED",
                 "credentials_present": False, "market_data": "available"},
        "coinm": {"environment": "TESTNET", "execution": "NOT_CONFIGURED",
                  "credentials_present": False, "market_data": "unverified"},
        "live_execution": "DISABLED",
    }
    return result


# -------------------------------------------------------------------- MT5 reads

@router.get("/mt5/account")
def mt5_account():
    return _adapter_get("/v1/account")


@router.get("/mt5/terminal")
def mt5_terminal():
    return _adapter_get("/v1/terminal")


@router.get("/mt5/symbols")
def mt5_symbols():
    return _adapter_get("/v1/symbols")


_TIMEFRAMES = {"M1", "M5", "M15", "M30", "H1", "H4", "D1"}


def _normalize_timeframe(value: str) -> str:
    """Accept the usual spellings of an MT5 timeframe, reject anything else.

    A model asked for candles commonly emits ``5m``/``1h``; the adapter expects
    the canonical ``M5``/``H1``. Normalising here keeps one canonical value at
    the service boundary instead of teaching every caller the adapter's
    spelling, and still refuses a timeframe the adapter cannot serve.
    """
    raw = str(value or "M15").strip().upper().replace(" ", "").replace("_", "")
    if raw in _TIMEFRAMES:
        return raw
    match = re.fullmatch(r"(\d+)\s*([MHD])", raw)
    if match:
        candidate = f"{match.group(2)}{match.group(1)}"
        if candidate in _TIMEFRAMES:
            return candidate
    raise HTTPException(
        status_code=400,
        detail=f"unsupported timeframe {value!r}; valid: M1, M5, M15, M30, H1, H4, D1",
    )


@router.get("/mt5/market")
def mt5_market(symbol: str = Query(min_length=1), timeframe: str = "M15", count: int = 120):
    timeframe = _normalize_timeframe(timeframe)
    symbol_record = _adapter_get(f"/v1/symbol/{symbol}")
    tick = _adapter_get(f"/v1/tick/{symbol}")
    rates = _adapter_get(f"/v1/rates/{symbol}", timeframe=timeframe, count=min(count, 500))
    return {"symbol": symbol_record, "tick": tick, "candles": rates["candles"],
            "timeframe": timeframe, "retrieved_at": time.time()}


@router.get("/mt5/positions")
def mt5_positions():
    return _adapter_get("/v1/positions")


@router.get("/mt5/history")
def mt5_history(days: int = Query(default=7, ge=1, le=90)):
    return {"orders": _adapter_get("/v1/history/orders", days=days),
            "deals": _adapter_get("/v1/history/deals", days=days)}


# ------------------------------------------------------------ intent lifecycle

def _compute_plan(symbol: str, side: str, volume: float, stop_distance: float,
                  take_profit_distance: float | None, max_spread_points: float) -> dict:
    account = _adapter_get("/v1/account")
    if account.get("classification") != "DEMO":
        raise HTTPException(status_code=403,
                            detail=f"Execution is restricted to a verified DEMO account "
                                   f"(got {account.get('classification')})")
    spec = _adapter_get(f"/v1/symbol/{symbol}")
    if not spec.get("tradable"):
        raise HTTPException(status_code=400, detail=f"{symbol} is not fully tradable")
    tick = _adapter_get(f"/v1/tick/{symbol}")
    if not tick.get("fresh"):
        raise HTTPException(status_code=409,
                            detail=f"{symbol} quote is stale ({tick.get('age_seconds')}s); execution blocked")
    if tick.get("spread_points") is not None and tick["spread_points"] > max_spread_points:
        raise HTTPException(status_code=409,
                            detail=f"Spread {tick['spread_points']} points exceeds limit {max_spread_points}")

    step = spec["volume_step"] or 0.01
    vmin = spec["volume_min"] or 0.01
    if volume < vmin or (round((volume - vmin) / step) * step + vmin - volume) > 1e-9:
        raise HTTPException(status_code=400, detail=f"Volume {volume} violates broker minimum/step")

    entry = tick["ask"] if side == "buy" else tick["bid"]
    sl = round(entry - stop_distance if side == "buy" else entry + stop_distance, spec["digits"])
    tp_distance = take_profit_distance if take_profit_distance else stop_distance * 2
    tp = round(entry + tp_distance if side == "buy" else entry - tp_distance, spec["digits"])
    ticks = stop_distance / spec["trade_tick_size"] if spec["trade_tick_size"] else 0
    risk_usd = ticks * spec["trade_tick_value"] * volume
    notional = entry * spec["trade_contract_size"] * volume if spec.get("trade_contract_size") else entry * volume

    plan = {
        "symbol": symbol, "side": side, "volume": volume,
        "entry_reference": entry, "sl": sl, "tp": tp,
        "stop_distance": stop_distance, "take_profit_distance": tp_distance,
        "risk_usd": round(risk_usd, 4),
        "risk_pct_equity": round(risk_usd / account["equity"] * 100, 4) if account["equity"] else None,
        "notional_usd": round(notional, 2),
        "reward_risk": round(tp_distance / stop_distance, 3),
        "spread_points": tick["spread_points"], "quote_age_seconds": tick["age_seconds"],
        "spec": {k: spec[k] for k in ("digits", "point", "volume_min", "volume_max", "volume_step",
                                      "trade_contract_size", "trade_tick_value", "trade_tick_size",
                                      "trade_stops_level", "filling_mode", "trade_exemode")},
        "account": {"account": account["account"], "classification": account["classification"],
                    "server": account["server"], "equity": account["equity"],
                    "balance": account["balance"], "currency": account["currency"],
                    "leverage": account["leverage"]},
        "market": {"bid": tick["bid"], "ask": tick["ask"], "time": tick["time"],
                   "source": tick["source"]},
    }
    # The approval binds the immutable trade terms, not a transient quote. Entry
    # price is validated separately as bounded slippage at execution time.
    canonical = json.dumps({k: plan[k] for k in ("symbol", "side", "volume", "sl", "tp", "risk_usd")},
                           sort_keys=True, separators=(",", ":"))
    plan["plan_hash"] = hashlib.sha256(canonical.encode()).hexdigest()
    return plan


@router.post("/mt5/intents")
def create_intent(body: IntentRequest):
    with _db() as conn:
        if _emergency_active(conn):
            raise HTTPException(status_code=423, detail="Emergency stop is active; new intents are blocked")
    plan = _compute_plan(body.symbol, body.side, body.volume, body.stop_distance,
                         body.take_profit_distance, body.max_spread_points)
    intent_id = f"ti_{uuid.uuid4().hex[:16]}"
    idem = f"niblit-{intent_id}"
    now = time.time()
    with _db() as conn:
        conn.execute(
            """INSERT INTO intents(intent_id,venue,account,environment,symbol,side,volume,sl,tp,
               entry_reference,risk_usd,state,payload,plan_hash,idempotency_key,created_at,updated_at,expires_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (intent_id, "mt5", plan["account"]["account"], plan["account"]["classification"],
             body.symbol, body.side, body.volume, plan["sl"], plan["tp"], plan["entry_reference"],
             plan["risk_usd"], "AWAITING_APPROVAL", json.dumps(plan, default=str), plan["plan_hash"],
             idem, now, now, now + 900))
        _audit(conn, "intent.created", actor=body.requested_by, intent_id=intent_id,
               detail={"symbol": body.symbol, "side": body.side, "volume": body.volume,
                       "plan_hash": plan["plan_hash"], "note": body.note})
    return {"intent_id": intent_id, "state": "AWAITING_APPROVAL", "plan": plan,
            "expires_at": now + 900, "order_submitted": False,
            "approval_required": True}


@router.get("/mt5/intents")
def list_intents(state: str | None = None, limit: int = Query(default=50, le=200)):
    with _db() as conn:
        if state:
            rows = conn.execute("SELECT * FROM intents WHERE state=? ORDER BY created_at DESC LIMIT ?",
                                (state, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM intents ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for row in rows:
        item = dict(row)
        item["plan"] = json.loads(item.pop("payload"))
        item["approval"] = json.loads(item["approval"]) if item["approval"] else None
        item["execution"] = json.loads(item["execution"]) if item["execution"] else None
        out.append(item)
    return {"intents": out, "count": len(out)}


@router.get("/mt5/intents/{intent_id}")
def get_intent(intent_id: str):
    with _db() as conn:
        row = conn.execute("SELECT * FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Unknown intent")
    item = dict(row)
    item["plan"] = json.loads(item.pop("payload"))
    item["approval"] = json.loads(item["approval"]) if item["approval"] else None
    item["execution"] = json.loads(item["execution"]) if item["execution"] else None
    return item


@router.post("/mt5/intents/{intent_id}/approve")
def approve_intent(intent_id: str, body: ApprovalRequest):
    with _db() as conn:
        row = conn.execute("SELECT * FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Unknown intent")
        if row["state"] != "AWAITING_APPROVAL":
            raise HTTPException(status_code=409, detail=f"Intent is {row['state']}, not awaiting approval")
        if time.time() > row["expires_at"]:
            conn.execute("UPDATE intents SET state='EXPIRED',updated_at=? WHERE intent_id=?",
                         (time.time(), intent_id))
            conn.commit()
            raise HTTPException(status_code=409, detail="Intent expired; create a new proposal")
        if body.plan_hash != row["plan_hash"]:
            raise HTTPException(status_code=409,
                                detail="Approval does not match the current plan; the intent changed")
        approval = {"operator": body.operator, "plan_hash": body.plan_hash, "approved_at": time.time()}
        conn.execute("UPDATE intents SET state='APPROVED',approval=?,updated_at=? WHERE intent_id=?",
                     (json.dumps(approval), time.time(), intent_id))
        _audit(conn, "intent.approved", actor=body.operator, intent_id=intent_id, detail=approval)
    return {"intent_id": intent_id, "state": "APPROVED", "approval": approval, "order_submitted": False}


@router.post("/mt5/intents/{intent_id}/execute")
def execute_intent(intent_id: str, body: ExecuteRequest):
    """Revalidate every precondition, then submit exactly once through the adapter."""
    with _db() as conn:
        row = conn.execute("SELECT * FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Unknown intent")
        if _emergency_active(conn):
            raise HTTPException(status_code=423, detail="Emergency stop is active")
        if row["state"] != "APPROVED":
            raise HTTPException(status_code=409,
                                detail=f"Intent is {row['state']}; only APPROVED intents can execute")
        approval = json.loads(row["approval"] or "{}")
        if approval.get("plan_hash") != row["plan_hash"]:
            raise HTTPException(status_code=409, detail="Stored approval is not bound to this plan")
        if time.time() > row["expires_at"]:
            conn.execute("UPDATE intents SET state='EXPIRED',updated_at=? WHERE intent_id=?",
                         (time.time(), intent_id))
            conn.commit()
            raise HTTPException(status_code=409, detail="Intent expired before execution")
        # Capture execution ownership before any broker call (single writer).
        conn.execute("UPDATE intents SET state='SUBMITTING',updated_at=? WHERE intent_id=?",
                     (time.time(), intent_id))
        conn.commit()
        intent = dict(row)

    plan = json.loads(intent["payload"])
    try:
        account = _adapter_get("/v1/account")
        if account.get("classification") != "DEMO":
            raise HTTPException(status_code=403, detail="Account is no longer a verified DEMO account")
        if account.get("account") != plan["account"]["account"]:
            raise HTTPException(status_code=409, detail="Broker account changed since approval")
        tick = _adapter_get(f"/v1/tick/{intent['symbol']}")
        if not tick.get("fresh"):
            raise HTTPException(status_code=409, detail="Market data went stale; execution blocked")
        spec = _adapter_get(f"/v1/symbol/{intent['symbol']}")
        if not spec.get("tradable"):
            raise HTTPException(status_code=409, detail="Symbol is no longer tradable")
        # Re-derive the plan from live state; immutable terms must be unchanged.
        live = _compute_plan(intent["symbol"], intent["side"], intent["volume"],
                             plan["stop_distance"], plan["take_profit_distance"],
                             max(plan["spread_points"] or 0, 1) * 4)
        if live["plan_hash"] != intent["plan_hash"]:
            # Structure changed (stops/size/risk): the immutable plan must be re-approved.
            with _db() as conn:
                conn.execute("UPDATE intents SET state='AWAITING_APPROVAL',approval=NULL,updated_at=? "
                             "WHERE intent_id=?", (time.time(), intent_id))
                _audit(conn, "intent.invalidated_by_drift", actor=body.operator, intent_id=intent_id,
                       detail={"approved_hash": intent["plan_hash"], "live_hash": live["plan_hash"]})
            raise HTTPException(status_code=409,
                                detail="Plan terms changed since approval; re-approve the new plan")
        # Entry-price drift is permitted only inside a bounded slippage band.
        drift = abs(live["entry_reference"] - plan["entry_reference"])
        allowed = max(plan["stop_distance"] * 0.25, tick["spread"] * 4)
        if drift > allowed:
            with _db() as conn:
                conn.execute("UPDATE intents SET state='AWAITING_APPROVAL',approval=NULL,updated_at=? "
                             "WHERE intent_id=?", (time.time(), intent_id))
                _audit(conn, "intent.invalidated_by_price_drift", actor=body.operator,
                       intent_id=intent_id, detail={"drift": drift, "allowed": allowed})
            raise HTTPException(status_code=409,
                                detail=f"Price moved {round(drift, 4)} beyond the approved band "
                                       f"({round(allowed, 4)}); approval invalidated")

        result = _adapter_post("/v1/order/send", {
            "symbol": intent["symbol"], "side": intent["side"], "volume": intent["volume"],
            "sl": intent["sl"], "tp": intent["tp"],
            "idempotency_key": intent["idempotency_key"], "comment": "niblit core"})

        positions = _adapter_get("/v1/positions")["positions"]
        matched = [p for p in positions if p["ticket"] == result.get("order")]
        state = "BROKER_ACCEPTED" if result.get("accepted") else "REJECTED"
        execution = {"retcode": result["retcode"], "comment": result["comment"],
                     "order_ticket": result["order"], "deal_ticket": result["deal"],
                     "fill_price": result["price"], "filled_volume": result["volume"],
                     "margin": result["margin"], "request_id": result.get("request_id"),
                     "position_verified": bool(matched),
                     "position_ticket": result["order"] if matched else None,
                     "executed_at": time.time(), "operator": body.operator}
        with _db() as conn:
            conn.execute("UPDATE intents SET state=?,execution=?,updated_at=? WHERE intent_id=?",
                         (state, json.dumps(execution), time.time(), intent_id))
            _audit(conn, "intent.executed", actor=body.operator, intent_id=intent_id, detail=execution)
        return {"intent_id": intent_id, "state": state, "execution": execution,
                "broker_result": result}
    except HTTPException:
        with _db() as conn:
            conn.execute("UPDATE intents SET state='FAILED',updated_at=? WHERE intent_id=?",
                         (time.time(), intent_id))
            _audit(conn, "intent.failed", actor=body.operator, intent_id=intent_id)
        raise


@router.post("/mt5/intents/{intent_id}/cancel")
def cancel_intent(intent_id: str, body: ControlRequest):
    with _db() as conn:
        row = conn.execute("SELECT state FROM intents WHERE intent_id=?", (intent_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Unknown intent")
        if row["state"] in ("SUBMITTING", "BROKER_ACCEPTED", "OPEN"):
            raise HTTPException(status_code=409, detail="Intent already reached the broker")
        conn.execute("UPDATE intents SET state='CANCELLED',updated_at=? WHERE intent_id=?",
                     (time.time(), intent_id))
        _audit(conn, "intent.cancelled", actor=body.operator, intent_id=intent_id,
               detail={"reason": body.reason})
    return {"intent_id": intent_id, "state": "CANCELLED"}


@router.post("/mt5/positions/{ticket}/close")
def close_position(ticket: int, body: ControlRequest):
    with _db() as conn:
        if _emergency_active(conn):
            raise HTTPException(status_code=423, detail="Emergency stop blocks new broker actions")
    result = _adapter_post("/v1/position/close", {"ticket": ticket})
    with _db() as conn:
        _audit(conn, "position.close", actor=body.operator, detail=result)
    return result


@router.post("/mt5/positions/{ticket}/modify")
def modify_position(ticket: int, body: dict):
    result = _adapter_post("/v1/position/modify", {"ticket": ticket, **body})
    return result


# ---------------------------------------------------------- emergency controls

@router.post("/emergency-stop")
def emergency_stop(body: ControlRequest):
    with _db() as conn:
        conn.execute("INSERT INTO control(key,value,updated_at) VALUES('emergency_stop','active',?) "
                     "ON CONFLICT(key) DO UPDATE SET value='active',updated_at=excluded.updated_at",
                     (time.time(),))
        _audit(conn, "control.emergency_stop", actor=body.operator, detail={"reason": body.reason})
    return {"emergency_stop": "active", "blocks": ["new_intents", "execution", "broker_actions"],
            "does_not_close_positions": True, "operator": body.operator}


@router.post("/emergency-stop/clear")
def emergency_clear(body: ControlRequest):
    with _db() as conn:
        conn.execute("INSERT INTO control(key,value,updated_at) VALUES('emergency_stop','inactive',?) "
                     "ON CONFLICT(key) DO UPDATE SET value='inactive',updated_at=excluded.updated_at",
                     (time.time(),))
        _audit(conn, "control.emergency_cleared", actor=body.operator, detail={"reason": body.reason})
    return {"emergency_stop": "inactive", "operator": body.operator}


@router.get("/audit")
def audit_log(limit: int = Query(default=100, le=500)):
    with _db() as conn:
        rows = conn.execute("SELECT * FROM audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"audit": [dict(r) for r in rows], "count": len(rows)}


# ---------------------------------------------------------------- other venues

@router.get("/binance/market")
def binance_market(symbol: str = "BTC/USDT", product: str = "spot"):
    return _binance_snapshot(symbol, product)


@router.get("/freqtrade/status")
def freqtrade_status():
    """Freqtrade runtime status. Dry-run is explicitly not exchange execution.

    Unauthenticated reachability is always reported. When Core holds the API
    credential, the documented read endpoints enrich it: version, config
    (whitelisted fields only), open dry-run trades, trade count and profit.
    """
    result: dict[str, Any] = {
        **_freqtrade_public(),
        "environment": "DRY_RUN",
        "mode": "dry_run",
        "execution": "SIMULATED",
        "live_execution": "DISABLED",
        "credentials_present": _freqtrade_credential() is not None,
        "note": "Freqtrade dry-run simulates fills; it is not exchange Testnet execution.",
    }
    if not result.get("reachable"):
        return result

    version = _freqtrade_get("/api/v1/version")
    if "body" in version:
        result["version"] = (version["body"] or {}).get("version")

    config = _freqtrade_get("/api/v1/show_config")
    if "body" in config:
        body = config["body"] or {}
        # Whitelist: never echo the whole config, which can carry exchange keys.
        result["config"] = {
            "dry_run": body.get("dry_run"),
            "trading_mode": body.get("trading_mode"),
            "margin_mode": body.get("margin_mode"),
            "exchange": body.get("exchange"),
            "stake_currency": body.get("stake_currency"),
            "max_open_trades": body.get("max_open_trades"),
            "strategy": body.get("strategy"),
            "state": body.get("state"),
            "force_entry_enable": body.get("force_entry_enable"),
        }
        if body.get("dry_run") is False:
            result["environment"] = "EXCHANGE"
            result["live_execution"] = "BLOCKED_BY_NIBLIT_POLICY"
            result["warning"] = ("Freqtrade is NOT in dry-run. Core will not treat "
                                 "this instance as authorized execution.")
    elif config.get("error"):
        result["config_error"] = config["error"]

    status = _freqtrade_get("/api/v1/status")
    if "body" in status:
        trades = status["body"] or []
        result["open_trades"] = [
            {"trade_id": t.get("trade_id"), "pair": t.get("pair"),
             "is_open": t.get("is_open"), "open_date": t.get("open_date"),
             "amount": t.get("amount"), "open_rate": t.get("open_rate"),
             "current_rate": t.get("current_rate"),
             "profit_abs": t.get("profit_abs"), "profit_pct": t.get("profit_pct")}
            for t in trades if isinstance(t, dict)
        ]
        result["open_trade_count"] = len(result["open_trades"])
    elif status.get("error"):
        result["trades_error"] = status["error"]

    count = _freqtrade_get("/api/v1/count")
    if "body" in count:
        result["trade_count"] = count["body"]

    profit = _freqtrade_get("/api/v1/profit")
    if "body" in profit:
        result["profit"] = profit["body"]

    return result
