from __future__ import annotations

import json
import time
from types import SimpleNamespace as Obj
from unittest.mock import Mock
import pytest

from modules.mt5_bridge import MT5Bridge, MT5Unavailable
from modules.mt5_live_orders import (
    LIVE_MAGIC,
    LiveExecutionState,
    LiveKillSwitch,
    LiveOrders,
    LiveRiskPolicy,
)


def _make_live_bridge() -> tuple[MT5Bridge, Mock, dict]:
    api = Mock()
    for name, value in dict(
        ACCOUNT_TRADE_MODE_DEMO=0,
        ACCOUNT_TRADE_MODE_CONTEST=1,
        ACCOUNT_TRADE_MODE_REAL=2,
        TIMEFRAME_M5=5,
        TRADE_ACTION_DEAL=1,
        ORDER_TYPE_BUY=0,
        ORDER_TYPE_SELL=1,
        ORDER_FILLING_FOK=0,
        ORDER_FILLING_IOC=1,
        ORDER_FILLING_RETURN=2,
        ORDER_TIME_GTC=0,
    ).items():
        setattr(api, name, value)

    now = time.time() + 3600
    api.initialize.return_value = True
    api.account_info.return_value = Obj(
        login=99887766,
        server="Broker-Live01",
        trade_mode=2,  # ACCOUNT_TRADE_MODE_REAL
        currency="USD",
        balance=5000.0,
        equity=5000.0,
        profit=0.0,
        margin=0.0,
        margin_free=5000.0,
        leverage=100,
        trade_allowed=True,
        trade_expert=True,
    )
    api.terminal_info.return_value = Obj(
        connected=True,
        build=4200,
        trade_allowed=True,
        tradeapi_disabled=False,
        data_path="D:/MT5/LiveData",
    )
    api.symbols_get.return_value = [Obj(name="EURUSDm", visible=True)]
    api.symbol_info.return_value = Obj(
        visible=True,
        point=0.00001,
        digits=5,
        trade_stops_level=10,
        volume_min=0.01,
        volume_max=50.0,
        volume_step=0.01,
        filling_mode=2,
        trade_mode=4,
    )
    tick_state = {"msc": int(now * 1000), "sec": int(now)}

    def _tick(sym):
        return Obj(
            time_msc=tick_state["msc"],
            time=tick_state["sec"],
            bid=1.08500,
            ask=1.08510,
        )

    api.symbol_info_tick.side_effect = _tick
    api.copy_rates_from_pos.return_value = [
        dict(time=int(now) - 300, open=1.084, high=1.086, low=1.083, close=1.085, tick_volume=25)
    ]
    api.positions_get.return_value = []
    api.orders_get.return_value = []
    api.order_calc_profit.return_value = -5.0
    api.order_calc_margin.return_value = 10.85
    api.order_check.return_value = Obj(retcode=0, comment="Done", margin=10.85, margin_free=4989.15)
    api.order_send.return_value = Obj(
        retcode=10009, deal=7001, order=8001, volume=0.01, price=1.08510, comment="live ok"
    )
    api.history_deals_get.return_value = []

    bridge = MT5Bridge(api)
    # Prime two ticks so quote['fresh'] is True and age_seconds is 0.0
    bridge.snapshot("EURUSDm")
    tick_state["msc"] += 1000
    tick_state["sec"] += 1
    bridge.snapshot("EURUSDm")

    rec = bridge.account_record(api, api.account_info(), api.terminal_info())
    binding = {
        "identity": rec["identity"],
        "environment": "live",
        "server": rec["server"],
        "broker": rec["broker"],
        "terminal_id": rec["terminal_id"],
    }
    return bridge, api, binding


def _intent(bridge: MT5Bridge, api: Mock, **overrides) -> dict:
    base = {
        "account_identity": bridge.identity(api.account_info()),
        "symbol": "EURUSDm",
        "action": "open",
        "side": "buy",
        "volume": 0.01,
        "stop_loss": 1.08000,
        "take_profit": 1.09500,
    }
    base.update(overrides)
    return base


def test_default_live_orders_is_fail_closed(tmp_path):
    bridge, api, binding = _make_live_bridge()
    lo = LiveOrders(
        bridge,
        tmp_path / "live.sqlite3",
        expected_live_binding=binding,
        policy=LiveRiskPolicy(allowed_symbols=("EURUSDm",)),
        execution_transport=api.order_send,
        live_enabled=False,
    )
    assert lo.status()["ready_for_live"] is False
    with pytest.raises(PermissionError, match="disabled"):
        lo.preview(_intent(bridge, api))
    api.order_send.assert_not_called()


def test_refuses_demo_account_on_live_path(tmp_path):
    bridge, api, binding = _make_live_bridge()
    api.account_info.return_value.trade_mode = api.ACCOUNT_TRADE_MODE_DEMO
    lo = LiveOrders(
        bridge,
        tmp_path / "live.sqlite3",
        expected_live_binding=binding,
        policy=LiveRiskPolicy(allowed_symbols=("EURUSDm",)),
        execution_transport=api.order_send,
        live_enabled=True,
    )
    with pytest.raises(PermissionError, match="non-REAL"):
        lo.preview(_intent(bridge, api))
    api.order_send.assert_not_called()


def test_kill_switch_file_and_env_trip_and_clear(tmp_path, monkeypatch):
    flag = tmp_path / "mt5_live_kill.flag"
    ks = LiveKillSwitch(flag)
    assert ks.tripped_reason() is None

    ks.trip("Operator emergency halt")
    assert ks.tripped_reason() == "Operator emergency halt"
    assert ks.clear()["tripped"] is False

    monkeypatch.setenv("NIBLIT_MT5_LIVE_KILL_SWITCH", "1")
    assert "NIBLIT_MT5_LIVE_KILL_SWITCH" in (ks.tripped_reason() or "")
    with pytest.raises(PermissionError, match="env flag"):
        ks.clear()


def test_preview_confirm_fill_and_idempotent_replay(tmp_path):
    bridge, api, binding = _make_live_bridge()
    lo = LiveOrders(
        bridge,
        tmp_path / "live.sqlite3",
        expected_live_binding=binding,
        policy=LiveRiskPolicy(max_volume=0.01, max_risk_cash_per_trade=10.0, allowed_symbols=("EURUSDm",)),
        execution_transport=api.order_send,
        live_enabled=True,
    )
    prev = lo.preview(_intent(bridge, api))
    assert prev["review"]["mode"] == "live"
    assert prev["review"]["estimated_stop_risk"] == pytest.approx(5.0)

    first = lo.confirm(prev["ticket"])
    assert first["state"] == LiveExecutionState.FILLED.value
    assert first["result"]["deal"] == 7001
    assert api.order_send.call_count == 1
    sent_req = api.order_send.call_args.args[0]
    assert sent_req["magic"] == LIVE_MAGIC
    assert sent_req["sl"] == 1.08000

    replay = lo.confirm(prev["ticket"])
    assert replay["idempotent_replay"] is True
    assert replay["state"] == LiveExecutionState.FILLED.value
    assert api.order_send.call_count == 1


def test_unknown_delivery_persists_without_retry_and_reconciles_from_deals(tmp_path):
    bridge, api, binding = _make_live_bridge()
    api.order_send.side_effect = TimeoutError("broker timeout")
    lo = LiveOrders(
        bridge,
        tmp_path / "live.sqlite3",
        expected_live_binding=binding,
        policy=LiveRiskPolicy(allowed_symbols=("EURUSDm",)),
        execution_transport=api.order_send,
        live_enabled=True,
    )
    prev = lo.preview(_intent(bridge, api))
    out = lo.confirm(prev["ticket"])
    assert out["state"] == LiveExecutionState.UNKNOWN.value
    assert api.order_send.call_count == 1
    assert lo.status()["unresolved_tickets"] == 1

    with pytest.raises(ValueError, match="Unresolved live order ticket"):
        lo.preview(_intent(bridge, api))

    prefix = f"niblit_live_{prev['ticket'][:10]}"
    api.history_deals_get.return_value = [Obj(ticket=99101, magic=LIVE_MAGIC, comment=prefix)]
    rec = lo.reconcile()
    assert rec["resolved"] == 1
    assert lo.status()["unresolved_tickets"] == 0


def test_enforces_symbol_allowlist_stop_loss_and_daily_loss_kill_switch(tmp_path):
    bridge, api, binding = _make_live_bridge()
    lo = LiveOrders(
        bridge,
        tmp_path / "live.sqlite3",
        expected_live_binding=binding,
        policy=LiveRiskPolicy(
            max_risk_cash_per_trade=10.0,
            max_daily_loss_cash=25.0,
            allowed_symbols=("EURUSDm",),
        ),
        execution_transport=api.order_send,
        live_enabled=True,
    )
    with pytest.raises(PermissionError, match="outside the live allow-list"):
        lo.preview(_intent(bridge, api, symbol="XAUUSDm"))

    with pytest.raises(ValueError, match="stop_loss is required"):
        lo.preview(_intent(bridge, api, stop_loss=None))

    api.order_calc_profit.return_value = -12.50
    with pytest.raises(ValueError, match="exceeds per-trade cap"):
        lo.preview(_intent(bridge, api))

    api.order_calc_profit.return_value = -5.0
    api.account_info.return_value.balance = 5030.0
    api.account_info.return_value.equity = 5000.0
    with pytest.raises(PermissionError, match="daily loss ceiling"):
        lo.preview(_intent(bridge, api))
    assert lo.kill_switch.tripped_reason() is not None
    api.order_send.assert_not_called()
