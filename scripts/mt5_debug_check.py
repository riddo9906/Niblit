"""Isolate which request field MT5 order_check rejects. No order is sent."""
import json

import MetaTrader5 as mt5

mt5.initialize(r"C:\Program Files\MetaTrader 5\terminal64.exe", timeout=10000)
symbol = "BTCUSDm"
info = mt5.symbol_info(symbol)
tick = mt5.symbol_info_tick(symbol)

base = {
    "action": mt5.TRADE_ACTION_DEAL,
    "symbol": symbol,
    "volume": 0.01,
    "type": mt5.ORDER_TYPE_BUY,
    "price": tick.ask,
    "deviation": 20,
    "type_time": mt5.ORDER_TIME_GTC,
    "type_filling": mt5.ORDER_FILLING_FOK,
}
variants = {
    "base_no_comment_no_magic": dict(base),
    "with_magic": {**base, "magic": 2400001},
    "with_short_comment": {**base, "comment": "r24 check"},
    "with_long_comment": {**base, "comment": "niblit r24 lifecycle preflight"},
    "ioc_filling": {**base, "type_filling": mt5.ORDER_FILLING_IOC},
    "return_filling": {**base, "type_filling": mt5.ORDER_FILLING_RETURN},
    "with_sl_tp": {**base, "sl": tick.ask - 200, "tp": tick.ask + 400},
}
out = {"filling_mode_bits": info.filling_mode, "exemode": info.trade_exemode,
       "stops_level": info.trade_stops_level, "digits": info.digits,
       "ask": tick.ask, "results": {}}
for name, request in variants.items():
    result = mt5.order_check(request)
    out["results"][name] = None if result is None else {
        "retcode": result.retcode, "comment": getattr(result, "comment", None),
        "margin": getattr(result, "margin", None), "balance": getattr(result, "balance", None),
    }
print(json.dumps(out, indent=2))
mt5.shutdown()
