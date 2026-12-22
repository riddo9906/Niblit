"""Core trade protection policy maths and refusal tests (no broker calls)."""
from __future__ import annotations

import pytest

from modules import trade_protection as tp

SPEC = {
    "symbol": "BTCUSDm", "digits": 2, "point": 0.01, "trade_tick_size": 0.01,
    "trade_stops_level": 10, "trade_freeze_level": 0, "currency_base": "BTC",
    "currency_profit": "USD", "trade_mode": 4,
}
BARS = []
for i in range(30):
    o = 46400.0 + i * 2
    BARS.append({"time": 1797740000 + i * 300, "open": o, "high": o + 70,
                 "low": o - 30, "close": o + 5})


def test_buy_defaults_use_atr_round_to_tick_and_correct_sides():
    result = tp.build_protection("buy", 46510.2, 46516.6, SPEC, BARS)
    assert result["atr"] == pytest.approx(100.0)
    assert result["entry_reference"] == pytest.approx(46516.6)
    # 1.5 x ATR = 150; 2R = 300, both on the 0.01 grid.
    assert result["stop_loss"] == pytest.approx(46366.6)
    assert result["take_profit"] == pytest.approx(46816.6)
    assert result["stop_loss"] < result["entry_reference"] < result["take_profit"]
    assert result["reward_risk"] == pytest.approx(2.0)
    assert result["time_safeguard"]["enabled"] is False


def test_sell_defaults_mirror_buy_around_entry():
    result = tp.build_protection("sell", 46510.2, 46516.6, SPEC, BARS)
    assert result["entry_reference"] == pytest.approx(46510.2)
    assert result["stop_loss"] == pytest.approx(46660.2)
    assert result["take_profit"] == pytest.approx(46210.2)
    assert result["take_profit"] < result["entry_reference"] < result["stop_loss"]


def test_rounding_is_conservative_to_symbol_tick_and_digits():
    # A 3-digit tick with 4 digits forces both levels outward.
    spec = {**SPEC, "digits": 4, "point": 0.0001, "trade_tick_size": 0.001, "trade_stops_level": 0}
    bars = [{"time": 1797740000 + i * 300, "open": 1.1000, "high": 1.1010,
             "low": 1.0990, "close": 1.1005} for i in range(30)]
    buy = tp.build_protection("buy", 1.1000, 1.1002, spec, bars)
    assert buy["stop_loss"] == pytest.approx(round(buy["stop_loss"], 3))
    assert buy["take_profit"] == pytest.approx(round(buy["take_profit"], 3))
    assert buy["stop_loss"] <= 1.1002 - 1.5 * buy["atr"]
    assert buy["take_profit"] >= 1.1002 + 2 * (1.1002 - buy["stop_loss"])


def test_explicit_levels_validated_and_rounded_outward():
    result = tp.build_protection(
        "buy", 46510.2, 46516.6, SPEC, BARS,
        stop_loss=46300.006, take_profit=47000.004)
    assert result["explicit"] == {"stop_loss": True, "take_profit": True}
    assert result["stop_loss"] == pytest.approx(46300.0)
    assert result["take_profit"] == pytest.approx(47000.01)
    assert any("rounded outward" in warning for warning in result["warnings"])


def test_explicit_stop_only_derives_take_profit_at_two_r():
    result = tp.build_protection("buy", 46510.2, 46516.6, SPEC, BARS, stop_loss=46400.0)
    sl_distance = result["entry_reference"] - result["stop_loss"]
    assert result["explicit"] == {"stop_loss": True, "take_profit": False}
    assert result["take_profit"] - result["entry_reference"] == pytest.approx(2 * sl_distance, abs=0.02)


@pytest.mark.parametrize("kwargs", [
    {"stop_loss": 47000.0},   # wrong side for a buy
    {"take_profit": 46000.0},  # wrong side for a buy
    {"stop_loss": 0},          # not positive
    {"take_profit": -5},       # negative
    {"stop_loss": float("nan")},
    {"take_profit": float("inf")},
    {"stop_loss": 46516.5},    # inside the broker minimum distance
])
def test_invalid_explicit_values_are_refused(kwargs):
    with pytest.raises(tp.ProtectionError) as exc:
        tp.build_protection("buy", 46510.2, 46516.6, SPEC, BARS, **kwargs)
    assert exc.value.code == "protection_invalid"


def test_stop_wider_than_ceiling_is_refused_not_tightened():
    with pytest.raises(tp.ProtectionError) as exc:
        tp.build_protection("buy", 46510.2, 46516.6, SPEC, BARS, stop_loss=40000.0)
    assert exc.value.code == "protection_invalid"
    assert "ceiling" in exc.value.detail


def test_missing_or_bad_price_history_refuses_protection():
    with pytest.raises(tp.ProtectionError) as exc:
        tp.build_protection("buy", 46510.2, 46516.6, SPEC, BARS[:10])
    assert exc.value.code == "protection_unavailable"
    bad = [dict(row) for row in BARS]
    bad[-1]["high"] = bad[-1]["low"] - 1
    with pytest.raises(tp.ProtectionError) as exc:
        tp.build_protection("buy", 46510.2, 46516.6, SPEC, bad)
    assert exc.value.code == "protection_unavailable"


def test_validate_levels_requires_both_and_rechecks_current_quote():
    with pytest.raises(tp.ProtectionError) as exc:
        tp.validate_levels("buy", 46516.6, None, 46816.6, SPEC)
    assert exc.value.code == "protection_required"
    ok = tp.validate_levels("buy", 46516.6, 46366.6, 46816.6, SPEC, bid=46510.2, ask=46516.6)
    assert ok["stop_distance"] == pytest.approx(150.0)
    with pytest.raises(tp.ProtectionError) as exc:
        tp.validate_levels("buy", 46516.6, 46366.671, 46816.6, SPEC)
    assert exc.value.code == "protection_invalid"


def test_policy_declares_time_safeguard_off_by_default(monkeypatch):
    monkeypatch.delenv(tp.TIME_SAFEGUARD_ENV_HOLD, raising=False)
    monkeypatch.delenv(tp.TIME_SAFEGUARD_ENV_BREAKEVEN, raising=False)
    policy = tp.policy()
    assert policy["required"] is True
    assert policy["time_safeguard"]["enabled"] is False
    assert policy["time_safeguard"]["enforced"] is False
    assert policy["time_safeguard"]["max_hold_hours"] == 0.0
