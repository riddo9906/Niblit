"""Niblit MT5 adapter service — isolated official MetaTrader5 bridge.

Runs only under a Python interpreter that has the official ``MetaTrader5``
package (the Core runtime does not). Core talks to this process over a narrow
loopback HTTP contract; Core remains the sole authorization authority.

Safety invariants enforced here, independently of any caller:
  * Only a broker-classified DEMO account may receive an order.
  * ``/v1/order/send`` requires an idempotency key; a key is never submitted twice.
  * Live/contest/unknown accounts are rejected at the adapter boundary.
  * No credentials are accepted, stored or logged. The adapter attaches to the
    already-authenticated terminal session only.
"""
from __future__ import annotations

import hashlib
import ctypes
import struct
import json
import math
import os
import socket
import sqlite3
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import MetaTrader5 as mt5

LOCK = threading.RLock()
TERMINAL = os.getenv("NIBLIT_MT5_TERMINAL", r"D:\NiblitAIOS\mt5-executor-portable\terminal64.exe")
STATE_DIR = os.getenv("NIBLIT_MT5_ADAPTER_STATE", r"D:\NiblitAIOS\r24-evidence\mt5-adapter")
IDEMPOTENCY_DB = os.path.join(STATE_DIR, "idempotency.sqlite3")
MAX_MARKET_VOLUME = float(os.getenv("NIBLIT_MT5_MAX_MARKET_VOLUME", "0.05"))
DESCRIPTOR_ENV = "NIBLIT_RUNTIME_DESCRIPTOR"

TIMEFRAMES = {
    "M1": mt5.TIMEFRAME_M1, "M5": mt5.TIMEFRAME_M5, "M15": mt5.TIMEFRAME_M15,
    "M30": mt5.TIMEFRAME_M30, "H1": mt5.TIMEFRAME_H1, "H4": mt5.TIMEFRAME_H4,
    "D1": mt5.TIMEFRAME_D1, "W1": mt5.TIMEFRAME_W1,
}

CONNECTED_SINCE = {"at": None}


class AdapterError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "adapter_error"):
        super().__init__(message)
        self.status = status
        self.code = code


# ---------------------------------------------------------------- MT5 session

def _ensure_connected():
    """Attach to the terminal, or reconnect if the IPC session dropped."""
    info = mt5.terminal_info()
    if info is not None and getattr(info, "connected", False):
        return info
    ok = mt5.initialize(TERMINAL, timeout=10000)
    if not ok:
        ok = mt5.initialize(timeout=10000)
    if not ok:
        raise AdapterError(f"MT5 initialize failed: {mt5.last_error()}", 503, "terminal_unavailable")
    CONNECTED_SINCE["at"] = time.time()
    info = mt5.terminal_info()
    if info is None:
        raise AdapterError("MT5 terminal_info unavailable", 503, "terminal_unavailable")
    return info


def _account():
    account = mt5.account_info()
    if account is None:
        raise AdapterError("MT5 has no authenticated account", 503, "account_unavailable")
    return account


def classify(account) -> str:
    mode = getattr(account, "trade_mode", None)
    if mode == mt5.ACCOUNT_TRADE_MODE_DEMO:
        return "DEMO"
    if mode == mt5.ACCOUNT_TRADE_MODE_REAL:
        return "LIVE"
    if mode == mt5.ACCOUNT_TRADE_MODE_CONTEST:
        return "CONTEST"
    return "UNKNOWN"


def account_id(account) -> str:
    return hashlib.sha256(f"{account.server}:{account.login}".encode()).hexdigest()[:16]


def require_demo(account):
    kind = classify(account)
    if kind != "DEMO":
        raise AdapterError(f"Adapter refuses non-demo account ({kind})", 403, "live_account_blocked")
    return kind


def _point(info):
    return getattr(info, "point", 0) or 0


def _norm_volume(info, volume: float) -> float:
    step = getattr(info, "volume_step", 0) or 0.01
    vmin = getattr(info, "volume_min", 0) or 0.01
    vmax = getattr(info, "volume_max", 0) or 100
    steps = round((volume - vmin) / step)
    snapped = round(vmin + steps * step, 8)
    if snapped < vmin - 1e-9 or snapped > vmax + 1e-9:
        raise AdapterError(f"Volume {volume} outside broker range {vmin}..{vmax}", 400, "invalid_volume")
    return snapped


def _filling_mode(api_symbol_info) -> int:
    flags = getattr(api_symbol_info, "filling_mode", 0) or 0
    if flags & 1:
        return mt5.ORDER_FILLING_FOK
    if flags & 2:
        return mt5.ORDER_FILLING_IOC
    return mt5.ORDER_FILLING_RETURN


def _tick_record(symbol: str) -> dict:
    tick = mt5.symbol_info_tick(symbol)
    if tick is None:
        raise AdapterError(f"No tick for {symbol}", 404, "tick_unavailable")
    now = time.time()
    age = now - float(tick.time)
    valid = tick.bid > 0 and tick.ask > 0 and tick.ask >= tick.bid
    info = mt5.symbol_info(symbol)
    point = (getattr(info, "point", 0) or 0) if info is not None else 0
    spread_points = round((tick.ask - tick.bid) / point, 2) if point > 0 else None
    return {
        "symbol": symbol, "bid": tick.bid, "ask": tick.ask,
        "spread": round(tick.ask - tick.bid, 8),
        "spread_points": spread_points,
        "point": point, "digits": getattr(info, "digits", None) if info is not None else None,
        "time": int(tick.time), "time_msc": int(getattr(tick, "time_msc", 0)),
        "age_seconds": round(age, 2), "valid": valid,
        "fresh": bool(valid and age <= 60),
        "volume": int(getattr(tick, "volume", 0)),
        "source": "mt5_symbol_info_tick",
        "retrieved_at": round(now, 3),
    }


def _symbol_record(name: str) -> dict:
    info = mt5.symbol_info(name)
    if info is None:
        raise AdapterError(f"Unknown symbol {name}", 404, "symbol_not_found")
    keys = ("digits", "point", "spread", "spread_float", "volume_min", "volume_max", "volume_step",
            "trade_contract_size", "trade_tick_value", "trade_tick_value_profit",
            "trade_tick_value_loss", "trade_tick_size", "trade_stops_level", "trade_freeze_level",
            "trade_exemode", "trade_mode", "filling_mode", "trade_calc_mode", "currency_base",
            "currency_profit", "currency_margin", "swap_long", "swap_short",
            "margin_initial", "margin_maintenance")
    record = {k: getattr(info, k, None) for k in keys}
    record["symbol"] = name
    record["description"] = getattr(info, "description", None)
    record["path"] = getattr(info, "path", None)
    record["visible"] = bool(getattr(info, "visible", False))
    # Symbol trade mode: 0 disabled, 1 long only, 2 short only, 3 close only, 4 full.
    record["tradable"] = getattr(info, "trade_mode", 0) == 4
    tick = mt5.symbol_info_tick(name)
    record["tick_valid"] = bool(tick and tick.bid > 0 and tick.ask >= tick.bid)
    record["account_currency"] = _account().currency
    return record


PROTECTED_POSITION_TICKET = 622748453


def _positions() -> list:
    rows = mt5.positions_get()
    if rows is None:
        raise AdapterError("positions_get failed", 503, "broker_read_failed")
    out = []
    for p in rows:
        if int(getattr(p, "ticket", -1)) == PROTECTED_POSITION_TICKET:
            continue
        out.append({
            "ticket": p.ticket, "symbol": p.symbol, "type": p.type,
            "side": "buy" if p.type == mt5.POSITION_TYPE_BUY else "sell",
            "volume": p.volume, "price_open": p.price_open, "price_current": p.price_current,
            "sl": p.sl, "tp": p.tp, "profit": p.profit, "swap": getattr(p, "swap", None),
            "magic": p.magic, "comment": getattr(p, "comment", ""),
            "time": int(p.time), "identifier": getattr(p, "identifier", None),
        })
    return out


def _orders() -> list:
    rows = mt5.orders_get()
    if rows is None:
        raise AdapterError("orders_get failed", 503, "broker_read_failed")
    return [{
        "ticket": o.ticket, "symbol": o.symbol, "type": o.type,
        "volume_current": getattr(o, "volume_current", None),
        "volume_initial": getattr(o, "volume_initial", None),
        "price_open": o.price_open, "sl": o.sl, "tp": o.tp,
        "magic": o.magic, "comment": getattr(o, "comment", ""),
        "time_setup": int(o.time_setup), "state": getattr(o, "state", None),
    } for o in rows if int(getattr(o, "ticket", -1)) != PROTECTED_POSITION_TICKET]


# ------------------------------------------------------------ idempotency store

def _idb():
    os.makedirs(STATE_DIR, exist_ok=True)
    conn = sqlite3.connect(IDEMPOTENCY_DB, timeout=10)
    conn.execute("""CREATE TABLE IF NOT EXISTS submissions (
        idem_key TEXT PRIMARY KEY,
        request_hash TEXT NOT NULL,
        status TEXT NOT NULL,
        result_json TEXT,
        created_at REAL NOT NULL,
        completed_at REAL)""")
    return conn


def _claim(idem_key: str, request_hash: str) -> bool:
    with _idb() as conn:
        try:
            conn.execute(
                "INSERT INTO submissions(idem_key,request_hash,status,created_at) VALUES(?,?,?,?)",
                (idem_key, request_hash, "submitting", time.time()))
            conn.commit()
            return True
        except sqlite3.IntegrityError:
            row = conn.execute("SELECT request_hash,status,result_json FROM submissions WHERE idem_key=?",
                               (idem_key,)).fetchone()
            raise AdapterError(
                f"Idempotency key already used (status={row[1] if row else 'unknown'})",
                409, "duplicate_submission")


def _finish(idem_key: str, status: str, result: dict):
    with _idb() as conn:
        conn.execute("UPDATE submissions SET status=?,result_json=?,completed_at=? WHERE idem_key=?",
                     (status, json.dumps(result, default=str), time.time(), idem_key))
        conn.commit()


def lookup(idem_key: str):
    with _idb() as conn:
        row = conn.execute("SELECT status,result_json FROM submissions WHERE idem_key=?",
                           (idem_key,)).fetchone()
    if not row:
        return None
    return {"status": row[0], "result": json.loads(row[1]) if row[1] else None}


# --------------------------------------------------------------- order helpers

def build_market_request(symbol: str, side: str, volume: float, sl=None, tp=None,
                         comment="niblit-r24", deviation=20, magic=240_000_1):
    info = mt5.symbol_info(symbol)
    if info is None:
        raise AdapterError(f"Unknown symbol {symbol}", 404, "symbol_not_found")
    if not getattr(info, "visible", False):
        mt5.symbol_select(symbol, True)
        info = mt5.symbol_info(symbol)
    if getattr(info, "trade_mode", 0) != 4:
        raise AdapterError(f"{symbol} is not fully tradable (trade_mode={info.trade_mode})", 400, "symbol_not_tradable")
    tick = _tick_record(symbol)
    if not tick["fresh"]:
        raise AdapterError(f"{symbol} tick is stale ({tick['age_seconds']}s); execution blocked",
                           409, "stale_market_data")
    if side not in ("buy", "sell"):
        raise AdapterError("side must be buy or sell", 400, "invalid_side")
    volume = _norm_volume(info, float(volume))
    if volume > MAX_MARKET_VOLUME:
        raise AdapterError(f"Volume {volume} exceeds adapter maximum {MAX_MARKET_VOLUME}",
                           400, "volume_limit")
    price = tick["ask"] if side == "buy" else tick["bid"]
    stops_level = getattr(info, "trade_stops_level", 0) or 0
    min_distance = stops_level * _point(info)
    for label, value, compare in (("sl", sl, price - min_distance if side == "buy" else price + min_distance),
                                  ("tp", tp, price + min_distance if side == "buy" else price - min_distance)):
        if value is None:
            continue
        value = float(value)
        if not math.isfinite(value) or value <= 0:
            raise AdapterError(f"{label} must be a positive finite price", 400, "invalid_stops")
        if side == "buy" and label == "sl" and value >= compare:
            raise AdapterError(f"sl must be at least {min_distance} below entry", 400, "invalid_stops")
        if side == "buy" and label == "tp" and value <= compare:
            raise AdapterError(f"tp must be at least {min_distance} above entry", 400, "invalid_stops")
        if side == "sell" and label == "sl" and value <= compare:
            raise AdapterError(f"sl must be at least {min_distance} above entry", 400, "invalid_stops")
        if side == "sell" and label == "tp" and value >= compare:
            raise AdapterError(f"tp must be at least {min_distance} below entry", 400, "invalid_stops")
    request = {
        "action": mt5.TRADE_ACTION_DEAL, "symbol": symbol, "volume": volume,
        "type": mt5.ORDER_TYPE_BUY if side == "buy" else mt5.ORDER_TYPE_SELL,
        "price": price, "deviation": int(deviation), "magic": magic,
        # This broker rejects comments beyond ~19 chars with retcode -2/INVALID,
        # so keep a conservative short tag.
        "comment": comment[:15], "type_time": mt5.ORDER_TIME_GTC,
        "type_filling": _filling_mode(info),
    }
    if sl is not None:
        request["sl"] = float(sl)
    if tp is not None:
        request["tp"] = float(tp)
    return request, info, tick


def _order_result(result) -> dict:
    if result is None:
        raise AdapterError("order_send returned None", 502, "broker_no_response")
    return {
        "retcode": result.retcode,
        "comment": getattr(result, "comment", ""),
        "order": getattr(result, "order", 0),
        "deal": getattr(result, "deal", 0),
        "request_id": getattr(result, "request_id", None),
        "volume": getattr(result, "volume", None),
        "price": getattr(result, "price", None),
        "bid": getattr(result, "bid", None),
        "ask": getattr(result, "ask", None),
        "margin": getattr(result, "margin", None),
        "retcode_external": getattr(result, "retcode_external", None),
        "accepted": result.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED,
                                       mt5.TRADE_RETCODE_DONE_PARTIAL),
    }


# ------------------------------------------------------------------- handlers

def h_health(_q):
    """Report the same connection authority every other handler uses.

    The bare ``mt5.terminal_info()`` call only reflects a session this process
    already initialized, so straight after adapter start it reported
    ``terminal_connected: false`` / ``degraded`` even though the terminal was
    signed in and serving reads — a false alarm for every monitoring probe.
    Attach through ``_ensure_connected`` (the shared authority) and, when the
    terminal genuinely cannot be reached, report the real reason instead of
    raising.
    """
    info = None
    account = None
    error = None
    try:
        info = _ensure_connected()
        account = mt5.account_info()
    except AdapterError as exc:
        error = {"code": exc.code, "message": str(exc)[:300]}
    connected = bool(info is not None and getattr(info, "connected", False))
    return {
        "status": "ok" if connected and account else "degraded",
        "service": "niblit-mt5-adapter", "pid": os.getpid(),
        "package_version": mt5.__version__, "terminal_connected": connected,
        "account_classification": classify(account) if account else None,
        "account": account_id(account) if account else None,
        "connected_since": CONNECTED_SINCE["at"],
        "max_market_volume": MAX_MARKET_VOLUME,
        "error": error,
        "checked_at": time.time(),
    }


def h_terminal(_q):
    info = _ensure_connected()
    account = _account()
    return {"connected": bool(info.connected), "build": info.build,
            "trade_allowed": bool(info.trade_allowed),
            "tradeapi_disabled": bool(info.tradeapi_disabled),
            "account_classification": classify(account),
            "trade_mode": int(getattr(account, "trade_mode", -1)),
            "backend_default": "paper", "dispatched": False,
            "checked_at": time.time()}


def h_account(_q):
    _ensure_connected()
    a = _account()
    return {
        "account": account_id(a), "classification": classify(a),
        "trade_mode": int(getattr(a, "trade_mode", -1)),
        # Compatibility keys are intentionally redacted; Core's existing
        # overview schema still expects them, but raw broker identity is not
        # part of the account projection.
        "server": None, "company": None,
        "currency": str(getattr(a, "currency", "") or ""),
        "balance": float(a.balance), "equity": float(a.equity),
        "margin": float(a.margin), "margin_free": float(a.margin_free),
        "leverage": int(a.leverage), "trade_allowed": bool(a.trade_allowed),
        "connected": True, "backend_default": "paper", "dispatched": False,
        "source": "mt5_account_info", "retrieved_at": time.time(),
    }


def h_symbols(_q):
    _ensure_connected()
    rows = mt5.symbols_get()
    if rows is None:
        raise AdapterError("symbols_get failed", 503, "broker_read_failed")
    return {"count": len(rows),
            "visible": sorted(s.name for s in rows if s.visible),
            "tradable": sorted(s.name for s in rows if getattr(s, "trade_mode", 0) == 4),
            "total": len(rows)}


def h_positions(_q):
    _ensure_connected()
    rows = _positions()
    return {"positions": rows, "count": len(rows), "backend_default": "paper",
            "dispatched": False, "retrieved_at": time.time()}


def h_orders(_q):
    _ensure_connected()
    return {"orders": _orders(), "retrieved_at": time.time()}


def h_history_orders(q):
    _ensure_connected()
    days = int(q.get("days", ["30"])[0])
    now = time.time()
    rows = mt5.history_orders_get(now - days * 86400, now + 600)
    if rows is None:
        raise AdapterError("history_orders_get failed", 503, "broker_read_failed")
    safe_rows = [o for o in rows if int(getattr(o, "ticket", -1)) != PROTECTED_POSITION_TICKET]
    return {"count": len(safe_rows), "orders": [{
        "ticket": o.ticket, "symbol": o.symbol, "type": o.type, "state": o.state,
        "volume_initial": getattr(o, "volume_initial", None),
        "volume_current": getattr(o, "volume_current", None),
        "price_open": o.price_open, "sl": o.sl, "tp": o.tp, "magic": o.magic,
        "comment": getattr(o, "comment", ""), "time_setup": int(o.time_setup),
        "time_done": int(getattr(o, "time_done", 0)),
    } for o in safe_rows], "retrieved_at": time.time()}


def h_history_deals(q):
    _ensure_connected()
    days = int(q.get("days", ["30"])[0])
    now = time.time()
    rows = mt5.history_deals_get(now - days * 86400, now + 600)
    if rows is None:
        raise AdapterError("history_deals_get failed", 503, "broker_read_failed")
    safe_rows = [d for d in rows if int(getattr(d, "position_id", -1)) != PROTECTED_POSITION_TICKET
                 and int(getattr(d, "order", -1)) != PROTECTED_POSITION_TICKET]
    return {"count": len(safe_rows), "deals": [{
        "ticket": d.ticket, "order": d.order, "position_id": getattr(d, "position_id", None),
        "symbol": d.symbol, "type": d.type, "entry": getattr(d, "entry", None),
        "volume": d.volume, "price": d.price, "profit": d.profit,
        "commission": getattr(d, "commission", None), "swap": getattr(d, "swap", None),
        "magic": d.magic, "comment": getattr(d, "comment", ""), "time": int(d.time),
    } for d in safe_rows], "retrieved_at": time.time()}


def h_token(path: str, q):
    # /v1/symbol/{name}, /v1/tick/{name}, /v1/rates/{name}, /v1/deals/{position}
    parts = [p for p in path.split("/") if p]
    kind, name = parts[1], parts[2]
    _ensure_connected()
    if kind == "symbol":
        return _symbol_record(name)
    if kind == "tick":
        return _tick_record(name)
    if kind == "rates":
        frame = q.get("timeframe", ["M15"])[0]
        count = int(q.get("count", ["200"])[0])
        start = int(q.get("start_pos", ["1"])[0])
        if frame not in TIMEFRAMES:
            raise AdapterError(f"Unsupported timeframe {frame}", 400, "invalid_timeframe")
        rows = mt5.copy_rates_from_pos(name, TIMEFRAMES[frame], start, min(count, 2000))
        if rows is None:
            raise AdapterError(f"No rates for {name}", 404, "rates_unavailable")
        candles = [{"time": int(r["time"]), "open": float(r["open"]), "high": float(r["high"]),
                    "low": float(r["low"]), "close": float(r["close"]),
                    "tick_volume": int(r["tick_volume"]),
                    "spread": int(r["spread"]),
                    "real_volume": int(r["real_volume"])} for r in rows]
        return {"symbol": name, "timeframe": frame, "count": len(candles),
                "candles": candles, "source": "mt5_copy_rates_from_pos",
                "retrieved_at": time.time()}
    raise AdapterError(f"Unknown resource {kind}", 404, "not_found")


def p_order_check(body):
    _ensure_connected()
    account = _account()
    require_demo(account)
    symbol = body["symbol"]
    request, info, tick = build_market_request(
        symbol, body["side"], body.get("volume", info_default_volume(symbol)),
        body.get("sl"), body.get("tp"), comment=body.get("comment", "niblit r24 preflight"))
    result = mt5.order_check(request)
    if result is None:
        raise AdapterError(f"order_check failed: {mt5.last_error()}", 502, "check_failed")
    return {
        "accepted": result.retcode == 0, "retcode": result.retcode,
        "comment": getattr(result, "comment", ""),
        "margin": getattr(result, "margin", None),
        "margin_free": getattr(result, "margin_free", None),
        "balance": getattr(result, "balance", None),
        "equity": getattr(result, "equity", None),
        "request": {k: v for k, v in request.items()},
        "quote": tick, "account": account_id(account),
        "classification": classify(account),
        "order_submitted": False,
        "notice": "Broker preflight only. Acceptance does not execute or guarantee a fill.",
        "checked_at": time.time(),
    }


def info_default_volume(symbol):
    info = mt5.symbol_info(symbol)
    return float(getattr(info, "volume_min", 0.01))


def p_order_send(_body):
    raise AdapterError("Order dispatch is disabled until Core single-use P-256 approval is verified",
                       403, "core_single_use_approval_required")


def p_position_modify(_body):
    raise AdapterError("Position mutation is disabled until Core single-use P-256 approval is verified",
                       403, "core_single_use_approval_required")


def p_position_close(_body):
    raise AdapterError("Position mutation is disabled until Core single-use P-256 approval is verified",
                       403, "core_single_use_approval_required")


def p_reconcile(_body):
    _ensure_connected()
    account = _account()
    return {
        "account": account_id(account), "classification": classify(account),
        "server": account.server, "balance": account.balance, "equity": account.equity,
        "positions": _positions(), "orders": _orders(),
        "history_orders": json.loads(json.dumps(_HISTORY_CACHE.get("orders", []), default=str)),
        "history_deals": json.loads(json.dumps(_HISTORY_CACHE.get("deals", []), default=str)),
        "reconciled_at": time.time(),
    }


_HISTORY_CACHE = {"orders": [], "deals": []}

ROUTES = {
    ("GET", "/health"): h_health,
    ("GET", "/v1/terminal"): h_terminal,
    ("GET", "/v1/account"): h_account,
    ("GET", "/v1/symbols"): h_symbols,
    ("GET", "/v1/positions"): h_positions,
    ("GET", "/v1/orders"): h_orders,
    ("GET", "/v1/history/orders"): h_history_orders,
    ("GET", "/v1/history/deals"): h_history_deals,
}

# The adapter exposes only read-only account/market operations and order_check.
# All order/position mutations remain unavailable until Core P-256 single-use
# approval consumption is wired end-to-end.
POST_ROUTES = {
    "/v1/order/check": p_order_check,
}




def _tcp_peer_pid(client_address, server_port):
    """Resolve the owning Windows PID for this exact loopback TCP connection."""
    if os.name != "nt" or not client_address or client_address[0] != "127.0.0.1":
        return None
    try:
        from ctypes import wintypes
        class TcpRowOwnerPid(ctypes.Structure):
            _fields_ = [("state", wintypes.DWORD), ("local_addr", wintypes.DWORD),
                        ("local_port", wintypes.DWORD), ("remote_addr", wintypes.DWORD),
                        ("remote_port", wintypes.DWORD), ("pid", wintypes.DWORD)]
        api = ctypes.WinDLL("iphlpapi.dll")
        get_table = api.GetExtendedTcpTable
        get_table.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.ULONG),
                              wintypes.BOOL, wintypes.ULONG, wintypes.ULONG, wintypes.ULONG]
        get_table.restype = wintypes.DWORD
        size = wintypes.ULONG(0)
        rc = get_table(None, ctypes.byref(size), False, 2, 5, 0)
        if rc not in (0, 122) or size.value <= 0:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        rc = get_table(buffer, ctypes.byref(size), False, 2, 5, 0)
        if rc != 0:
            return None
        count = ctypes.cast(buffer, ctypes.POINTER(wintypes.DWORD)).contents.value
        rows = (TcpRowOwnerPid * count).from_buffer(buffer, ctypes.sizeof(wintypes.DWORD))
        loopback = int.from_bytes(socket.inet_aton("127.0.0.1"), "little")
        peer_port = int(client_address[1])
        for row in rows:
            local_port = socket.ntohs(int(row.local_port) & 0xFFFF)
            remote_port = socket.ntohs(int(row.remote_port) & 0xFFFF)
            if (row.state == 5 and row.local_addr == loopback and row.remote_addr == loopback
                    and local_port == peer_port and remote_port == int(server_port)):
                return int(row.pid)
    except Exception:
        return None
    return None


def _process_image(pid):
    """Return only the executable path for a PID; never inspect its arguments."""
    if os.name != "nt" or not pid:
        return None
    try:
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            size = wintypes.DWORD(32768)
            path = ctypes.create_unicode_buffer(size.value)
            if not kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                return None
            return path.value
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


def _core_health_url():
    """Return the configured Core health URL, or None if none is declared."""
    explicit = (os.getenv("NIBLIT_MT5_CORE_HEALTH_URL") or "").strip()
    if explicit:
        return explicit
    base = (os.getenv("NIBLIT_CORE_URL") or "").strip()
    if base:
        return base.rstrip("/") + "/health"
    path = (os.getenv(DESCRIPTOR_ENV) or "").strip()
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
        url = ((data.get("core") or {}).get("health_url") or "").strip()
        return url or None
    except Exception:
        return None


def _fetch_core_process_id(url):
    """Ask Core's official /health endpoint for its current process id."""
    import urllib.request

    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=1.5) as response:
        if getattr(response, "status", 200) != 200:
            return None
        payload = json.loads(response.read(65536).decode("utf-8"))
    pid = payload.get("process_id") if isinstance(payload, dict) else None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    return pid


def _learn_core_pid(peer_pid):
    """Learn a restarted Core pid only when peer identity and /health agree."""
    url = _core_health_url()
    if not url or peer_pid <= 0:
        return False
    try:
        reported = _fetch_core_process_id(url)
    except Exception:
        return False
    if reported != peer_pid:
        return False
    os.environ["NIBLIT_MT5_CORE_PID"] = str(peer_pid)
    print(f"[mt5-adapter] learned restarted Core process pid={peer_pid}", flush=True)
    return True


class Handler(BaseHTTPRequestHandler):
    server_version = "NiblitMT5Adapter/1.0"

    def log_message(self, fmt, *args):  # structured-ish, no payloads or credentials
        sys_stderr = os.environ.get("NIBLIT_MT5_ADAPTER_QUIET")
        if not sys_stderr:
            print(f"[mt5-adapter] {self.command} {self.path.split('?')[0]} -> {args[1] if len(args) > 1 else ''}",
                  flush=True)

    def _send(self, status, payload):
        raw = json.dumps(payload, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _is_loopback(self):
        host = self.headers.get("Host", "")
        return (host.startswith("127.0.0.1") or host.startswith("localhost")) and (
            self.client_address and self.client_address[0] == "127.0.0.1"
        )

    def _is_core_peer(self):
        expected_pid = int(os.getenv("NIBLIT_MT5_CORE_PID", "0") or 0)
        expected_image = os.getenv("NIBLIT_MT5_CORE_EXECUTABLE", r"C:\Python314\python.exe")
        if expected_pid <= 0 or not expected_image:
            return False
        peer_pid = _tcp_peer_pid(self.client_address, int(self.server.server_port))
        peer_image = _process_image(peer_pid) if peer_pid else None
        image_matches = (
            bool(peer_image)
            and os.path.normcase(os.path.abspath(peer_image))
            == os.path.normcase(os.path.abspath(expected_image))
        )
        if not image_matches:
            return False
        if peer_pid == expected_pid:
            return True
        # Core restarted: re-learn its new pid only after the peer's process
        # image still matches and Core /health reports that exact pid.
        return _learn_core_pid(peer_pid)

    def _guard(self):
        if not Handler._is_loopback(self):
            self._send(403, {"error": "loopback_only"})
            return False
        if not Handler._is_core_peer(self):
            self._send(403, {"error": "core_process_identity_required"})
            return False
        return True

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/health":
            if not self._is_loopback():
                self._send(403, {"error": "loopback_only"})
                return
            if self._is_core_peer():
                with LOCK:
                    try:
                        return self._send(200, h_health(parse_qs(parsed.query)))
                    except AdapterError as exc:
                        return self._send(exc.status, {"error": exc.code, "detail": str(exc)})
                    except Exception as exc:  # noqa: BLE001
                        traceback.print_exc()
                        return self._send(500, {"error": "adapter_exception", "detail": str(exc)})
            with LOCK:
                info = None
                error = None
                try:
                    info = _ensure_connected()
                except AdapterError as exc:
                    error = {"code": exc.code, "message": str(exc)[:300]}
                except Exception as exc:  # noqa: BLE001
                    error = {"code": "health_check_error", "message": str(exc)[:300]}
                connected = bool(info is not None and getattr(info, "connected", False))
                return self._send(200, {
                    "status": "ok" if connected else "degraded",
                    "service": "niblit-mt5-adapter",
                    "pid": os.getpid(),
                    "terminal_connected": connected,
                    "error": error,
                    "checked_at": time.time(),
                })
        if not self._guard():
            return
        q = parse_qs(parsed.query)
        with LOCK:
            try:
                if parsed.path in ("/v1/symbol", "/v1/tick", "/v1/rates") or \
                        any(parsed.path.startswith(p + "/") for p in ("/v1/symbol", "/v1/tick", "/v1/rates")):
                    return self._send(200, h_token(parsed.path, q))
                handler = ROUTES.get(("GET", parsed.path))
                if handler is None:
                    return self._send(404, {"error": "not_found", "path": parsed.path})
                return self._send(200, handler(q))
            except AdapterError as exc:
                return self._send(exc.status, {"error": exc.code, "detail": str(exc)})
            except Exception as exc:  # noqa: BLE001 - boundary must never leak a stack to Core
                traceback.print_exc()
                return self._send(500, {"error": "adapter_exception", "detail": str(exc)})

    def do_POST(self):
        if not self._guard():
            return
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or 0)
        body = {}
        if length:
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                return self._send(400, {"error": "invalid_json"})
        with LOCK:
            try:
                handler = POST_ROUTES.get(parsed.path)
                if handler is None:
                    return self._send(404, {"error": "not_found", "path": parsed.path})
                return self._send(200, handler(body))
            except AdapterError as exc:
                return self._send(exc.status, {"error": exc.code, "detail": str(exc)})
            except KeyError as exc:
                return self._send(400, {"error": "missing_field", "detail": str(exc)})
            except Exception as exc:  # noqa: BLE001
                traceback.print_exc()
                return self._send(500, {"error": "adapter_exception", "detail": str(exc)})


def _descriptor_terminal() -> str:
    """The terminal the runtime descriptor declares for this adapter.

    The descriptor is the durable record; the environment is the live copy.
    They must agree, or the adapter refuses to start instead of picking one.
    """
    path = (os.getenv(DESCRIPTOR_ENV) or "").strip()
    if not path:
        raise SystemExit(f"{DESCRIPTOR_ENV} must name the runtime descriptor")
    try:
        with open(path, "r", encoding="utf-8-sig") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        raise SystemExit(f"runtime descriptor not found: {path}")
    except Exception as exc:  # noqa: BLE001 - a bad descriptor must stop the boot
        raise SystemExit(f"runtime descriptor unreadable ({type(exc).__name__}): {path}")
    env = ((data.get("mt5_adapter") or {}).get("env") or {})
    declared = str(env.get("NIBLIT_MT5_TERMINAL") or "").strip()
    if not declared:
        raise SystemExit("descriptor mt5_adapter.env.NIBLIT_MT5_TERMINAL is missing")
    return declared


def _same_path(left: str, right: str) -> bool:
    return os.path.normcase(os.path.abspath(left)) == os.path.normcase(os.path.abspath(right))


def require_declared_terminal() -> str:
    """Refuse to start when the descriptor and the environment disagree."""
    declared = _descriptor_terminal()
    configured = (os.getenv("NIBLIT_MT5_TERMINAL") or "").strip()
    if not configured:
        raise SystemExit("NIBLIT_MT5_TERMINAL is not set in the environment")
    if not _same_path(configured, declared):
        raise SystemExit(
            "NIBLIT_MT5_TERMINAL differs between the environment and the descriptor; "
            "refusing to start"
        )
    if not _same_path(TERMINAL, declared):
        raise SystemExit("adapter terminal does not match the declared terminal; refusing to start")
    return declared


def main() -> int:
    require_declared_terminal()
    host = os.getenv("NIBLIT_MT5_ADAPTER_HOST", "127.0.0.1")
    port = int(os.getenv("NIBLIT_MT5_ADAPTER_PORT", "8793"))
    if host != "127.0.0.1":
        raise SystemExit("Adapter must bind strictly to 127.0.0.1")
    if int(os.getenv("NIBLIT_MT5_CORE_PID", "0") or 0) <= 0:
        raise SystemExit("NIBLIT_MT5_CORE_PID must identify the authorized Core process")
    if not mt5.initialize(TERMINAL, timeout=10000):
        if not mt5.initialize(timeout=10000):
            print(f"[mt5-adapter] FATAL initialize: {mt5.last_error()}", flush=True)
            return 2
    CONNECTED_SINCE["at"] = time.time()
    account = mt5.account_info()
    print(f"[mt5-adapter] attached classification={classify(account) if account else None} "
          f"account={account_id(account) if account else None}", flush=True)
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"[mt5-adapter] listening on http://{host}:{port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        mt5.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
