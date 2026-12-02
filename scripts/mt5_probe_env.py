"""Minimal read-only probe of the installed MT5 terminal from the isolated adapter env.

No login, no permission change, no order. Produces a redacted environment receipt.
Run with the mt5-adapter venv interpreter only.
"""
from __future__ import annotations

import json
import os
import sys
import time


def safe(value, *keys):
    if value is None:
        return None
    return {k: getattr(value, k, None) for k in keys}


def main() -> int:
    import MetaTrader5 as mt5

    terminal = os.getenv("NIBLIT_MT5_TERMINAL", r"C:\Program Files\MetaTrader 5\terminal64.exe")
    receipt = {"probe": "mt5_environment", "checked_at": time.time(),
               "package_version": mt5.__version__, "python": sys.version.split()[0],
               "terminal_path_configured": terminal, "orders_submitted": 0, "logins": 0}

    ok = mt5.initialize(terminal, timeout=10000)
    receipt["initialize"] = bool(ok)
    if not ok:
        receipt["last_error"] = mt5.last_error()
        # Try attaching to any running terminal without a path.
        ok = mt5.initialize(timeout=10000)
        receipt["initialize_attach"] = bool(ok)
        if not ok:
            receipt["last_error_attach"] = mt5.last_error()

    receipt["version"] = list(mt5.version() or [])
    terminal_info = mt5.terminal_info()
    receipt["terminal"] = safe(terminal_info, "connected", "trade_allowed", "tradeapi_disabled",
                               "build", "community_account", "dlls_allowed", "path", "data_path")
    account = mt5.account_info()
    if account is not None:
        mode_name = "UNKNOWN"
        if account.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO:
            mode_name = "DEMO"
        elif account.trade_mode == mt5.ACCOUNT_TRADE_MODE_REAL:
            mode_name = "LIVE"
        elif account.trade_mode == mt5.ACCOUNT_TRADE_MODE_CONTEST:
            mode_name = "CONTEST"
        # Redact login number and personal fields; keep classification facts.
        receipt["account"] = {
            "classification": mode_name,
            "trade_mode_raw": account.trade_mode,
            "server": account.server,
            "company": account.company,
            "currency": account.currency,
            "balance": account.balance,
            "equity": account.equity,
            "margin_free": account.margin_free,
            "leverage": account.leverage,
            "trade_allowed": account.trade_allowed,
            "trade_expert": getattr(account, "trade_expert", None),
            "login_sha256_prefix": __import__("hashlib").sha256(
                f"{account.server}:{account.login}".encode()).hexdigest()[:16],
        }

    symbols = mt5.symbols_total()
    receipt["symbols_total"] = symbols
    got = mt5.symbols_get()
    receipt["symbols_visible"] = len([s for s in got if getattr(s, "visible", False)]) if got else 0
    receipt["symbol_sample"] = sorted(s.name for s in (got or []) if getattr(s, "visible", False))[:15]

    if got:
        probe_symbol = "EURUSD" if any(s.name == "EURUSD" for s in got) else sorted(s.name for s in got if s.visible)[0]
        receipt["probe_symbol"] = probe_symbol
        tick = mt5.symbol_info_tick(probe_symbol)
        if tick:
            receipt["tick"] = {"bid": tick.bid, "ask": tick.ask,
                               "spread": round(tick.ask - tick.bid, 8),
                               "time": int(tick.time), "age_seconds": int(time.time() - tick.time)}
        info = mt5.symbol_info(probe_symbol)
        if info:
            receipt["symbol_spec"] = safe(info, "digits", "point", "volume_min", "volume_max",
                                          "volume_step", "trade_contract_size", "filling_mode",
                                          "trade_tick_value", "trade_stops_level", "trade_mode")
        rates = mt5.copy_rates_from_pos(probe_symbol, mt5.TIMEFRAME_M15, 1, 5)
        receipt["candles_returned"] = int(len(rates)) if rates is not None else None

    positions = mt5.positions_get()
    orders = mt5.orders_get()
    receipt["positions"] = len(positions) if positions is not None else None
    receipt["pending_orders"] = len(orders) if orders is not None else None
    receipt["last_error_final"] = mt5.last_error()
    mt5.shutdown()

    out = os.getenv("NIBLIT_MT5_PROBE_OUT")
    if out:
        with open(out, "w", encoding="utf-8") as handle:
            json.dump(receipt, handle, indent=2)
    print(json.dumps(receipt, indent=2))
    return 0 if receipt.get("initialize") else 2


if __name__ == "__main__":
    raise SystemExit(main())
