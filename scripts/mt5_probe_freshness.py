"""Read-only freshness sweep across broker symbols. No orders, no logins, no permission changes."""
from __future__ import annotations

import json
import os
import time

import MetaTrader5 as mt5


def main() -> int:
    terminal = os.getenv("NIBLIT_MT5_TERMINAL", r"C:\Program Files\MetaTrader 5\terminal64.exe")
    if not mt5.initialize(terminal, timeout=10000):
        print(json.dumps({"initialize": False, "last_error": mt5.last_error()}))
        return 2

    account = mt5.account_info()
    info = mt5.terminal_info()
    now = time.time()
    out = {
        "checked_at": now,
        "terminal_connected": bool(getattr(info, "connected", False)),
        "terminal_ping_last": None,
        "account_classification": "DEMO" if account and account.trade_mode == mt5.ACCOUNT_TRADE_MODE_DEMO else "OTHER",
        "server": getattr(account, "server", None),
        "symbols": {},
        "exchange_time_skew": None,
    }

    all_symbols = mt5.symbols_get() or []
    names = [s.name for s in all_symbols]
    wanted = [n for n in ("BTCUSDm", "ETHUSDm", "XAUUSDm", "EURUSD", "EURUSDm", "1INCHUSDm") if n in names]
    if not wanted:
        wanted = [s.name for s in all_symbols if s.visible][:5]

    for name in wanted:
        # Make sure the symbol is subscribed in Market Watch so the feed can update.
        mt5.symbol_select(name, True)
        tick = mt5.symbol_info_tick(name)
        rates = mt5.copy_rates_from_pos(name, mt5.TIMEFRAME_M15, 0, 3)
        last_bar = None
        if rates is not None and len(rates):
            last_bar = {"time": int(rates[-1]["time"]), "age_seconds": int(now - int(rates[-1]["time"])),
                        "close": float(rates[-1]["close"])}
        out["symbols"][name] = {
            "tick_time": int(tick.time) if tick else None,
            "tick_age_seconds": int(now - tick.time) if tick else None,
            "bid": tick.bid if tick else None,
            "ask": tick.ask if tick else None,
            "last_bar": last_bar,
            "trade_mode": getattr(mt5.symbol_info(name), "trade_mode", None),
        }

    # Broker time vs local time using the most recent tick we can see.
    ages = [v["tick_age_seconds"] for v in out["symbols"].values() if v["tick_age_seconds"] is not None]
    out["min_tick_age_seconds"] = min(ages) if ages else None
    out["any_fresh_tick_60s"] = any(a is not None and a <= 60 for a in ages)
    out["all_stale"] = all(a is not None and a > 300 for a in ages) if ages else None

    mt5.shutdown()
    path = os.getenv("NIBLIT_MT5_PROBE_OUT")
    if path:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(out, handle, indent=2)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
