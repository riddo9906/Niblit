"""One thin trade path: preview -> single-use Core ticket -> lease -> Cloud executor."""
from __future__ import annotations

import hashlib
import json
import pathlib
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import approval_authority, executor_api, trade_path, trade_path_api


DEMO_ACCOUNT = {"account": "0af8e5b637563fd5", "classification": "DEMO", "currency": "USD"}
LIVE_ACCOUNT = {"account": "8733c2a77613f34f", "classification": "LIVE", "currency": "USD"}
SPEC = {"symbol": "BTCUSDm", "tradable": True, "digits": 2, "point": 0.01,
        "trade_tick_size": 0.01, "trade_stops_level": 10, "trade_freeze_level": 0,
        "volume_min": 0.01, "volume_max": 100.0, "volume_step": 0.01, "filling_mode": 3}
TICK = {"symbol": "BTCUSDm", "bid": 46510.2, "ask": 46516.6, "fresh": True,
        "age_seconds": 1.2, "valid": True, "digits": 2, "source": "mt5_symbol_info_tick"}
CANDLES = []
for _i in range(30):
    _o = 46400.0 + _i * 2
    CANDLES.append({"time": 1797740000 + _i * 300, "open": _o, "high": _o + 70,
                    "low": _o - 30, "close": _o + 5})


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "approvals.sqlite3"))
    monkeypatch.setenv("NIBLIT_CORE_EXECUTOR_DB", str(tmp_path / "executor.sqlite3"))
    switch = tmp_path / "trade-live-switch.json"
    monkeypatch.setenv("NIBLIT_TRADE_LIVE_SWITCH_FILE", str(switch))
    adapter = {
        "account": dict(DEMO_ACCOUNT),
        "symbol": dict(SPEC),
        "tick": dict(TICK),
        "positions": {"positions": [], "count": 0},
        "candles": [dict(row) for row in CANDLES],
    }
    monkeypatch.setattr(trade_path, "_adapter_get", lambda path: _fake_adapter_get(adapter, path))
    calls = []
    def fake_cloud(path, body):
        calls.append((path, body))
        return {
            "ok": True, "dispatched": True, "trace_id": body["trace_id"],
            "fill": {"ticket": 666, "order": 555, "volume": 0.01, "price": 46516.6},
            "position": {"ticket": 555, "volume": 0.01, "symbol": "BTCUSDM"},
            "positions_after": [{"ticket": 555, "volume": 0.01, "symbol": "BTCUSDM"}],
            "broker_response": {"retcode": 10009, "order": 555, "deal": 666, "ok": True},
            "receipt": {"action": "trading.demo.dispatch", "result": "dispatched", "recorded": True},
        }
    monkeypatch.setattr(trade_path, "_cloud_post", fake_cloud)
    return {"tmp": tmp_path, "switch": switch, "adapter": adapter, "cloud": calls}


def _fake_adapter_get(adapter, path):
    if path == "/v1/account":
        return dict(adapter["account"])
    if path.startswith("/v1/symbol/"):
        return dict(adapter["symbol"])
    if path.startswith("/v1/tick/"):
        return dict(adapter["tick"])
    if path == "/v1/positions":
        return dict(adapter["positions"])
    if path.startswith("/v1/rates/"):
        return {"symbol": "BTCUSDm", "timeframe": "M5", "count": len(adapter["candles"]),
                "candles": [dict(row) for row in adapter["candles"]]}
    raise AssertionError(path)


def _order(environment="demo", symbol="BTCUSDm", side="buy", volume=0.01):
    return {"environment": environment, "symbol": symbol, "side": side, "volume": volume}


def test_demo_path_preview_ticket_confirm_and_broker_fill(env):
    preview = trade_path.preview(_order())
    assert preview["environment"] == "demo"
    assert preview["approval_required"] is False
    review = preview["preview"]
    assert review["symbol"] == "BTCUSDm"
    assert review["side"] == "buy"
    assert review["lots"] == 0.01
    assert review["current_price"] == 46516.6
    assert review["max_lots"] == 0.01
    assert review["open_positions_now"] == 0
    assert review["orders_used_today"] == 0
    assert review["same_symbol_15m"]["blocked"] is False
    assert preview["single_use"] is True
    assert preview["action_digest"]
    # Protection policy computes and shows SL/TP on the approval card.
    expected_sl = round(round(46516.6 - 150.0, 2), 2)
    expected_tp = round(round(46516.6 + 300.0, 2), 2)
    assert review["stop_loss"] == expected_sl
    assert review["take_profit"] == expected_tp
    assert review["stop_loss"] < review["current_price"] < review["take_profit"]
    assert review["protection"]["method"] == "ATR"
    assert review["protection_policy"]["required"] is True

    result = trade_path.confirm(preview["ticket"], expected_action_digest=preview["action_digest"])
    assert result["dispatched"] is True
    assert result["fill"]["ticket"] == 666
    assert result["position"]["ticket"] == 555
    assert result["approval_consumed"] is True
    assert result["core_approval"]["approval_id"].startswith("niblit-exec-apr-")
    assert result["environment"] == "demo"
    assert len(env["cloud"]) == 1
    path, body = env["cloud"][0]
    assert path == "/trading/governed/trade/dispatch"
    assert body["environment"] == "demo"
    assert body["order_request"]["symbol"] == "BTCUSDm"
    assert body["order_request"]["side"] == "buy"
    assert body["order_request"]["volume"] == 0.01
    assert body["order_request"]["price"] == 46516.6
    assert body["order_request"]["stop_loss"] == expected_sl
    assert body["order_request"]["take_profit"] == expected_tp
    assert body["ticket"]["sl"] == expected_sl
    assert body["ticket"]["tp"] == expected_tp
    assert body["ticket"]["executing_identity"] == "mt5-trade:0af8e5b637563fd5"


def test_single_use_ticket_refuses_reuse_and_replay(env):
    preview = trade_path.preview(_order())
    assert trade_path.confirm(preview["ticket"], expected_action_digest=preview["action_digest"])["dispatched"]
    assert len(env["cloud"]) == 1
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm(preview["ticket"], expected_action_digest=preview["action_digest"])
    assert exc.value.code == "approval_replayed"
    assert len(env["cloud"]) == 1


def test_ticket_refuses_wrong_binding_and_missing_approval(env):
    preview = trade_path.preview(_order())
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm(preview["ticket"], expected_action_digest="0" * 64)
    assert exc.value.code == "binding_mismatch"
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm("bogus-ticket", expected_action_digest=preview["action_digest"])
    assert exc.value.code == "ticket_unknown"
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm(preview["ticket"], expected_action_digest="")
    assert exc.value.code == "binding_missing"
    assert len(env["cloud"]) == 0


def test_preview_refuses_invalid_explicit_protection(env):
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview({**_order(), "stop_loss": 47000.0})
    assert exc.value.code == "protection_invalid"
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview({**_order(), "take_profit": 100.0})
    assert exc.value.code == "protection_invalid"
    assert env["cloud"] == []


def test_preview_refuses_when_protection_price_data_is_missing(env):
    env["adapter"]["candles"] = []
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview(_order())
    assert exc.value.code == "protection_unavailable"
    assert env["cloud"] == []


def test_confirm_refuses_ticket_without_bound_sl_tp(env):
    action = {
        "tool": trade_path.TOOL_NAME, "environment": "demo", "symbol": "BTCUSDm",
        "side": "buy", "volume": 0.01, "price": 46516.6, "bid": 46510.2, "ask": 46516.6,
        "sl": None, "tp": None, "account_identity": DEMO_ACCOUNT["account"],
        "executing_identity": "mt5-trade:" + DEMO_ACCOUNT["account"],
    }
    record = approval_authority.issue_approval(
        principal_id=trade_path.PRINCIPAL, tool_name=trade_path.TOOL_NAME,
        workspace_root="mt5-trade:demo", action=action, ttl_seconds=120, preview={})
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm(record["approval_id"], expected_action_digest=record["action_digest"])
    assert exc.value.code == "protection_required"
    assert env["cloud"] == []


def test_confirm_refuses_bound_protection_that_is_invalid_at_current_quote(env):
    preview = trade_path.preview(_order())
    # Price falls so the bound buy stop loss is now above the market entry.
    env["adapter"]["tick"].update(bid=46200.0, ask=46201.0)
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm(preview["ticket"], expected_action_digest=preview["action_digest"])
    assert exc.value.code == "protection_invalid"
    assert env["cloud"] == []


def test_switch_path_falls_back_to_runtime_descriptor(env, monkeypatch):
    monkeypatch.delenv("NIBLIT_TRADE_LIVE_SWITCH_FILE", raising=False)
    declared = trade_path._descriptor_switch_value()
    assert declared.endswith("trade-live-switch.json")
    assert pathlib.Path(trade_path._switch_path()).as_posix().lower() == pathlib.Path(declared).as_posix().lower()
    # Env override still wins when set.
    monkeypatch.setenv("NIBLIT_TRADE_LIVE_SWITCH_FILE", str(env["switch"]))
    assert trade_path._switch_path() == env["switch"]


def test_over_cap_volume_is_refused_at_preview(env):
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview(_order(volume=0.02))
    assert exc.value.code == "over_max_lots"
    assert env["cloud"] == []


def test_live_is_off_by_default_and_switch_needs_explicit_confirm(env):
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview(_order(environment="live"))
    assert exc.value.code == "live_disabled"
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.set_live_enabled(True, confirm="yes")
    assert exc.value.code == "live_switch_confirmation_required"
    assert trade_path.live_enabled() is False
    state = trade_path.set_live_enabled(True, confirm=trade_path.CONFIRM_ENABLE, actor="Riyaad")
    assert state["enabled"] is True
    assert trade_path.live_enabled() is True
    assert json.loads(env["switch"].read_text(encoding="utf-8"))["set_by"] == "Riyaad"


def test_live_path_uses_fake_broker_and_needs_explicit_yes(env):
    trade_path.set_live_enabled(True, confirm=trade_path.CONFIRM_ENABLE)
    env["adapter"]["account"].clear()
    env["adapter"]["account"].update(LIVE_ACCOUNT)
    preview = trade_path.preview(_order(environment="live"))
    assert preview["environment"] == "live"
    assert preview["approval_required"] is True
    # No yes yet: refused, ticket stays pending, nothing sent.
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.confirm(preview["ticket"], expected_action_digest=preview["action_digest"], approve=False)
    assert exc.value.code == "explicit_approval_required"
    assert env["cloud"] == []
    # Live preview also carries computed SL/TP before the operator approves.
    assert preview["preview"]["stop_loss"] < preview["preview"]["current_price"] < preview["preview"]["take_profit"]
    result = trade_path.confirm(preview["ticket"], expected_action_digest=preview["action_digest"],
                                approve=True, actor="Riyaad")
    assert result["environment"] == "live"
    assert result["dispatched"] is True
    assert result["approval_consumed"] is True
    path, body = env["cloud"][0]
    assert body["environment"] == "live"
    assert body["order_request"]["stop_loss"] == preview["preview"]["stop_loss"]
    assert body["order_request"]["take_profit"] == preview["preview"]["take_profit"]
    assert body["ticket"]["sl"] == preview["preview"]["stop_loss"]
    assert body["ticket"]["tp"] == preview["preview"]["take_profit"]
    assert body["ticket"]["executing_identity"] == "mt5-trade:8733c2a77613f34f"
    assert body["actor"] == "Riyaad"


def test_live_refuses_second_same_symbol_order_inside_15_minutes(env):
    trade_path.set_live_enabled(True, confirm=trade_path.CONFIRM_ENABLE)
    env["adapter"]["account"].clear()
    env["adapter"]["account"].update(LIVE_ACCOUNT)
    first = trade_path.preview(_order(environment="live"))
    trade_path.confirm(first["ticket"], expected_action_digest=first["action_digest"], approve=True, actor="Riyaad")
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview(_order(environment="live"), now=time.time() + 1)
    assert exc.value.code == "same_symbol_15m"
    assert "retry after" in exc.value.detail
    # Different symbol passes the 15-minute rule but stops at the one-order-a-day cap.
    env["adapter"]["symbol"] = {**SPEC, "symbol": "SOLUSDm"}
    env["adapter"]["tick"] = {**TICK, "symbol": "SOLUSDm"}
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview(_order(environment="live", symbol="SOLUSDm"), now=time.time() + 1)
    assert exc.value.code == "max_orders_per_day"


def test_live_refuses_when_open_position_cap_reached(env):
    trade_path.set_live_enabled(True, confirm=trade_path.CONFIRM_ENABLE)
    env["adapter"]["account"].clear()
    env["adapter"]["account"].update(LIVE_ACCOUNT)
    env["adapter"]["positions"] = {"positions": [{"ticket": 555}], "count": 1}
    with pytest.raises(trade_path.TradePathError) as exc:
        trade_path.preview(_order(environment="live"))
    assert exc.value.code == "max_open_positions"


def test_live_core_lease_allows_live_mutation_and_refuses_other(env):
    assert "live.order.submit" in executor_api.ALLOWED_MUTATIONS
    assert "demo.order.submit" in executor_api.ALLOWED_MUTATIONS
    approval = executor_api.issue_approval(
        ticket_payload={"symbol": "BTCUSDm", "side": "buy", "volume": 0.01, "price": 46516.6,
                        "sl": None, "tp": None, "executing_identity": "mt5-trade:8733c2a77613f34f"},
        trace_id="trade-test-lease", ttl_seconds=60)
    lease = executor_api.acquire_lease(
        mutation="live.order.submit", owner_identity="mt5-trade:8733c2a77613f34f",
        host="test", pid=10, trace_id="trade-test-lease", approval_id=approval["approval_id"])
    with pytest.raises(executor_api.ExecutorAuthorityError) as exc:
        executor_api.acquire_lease(
            mutation="live.close.everything", owner_identity="x", host="test", pid=10,
            trace_id="trade-test-lease", approval_id=approval["approval_id"])
    assert exc.value.code == "mutation_not_allowlisted"
    assert lease["lease_id"]


def test_trade_routes_preview_confirm_and_switch(env, monkeypatch):
    monkeypatch.setattr(trade_path_api.control_api, "guard", lambda request, mutation=False: None)
    monkeypatch.setattr(trade_path_api.control_api, "audit", lambda *args, **kwargs: True)
    app = FastAPI()
    app.include_router(trade_path_api.router)
    client = TestClient(app)
    preview = client.post("/api/trading/trade/preview", json=_order())
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["preview"]["symbol"] == "BTCUSDm"
    confirmed = client.post("/api/trading/trade/confirm", json={
        "ticket_id": body["ticket"], "action_digest": body["action_digest"], "approve": False})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["fill"]["ticket"] == 666
    again = client.post("/api/trading/trade/confirm", json={
        "ticket_id": body["ticket"], "action_digest": body["action_digest"]})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "approval_replayed"
    switch = client.post("/api/trading/trade/live/switch", json={"enabled": True, "confirm": "ENABLE_LIVE_ORDERS"})
    assert switch.status_code == 200
    assert switch.json()["enabled"] is True
