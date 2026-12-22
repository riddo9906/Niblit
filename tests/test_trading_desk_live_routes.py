from __future__ import annotations

import json
import time
from types import SimpleNamespace
import pytest
from fastapi.testclient import TestClient

from modules import trading_desk
from modules.mt5_live_orders import LIVE_MAGIC, LiveOrders, LiveRiskPolicy


def _make_desk(tmp_path, monkeypatch, *, live_orders: LiveOrders | None = None):
    cfg = tmp_path / "freqtrade_config.json"
    cfg.write_text(
        json.dumps(
            {
                "dry_run": True,
                "exchange": {"name": "binance"},
                "trading_mode": "spot",
                "strategy": "SampleStrategy",
                "api_server": {"username": "u", "password": "p"},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("NIBLIT_MT5_LIVE_ENABLED", "0")
    monkeypatch.delenv("NIBLIT_MT5_LIVE_KILL_SWITCH", raising=False)
    monkeypatch.delenv("NIBLIT_VPS_GATEWAY_PROFILE", raising=False)
    monkeypatch.delenv("NIBLIT_DESKTOP_OBSERVATION_ONLY", raising=False)
    desk = trading_desk.Desk(
        root=tmp_path / "desk_root",
        config_path=cfg,
        api_base="http://127.0.0.1:8080/api/v1/",
    )
    app = trading_desk.create_app(desk=desk)
    if live_orders is not None:
        app.state.mt5_live_orders = live_orders
    return TestClient(app, base_url="http://127.0.0.1:8767"), app


def _desk_token_from_html(html: str) -> str:
    marker = 'name="desk-token" content="'
    start = html.index(marker) + len(marker)
    end = html.index('"', start)
    return html[start:end]


class _FakeBridge:
    def __init__(self, *, account=None, terminal=None, tick_data=None, symbol_info=None, positions=None, deals=None):
        self.account = account or SimpleNamespace(
            trade_mode=2,
            trade_allowed=True,
            equity=1000.0,
            balance=1000.0,
            login=99001,
            server="Exness-Real",
        )
        self.terminal = terminal or SimpleNamespace(
            connected=True,
            trade_allowed=True,
            tradeapi_disabled=False,
            terminal_id="TERM-REAL-1",
        )
        self.tick_data = tick_data or {
            "fresh": True,
            "age_seconds": 0.5,
            "bid": 2500.0,
            "ask": 2500.2,
        }
        self.symbol_info = symbol_info or SimpleNamespace(
            visible=True,
            volume_min=0.01,
            volume_max=1.0,
            point=0.01,
            digits=2,
        )
        self.positions = positions if positions is not None else []
        self.deals = deals if deals is not None else []
        self.api = SimpleNamespace(
            ACCOUNT_TRADE_MODE_REAL=2,
            ORDER_TYPE_BUY=0,
            ORDER_TYPE_SELL=1,
            TRADE_ACTION_DEAL=1,
            ORDER_TIME_GTC=0,
            ORDER_FILLING_IOC=1,
            symbol_info=lambda sym: self.symbol_info,
            positions_get=lambda: self.positions,
            history_deals_get=lambda start, end: self.deals,
            order_calc_profit=lambda order_type, sym, vol, price, sl: -abs(float(price) - float(sl)) * float(vol) * 10.0,
            order_check=lambda req: SimpleNamespace(retcode=0, comment="ok"),
        )

    def connect(self):
        return self.api, self.account, self.terminal

    def account_record(self, api, account, terminal):
        return {
            "identity": self.identity(account),
            "environment": "live",
            "server": account.server,
            "broker": "Exness",
            "terminal_id": terminal.terminal_id,
        }

    def identity(self, account):
        return f"mt5:{account.server}:{account.login}"

    def tick(self, api, symbol, account):
        return dict(self.tick_data)


def _armed_live_orders(tmp_path, monkeypatch=None, *, transport=None, policy=None):
    if monkeypatch is not None:
        monkeypatch.setenv(
            "NIBLIT_MT5_KNOWN_ACCOUNTS",
            json.dumps([{"login": "99001", "server": "Exness-Real", "environment": "live", "broker": "Exness"}]),
        )
    binding = {
        "identity": "mt5:Exness-Real:99001",
        "environment": "live",
        "server": "Exness-Real",
        "broker": "Exness",
        "terminal_id": "TERM-REAL-1",
    }
    bridge = _FakeBridge()
    orders = LiveOrders(
        bridge,
        tmp_path / "live_orders.sqlite3",
        expected_live_binding=binding,
        policy=policy or LiveRiskPolicy(max_volume=0.01, max_risk_cash_per_trade=25.0, allowed_symbols=("ETHUSDm",)),
        execution_transport=transport or (lambda req: SimpleNamespace(retcode=10009, deal=777, order=888, volume=req["volume"], price=req["price"], comment="filled")),
        live_enabled=True,
    )
    return orders, binding


def test_live_status_and_kill_switch_lifecycle(tmp_path, monkeypatch):
    client, _ = _make_desk(tmp_path, monkeypatch)
    token = _desk_token_from_html(client.get("/").text)
    auth_headers = {"Origin": "http://127.0.0.1:8767", "x-desk-token": token}

    status_resp = client.get("/api/mt5/live/status")
    assert status_resp.status_code == 200
    status_body = status_resp.json()
    assert status_body["kill_switch_tripped"] is False
    assert status_body["ready_for_live"] is False
    assert status_body["live_enabled"] is False

    # Missing x-desk-token / origin on mutating kill-switch endpoint is rejected
    assert client.post("/api/mt5/live/kill-switch/trip", json={"reason": "test"}).status_code == 403

    trip_resp = client.post(
        "/api/mt5/live/kill-switch/trip",
        json={"reason": "Manual operator halt"},
        headers=auth_headers,
    )
    assert trip_resp.status_code == 200
    trip_body = trip_resp.json()
    assert trip_body["tripped"] is True
    assert trip_body["reason"] == "Manual operator halt"
    assert trip_body["status"]["kill_switch_tripped"] is True

    clear_resp = client.post("/api/mt5/live/kill-switch/clear", headers=auth_headers)
    assert clear_resp.status_code == 200
    clear_body = clear_resp.json()
    assert clear_body["tripped"] is False
    assert clear_body["status"]["kill_switch_tripped"] is False


def test_clear_kill_switch_returns_409_when_env_enforced(tmp_path, monkeypatch):
    client, _ = _make_desk(tmp_path, monkeypatch)
    token = _desk_token_from_html(client.get("/").text)
    auth_headers = {"Origin": "http://127.0.0.1:8767", "x-desk-token": token}

    monkeypatch.setenv("NIBLIT_MT5_LIVE_KILL_SWITCH", "1")
    resp = client.post("/api/mt5/live/kill-switch/clear", headers=auth_headers)
    assert resp.status_code == 409


def test_live_orders_enable_gating_and_order_execution_flow(tmp_path, monkeypatch):
    orders, binding = _armed_live_orders(tmp_path, monkeypatch)
    client, _ = _make_desk(tmp_path, monkeypatch, live_orders=orders)
    token = _desk_token_from_html(client.get("/").text)
    auth_headers = {"Origin": "http://127.0.0.1:8767", "x-desk-token": token}

    ready_status = client.get("/api/mt5/live/status")
    assert ready_status.status_code == 200
    assert ready_status.json()["ready_for_live"] is True
    assert ready_status.json()["live_enabled"] is True

    intent_body = {
        "symbol": "ETHUSDm",
        "action": "open",
        "side": "buy",
        "volume": 0.01,
        "stop_loss": 2490.0,
        "take_profit": 2600.0,
        "account_identity": binding["identity"],
    }
    preview = orders.preview(intent_body)
    assert preview["ticket"]
    assert preview["review"]["estimated_stop_risk"] == pytest.approx(1.02, rel=1e-3)

    confirmed = orders.confirm(preview["ticket"])
    assert confirmed["state"] == "filled"
    assert confirmed["result"]["retcode"] == 10009

    # Tripping the kill switch via route blocks subsequent live order previews
    trip_resp = client.post(
        "/api/mt5/live/kill-switch/trip",
        json={"reason": "Emergency freeze during test"},
        headers=auth_headers,
    )
    assert trip_resp.status_code == 200
    assert client.get("/api/mt5/live/status").json()["ready_for_live"] is False

    with pytest.raises(PermissionError, match="kill switch"):
        orders.preview(
            {
                **intent_body,
                "stop_loss": 2495.0,
            }
        )


def test_live_orders_blocks_disabled_and_non_real_account(tmp_path):
    binding = {
        "identity": "mt5:Exness-Demo:11002",
        "environment": "live",
        "server": "Exness-Demo",
        "broker": "Exness",
        "terminal_id": "TERM-DEMO-1",
    }
    disabled_bridge = _FakeBridge(
        account=SimpleNamespace(
            trade_mode=0,
            trade_allowed=True,
            equity=1000.0,
            balance=1000.0,
            login=11002,
            server="Exness-Demo",
        ),
        terminal=SimpleNamespace(
            connected=True,
            trade_allowed=True,
            tradeapi_disabled=False,
            terminal_id="TERM-DEMO-1",
        ),
    )
    disabled_orders = LiveOrders(
        disabled_bridge,
        tmp_path / "disabled_live.sqlite3",
        expected_live_binding=binding,
        execution_transport=lambda req: SimpleNamespace(retcode=10009, deal=1, order=2, volume=0.01, price=2500.0, comment=""),
        live_enabled=False,
    )
    assert disabled_orders.status()["ready_for_live"] is False
    with pytest.raises(PermissionError, match="disabled"):
        disabled_orders.preview(
            {
                "symbol": "ETHUSDm",
                "action": "open",
                "side": "buy",
                "volume": 0.01,
                "stop_loss": 2490.0,
                "account_identity": binding["identity"],
            }
        )

    enabled_non_real = LiveOrders(
        disabled_bridge,
        tmp_path / "non_real_live.sqlite3",
        expected_live_binding=binding,
        execution_transport=lambda req: SimpleNamespace(retcode=10009, deal=1, order=2, volume=0.01, price=2500.0, comment=""),
        live_enabled=True,
    )
    with pytest.raises(PermissionError, match="non-REAL"):
        enabled_non_real.preview(
            {
                "symbol": "ETHUSDm",
                "action": "open",
                "side": "buy",
                "volume": 0.01,
                "stop_loss": 2490.0,
                "account_identity": binding["identity"],
            }
        )


def test_live_orders_ambiguous_delivery_no_retry_and_reconcile(tmp_path, monkeypatch):
    calls = []

    def flaky_transport(req):
        calls.append(req)
        if len(calls) == 1:
            raise TimeoutError("broker timeout")
        return SimpleNamespace(retcode=10009, deal=555, order=666, volume=req["volume"], price=req["price"], comment="ok")

    orders, binding = _armed_live_orders(tmp_path, monkeypatch, transport=flaky_transport)
    preview = orders.preview(
        {
            "symbol": "ETHUSDm",
            "action": "open",
            "side": "buy",
            "volume": 0.01,
            "stop_loss": 2490.0,
            "take_profit": 2600.0,
            "account_identity": binding["identity"],
        }
    )
    first_confirm = orders.confirm(preview["ticket"])
    assert first_confirm["state"] == "unknown"
    assert len(calls) == 1

    # Re-confirming an unknown ticket returns idempotent state without retrying transport
    second_confirm = orders.confirm(preview["ticket"])
    assert second_confirm["state"] == "unknown"
    assert second_confirm.get("idempotent_replay") is True
    assert len(calls) == 1

    # Reconciling against matching magic and ticket comment resolves state to reconciled
    orders.bridge.deals = [
        SimpleNamespace(
            ticket=555,
            magic=LIVE_MAGIC,
            comment=f"niblit_live_{preview['ticket'][:10]}",
            time=time.time(),
        )
    ]
    rec = orders.reconcile()
    assert rec["resolved"] == 1
    assert orders.confirm(preview["ticket"])["state"] == "reconciled"
    assert len(calls) == 1
