"""Core-owned mandatory stop-loss and take-profit policy for every order.

Every demo and live open order must carry a stop loss and a take profit. Core
computes default levels from the symbol's own closed M5 price data (ATR(14)),
rounds them to the broker tick grid on the correct side of entry, and refuses
the order when the levels are missing, invalid or the price data is unusable.

Policy (overridable with environment variables, bounded):
  * stop distance  = 1.5 x ATR(14) on closed M5 bars
  * minimum stop   = broker stop distance + 2 ticks, 3 x current spread
  * maximum stop   = 5% of entry price; a wider stop is refused, not tightened
  * take profit    = 2.0 x stop distance (2R)
  * rounding       = conservative to the broker tick size and digits

A time-based safeguard (max hold hours, break-even move) is declared here as
optional and is OFF by default. Broker-side SL/TP is the hard protection until
an operator sets and approves a time limit and a position watcher is wired.
"""
from __future__ import annotations

import math
import os
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
from typing import Any, Iterable, Mapping

VERSION = "core-atr-protection/1"
ATR_TIMEFRAME = "M5"
ATR_PERIOD = 14
MIN_BARS = 30
DEFAULT_SL_ATR_MULTIPLE = 1.5
DEFAULT_TP_REWARD_MULTIPLE = 2.0
DEFAULT_MAX_STOP_PERCENT = 5.0
MIN_SL_ATR_MULTIPLE, MAX_SL_ATR_MULTIPLE = 0.5, 10.0
MIN_TP_REWARD_MULTIPLE, MAX_TP_REWARD_MULTIPLE = 1.0, 10.0
MIN_MAX_STOP_PERCENT, MAX_MAX_STOP_PERCENT = 0.5, 20.0
TIME_SAFEGUARD_ENV_HOLD = "NIBLIT_TRADE_MAX_HOLD_HOURS"
TIME_SAFEGUARD_ENV_BREAKEVEN = "NIBLIT_TRADE_BREAKEVEN_R"


class ProtectionError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _env_bounded(name: str, default: float, low: float, high: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    if not math.isfinite(value):
        return default
    return min(high, max(low, value))


def policy() -> dict[str, Any]:
    """Return the active protection policy for preview cards and status."""
    return {
        "version": VERSION,
        "required": True,
        "timeframe": ATR_TIMEFRAME,
        "atr_period": ATR_PERIOD,
        "min_bars": MIN_BARS,
        "sl_atr_multiple": _env_bounded(
            "NIBLIT_TRADE_SL_ATR_MULTIPLE", DEFAULT_SL_ATR_MULTIPLE,
            MIN_SL_ATR_MULTIPLE, MAX_SL_ATR_MULTIPLE),
        "tp_reward_multiple": _env_bounded(
            "NIBLIT_TRADE_TP_REWARD_MULTIPLE", DEFAULT_TP_REWARD_MULTIPLE,
            MIN_TP_REWARD_MULTIPLE, MAX_TP_REWARD_MULTIPLE),
        "max_stop_percent": _env_bounded(
            "NIBLIT_TRADE_SL_MAX_PERCENT", DEFAULT_MAX_STOP_PERCENT,
            MIN_MAX_STOP_PERCENT, MAX_MAX_STOP_PERCENT),
        "minimum_distance": "max(broker stops level + 2 ticks, 3 x spread, 2 ticks)",
        "rounding": "conservative to broker tick size and digits",
        "time_safeguard": time_safeguard(),
    }


def time_safeguard() -> dict[str, Any]:
    """Optional time-based safeguard. Off by default and not enforced here.

    No operator-approved time limit or break-even trigger exists, so these
    defaults stay at 0 (off). Broker stop loss and take profit are hard
    protection. A non-zero configured value is reported but not enforced until
    an approved position watcher owns the move or close.
    """
    def _number(name: str) -> float:
        try:
            value = float((os.getenv(name) or "0").strip() or 0)
        except ValueError:
            return 0.0
        return value if math.isfinite(value) and value > 0 else 0.0

    return {
        "enabled": False,
        "enforced": False,
        "max_hold_hours": _number(TIME_SAFEGUARD_ENV_HOLD),
        "breakeven_trigger_r": _number(TIME_SAFEGUARD_ENV_BREAKEVEN),
        "defaults": {"max_hold_hours": 0.0, "breakeven_trigger_r": 0.0},
        "reason": "Off until Riyaad sets a time limit; broker SL/TP protects every order.",
    }


def _number(value: Any, field: str, *, positive: bool = True) -> float:
    if isinstance(value, bool) or value in (None, ""):
        raise ProtectionError("protection_invalid", f"{field} is required")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ProtectionError("protection_invalid", f"{field} must be a number") from exc
    if not math.isfinite(number) or (positive and number <= 0):
        raise ProtectionError("protection_invalid", f"{field} must be a positive finite number")
    return number


def tick_size(spec: Mapping[str, Any]) -> float:
    if not isinstance(spec, Mapping):
        raise ProtectionError("protection_unavailable", "Symbol specification unavailable")
    raw = spec.get("trade_tick_size")
    try:
        tick = float(raw) if raw not in (None, "") else 0.0
    except (TypeError, ValueError):
        tick = 0.0
    if not math.isfinite(tick) or tick <= 0:
        try:
            tick = float(spec.get("point") or 0.0)
        except (TypeError, ValueError):
            tick = 0.0
    if not math.isfinite(tick) or tick <= 0:
        raise ProtectionError("protection_unavailable", "Symbol tick size is unavailable")
    return tick


def digits_of(spec: Mapping[str, Any]) -> int:
    try:
        digits = int(spec.get("digits"))
    except (TypeError, ValueError) as exc:
        raise ProtectionError("protection_unavailable", "Symbol digits are unavailable") from exc
    if digits < 0 or digits > 12:
        raise ProtectionError("protection_unavailable", "Symbol digits are invalid")
    return digits


def round_to_tick(value: float, tick: float, digits: int, direction: str = "nearest") -> float:
    step = Decimal(str(tick))
    if step <= 0:
        raise ProtectionError("protection_unavailable", "Symbol tick size is invalid")
    raw = (Decimal(str(value)) / step).to_integral_value(
        rounding={"floor": ROUND_FLOOR, "ceil": ROUND_CEILING}.get(direction, ROUND_HALF_UP)
    )
    price = raw * step
    quantum = Decimal(1).scaleb(-digits)
    return float(price.quantize(quantum, rounding=ROUND_HALF_UP))


def minimum_distance(spec: Mapping[str, Any], bid: float, ask: float) -> float:
    tick = tick_size(spec)
    try:
        point = float(spec.get("point") or tick)
        stops_level = float(spec.get("trade_stops_level") or 0.0)
        freeze_level = float(spec.get("trade_freeze_level") or 0.0)
    except (TypeError, ValueError) as exc:
        raise ProtectionError("protection_unavailable", "Broker stop distance is unavailable") from exc
    if not all(math.isfinite(v) and v >= 0 for v in (point, stops_level, freeze_level)):
        raise ProtectionError("protection_unavailable", "Broker stop distance is invalid")
    broker_min = max(stops_level, freeze_level) * point
    spread = max(0.0, ask - bid)
    return max(broker_min + 2 * tick, 3 * spread, 2 * tick)


def atr_from_candles(candles: Iterable[Mapping[str, Any]], period: int = ATR_PERIOD) -> float:
    """Simple ATR over the most recent completed bars; refuse bad or short data."""
    try:
        rows = list(candles)
    except TypeError as exc:
        raise ProtectionError("protection_unavailable", "Price history is unreadable") from exc
    if len(rows) < period + 1:
        raise ProtectionError(
            "protection_unavailable",
            f"Need at least {period + 1} closed bars for ATR({period}); got {len(rows)}.",
        )
    sample = rows[-(period + 1):]
    bars: list[tuple[float, float, float, float]] = []
    last_time: float | None = None
    for row in sample:
        if not isinstance(row, Mapping):
            raise ProtectionError("protection_unavailable", "Price bar is invalid")
        try:
            stamp = row.get("time", row.get("timestamp"))
            if stamp is not None:
                stamp_value = float(stamp)
                if not math.isfinite(stamp_value) or (last_time is not None and stamp_value <= last_time):
                    raise ProtectionError("protection_unavailable", "Price bars are unordered")
                last_time = stamp_value
            o, h, l, c = (float(row[k]) for k in ("open", "high", "low", "close"))
        except (KeyError, TypeError, ValueError) as exc:
            raise ProtectionError("protection_unavailable", "Price bar is invalid") from exc
        if not all(math.isfinite(v) and v > 0 for v in (o, h, l, c)):
            raise ProtectionError("protection_unavailable", "Price bar has an invalid price")
        if h < max(o, c) or l > min(o, c) or h < l:
            raise ProtectionError("protection_unavailable", "Price bar OHLC is inconsistent")
        bars.append((o, h, l, c))
    true_ranges = []
    for (prev_o, prev_h, prev_l, prev_c), (o, h, l, c) in zip(bars, bars[1:]):
        true_ranges.append(max(h - l, abs(h - prev_c), abs(l - prev_c)))
    if len(true_ranges) < period:
        raise ProtectionError("protection_unavailable", "Insufficient true ranges for ATR")
    atr = sum(true_ranges[-period:]) / period
    if not math.isfinite(atr) or atr <= 0:
        raise ProtectionError("protection_unavailable", "ATR is invalid")
    return atr


def _check_side_and_distance(
    side: str, entry: float, stop_loss: float, take_profit: float,
    minimum: float, max_stop_distance: float,
) -> tuple[float, float]:
    stop_distance = (entry - stop_loss) if side == "buy" else (stop_loss - entry)
    target_distance = (take_profit - entry) if side == "buy" else (entry - take_profit)
    if stop_distance <= 0:
        raise ProtectionError("protection_invalid", "stop_loss is on the wrong side of entry")
    if target_distance <= 0:
        raise ProtectionError("protection_invalid", "take_profit is on the wrong side of entry")
    if stop_distance < minimum - 1e-12:
        raise ProtectionError("protection_invalid", f"stop_loss is closer than the broker minimum distance {minimum}")
    if target_distance < minimum - 1e-12:
        raise ProtectionError("protection_invalid", f"take_profit is closer than the broker minimum distance {minimum}")
    if stop_distance > max_stop_distance + 1e-12:
        raise ProtectionError(
            "protection_invalid",
            f"stop_loss distance {stop_distance} exceeds the {max_stop_distance} protection ceiling",
        )
    return stop_distance, target_distance


def build_protection(
    side: str,
    bid: float,
    ask: float,
    spec: Mapping[str, Any],
    candles: Iterable[Mapping[str, Any]],
    *,
    stop_loss: Any = None,
    take_profit: Any = None,
) -> dict[str, Any]:
    """Compute or validate SL/TP for one open order and return the audit record."""
    if side not in {"buy", "sell"}:
        raise ProtectionError("protection_invalid", "side must be buy or sell")
    bid = _number(bid, "bid")
    ask = _number(ask, "ask")
    if ask < bid:
        raise ProtectionError("protection_unavailable", "Crossed quote")
    rules = policy()
    tick = tick_size(spec)
    digits = digits_of(spec)
    entry = ask if side == "buy" else bid
    minimum = minimum_distance(spec, bid, ask)
    max_stop_distance = entry * (float(rules["max_stop_percent"]) / 100.0)
    if max_stop_distance < minimum:
        raise ProtectionError("protection_unavailable", "Broker minimum stop exceeds the protection ceiling")

    explicit_sl = stop_loss not in (None, "")
    explicit_tp = take_profit not in (None, "")
    atr = atr_from_candles(candles)
    sl_multiple = float(rules["sl_atr_multiple"])
    tp_multiple = float(rules["tp_reward_multiple"])
    warnings: list[str] = []

    if explicit_sl:
        raw_stop = _number(stop_loss, "stop_loss")
        stop_distance = (entry - raw_stop) if side == "buy" else (raw_stop - entry)
        if stop_distance <= 0:
            raise ProtectionError("protection_invalid", "stop_loss is on the wrong side of entry")
        if stop_distance > max_stop_distance:
            raise ProtectionError(
                "protection_invalid",
                f"stop_loss distance {stop_distance} exceeds the {max_stop_distance} protection ceiling",
            )
        if stop_distance < minimum:
            raise ProtectionError(
                "protection_invalid",
                f"stop_loss is closer than the broker minimum distance {minimum}",
            )
        rounded_stop = round_to_tick(raw_stop, tick, digits, "floor" if side == "buy" else "ceil")
        sl_distance = abs(entry - rounded_stop)
        while sl_distance < minimum:
            rounded_stop = round_to_tick(
                rounded_stop - tick if side == "buy" else rounded_stop + tick,
                tick, digits, "floor" if side == "buy" else "ceil",
            )
            sl_distance = abs(entry - rounded_stop)
        if not math.isclose(rounded_stop, raw_stop, rel_tol=0, abs_tol=tick / 2 + 1e-12):
            warnings.append("stop_loss was rounded outward to the broker tick grid")
        stop_loss_value = rounded_stop
    else:
        raw_distance = max(sl_multiple * atr, minimum)
        if raw_distance > max_stop_distance:
            raise ProtectionError(
                "protection_invalid",
                f"ATR stop distance {raw_distance} exceeds the {max_stop_distance} protection ceiling",
            )
        raw_stop = entry - raw_distance if side == "buy" else entry + raw_distance
        stop_loss_value = round_to_tick(raw_stop, tick, digits, "floor" if side == "buy" else "ceil")
        sl_distance = abs(entry - stop_loss_value)
        while sl_distance < minimum:
            stop_loss_value = round_to_tick(
                stop_loss_value - tick if side == "buy" else stop_loss_value + tick,
                tick, digits, "floor" if side == "buy" else "ceil",
            )
            sl_distance = abs(entry - stop_loss_value)

    if explicit_tp:
        raw_target = _number(take_profit, "take_profit")
        target_distance = (raw_target - entry) if side == "buy" else (entry - raw_target)
        if target_distance <= 0:
            raise ProtectionError("protection_invalid", "take_profit is on the wrong side of entry")
        if target_distance < minimum:
            raise ProtectionError(
                "protection_invalid",
                f"take_profit is closer than the broker minimum distance {minimum}",
            )
        rounded_target = round_to_tick(raw_target, tick, digits, "ceil" if side == "buy" else "floor")
        tp_distance = abs(rounded_target - entry)
        while tp_distance < minimum:
            rounded_target = round_to_tick(
                rounded_target + tick if side == "buy" else rounded_target - tick,
                tick, digits, "ceil" if side == "buy" else "floor",
            )
            tp_distance = abs(rounded_target - entry)
        if not math.isclose(rounded_target, raw_target, rel_tol=0, abs_tol=tick / 2 + 1e-12):
            warnings.append("take_profit was rounded outward to the broker tick grid")
        take_profit_value = rounded_target
    else:
        raw_target = entry + tp_multiple * sl_distance if side == "buy" else entry - tp_multiple * sl_distance
        take_profit_value = round_to_tick(raw_target, tick, digits, "ceil" if side == "buy" else "floor")
        tp_distance = abs(take_profit_value - entry)
        while tp_distance < minimum:
            take_profit_value = round_to_tick(
                take_profit_value + tick if side == "buy" else take_profit_value - tick,
                tick, digits, "ceil" if side == "buy" else "floor",
            )
            tp_distance = abs(take_profit_value - entry)

    if stop_loss_value <= 0 or take_profit_value <= 0:
        raise ProtectionError("protection_invalid", "stop_loss and take_profit must be positive prices")
    stop_distance, target_distance = _check_side_and_distance(
        side, entry, stop_loss_value, take_profit_value, minimum, max_stop_distance)
    return {
        "version": VERSION,
        "method": "ATR",
        "timeframe": ATR_TIMEFRAME,
        "atr_period": ATR_PERIOD,
        "atr": atr,
        "sl_atr_multiple": sl_multiple,
        "tp_reward_multiple": tp_multiple,
        "max_stop_percent": rules["max_stop_percent"],
        "side": side,
        "entry_reference": entry,
        "stop_loss": stop_loss_value,
        "take_profit": take_profit_value,
        "stop_distance": stop_distance,
        "take_profit_distance": target_distance,
        "reward_risk": target_distance / stop_distance,
        "minimum_distance": minimum,
        "tick_size": tick,
        "digits": digits,
        "explicit": {"stop_loss": explicit_sl, "take_profit": explicit_tp},
        "warnings": warnings,
        "source": "mt5_adapter_closed_M5_bars",
        "time_safeguard": rules["time_safeguard"],
    }


def validate_levels(
    side: str,
    entry_price: float,
    stop_loss: Any,
    take_profit: Any,
    spec: Mapping[str, Any],
    *,
    bid: float | None = None,
    ask: float | None = None,
) -> dict[str, float]:
    """Re-check SL/TP bound to an approval ticket against the current quote grid."""
    if side not in {"buy", "sell"}:
        raise ProtectionError("protection_invalid", "side must be buy or sell")
    if stop_loss in (None, "") or take_profit in (None, ""):
        raise ProtectionError("protection_required", "Every order requires a stop_loss and a take_profit")
    entry = _number(entry_price, "entry_price")
    sl = _number(stop_loss, "stop_loss")
    tp = _number(take_profit, "take_profit")
    tick = tick_size(spec)
    digits = digits_of(spec)
    tolerance = max(1e-12, tick * 1e-6)
    for name, value in (("stop_loss", sl), ("take_profit", tp)):
        rounded = round_to_tick(value, tick, digits, "nearest")
        if abs(rounded - value) > tolerance:
            raise ProtectionError("protection_invalid", f"{name} is not on the broker tick grid")
    if bid is not None and ask is not None:
        minimum = minimum_distance(spec, _number(bid, "bid"), _number(ask, "ask"))
    else:
        point = float(spec.get("point") or tick)
        stops_level = float(spec.get("trade_stops_level") or 0.0)
        freeze_level = float(spec.get("trade_freeze_level") or 0.0)
        minimum = max(max(stops_level, freeze_level) * point + 2 * tick, 2 * tick)
    rules = policy()
    max_stop_distance = entry * (float(rules["max_stop_percent"]) / 100.0)
    stop_distance, target_distance = _check_side_and_distance(
        side, entry, sl, tp, minimum, max_stop_distance)
    return {
        "stop_loss": sl,
        "take_profit": tp,
        "stop_distance": stop_distance,
        "take_profit_distance": target_distance,
        "minimum_distance": minimum,
    }


__all__ = [
    "ProtectionError", "VERSION", "policy", "time_safeguard", "atr_from_candles",
    "build_protection", "validate_levels", "round_to_tick", "tick_size", "digits_of",
    "minimum_distance", "MIN_BARS",
]
