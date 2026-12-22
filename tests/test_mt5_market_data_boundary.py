from __future__ import annotations

import json
from types import SimpleNamespace

from modules import market_api
from modules.mt5_bridge import MT5Bridge


class PositionFreeFakeMT5:
    ACCOUNT_TRADE_MODE_DEMO = 0
    TIMEFRAME_M5 = 5

    def __init__(self):
        self.position_reads = 0
        self.order_reads = 0
        self.rate_args = None

    def initialize(self, *_args, **_kwargs):
        return True

    def account_info(self):
        return SimpleNamespace(currency="USD", trade_mode=0, login=55554444, server="Example-Demo")

    def terminal_info(self):
        return SimpleNamespace(connected=True)

    def symbol_info(self, _symbol):
        return SimpleNamespace(visible=True)

    def copy_rates_from_pos(self, symbol, timeframe, start, count):
        self.rate_args = (symbol, timeframe, start, count)
        return [{
            "time": 1_700_000_000,
            "open": 1.0,
            "high": 1.2,
            "low": 0.9,
            "close": 1.1,
            "tick_volume": 42,
        }]

    def positions_get(self, *_args, **_kwargs):
        self.position_reads += 1
        raise AssertionError("protected broker positions must never be enumerated")

    def orders_get(self, *_args, **_kwargs):
        self.order_reads += 1
        raise AssertionError("broker orders must never be enumerated by market bars")


def _known_demo_accounts(monkeypatch):
    monkeypatch.setenv(
        "NIBLIT_MT5_KNOWN_ACCOUNTS",
        json.dumps([{"login": "55554444", "server": "Example-Demo", "environment": "demo", "broker": "Example"}]),
    )


def test_mt5_bridge_market_bars_reads_only_closed_ohlcv(monkeypatch):
    _known_demo_accounts(monkeypatch)
    api = PositionFreeFakeMT5()
    bridge = MT5Bridge(api)

    rows = bridge.market_bars("EURUSD", timeframe="5m", bars=25)

    assert rows == [{
        "timestamp": 1_700_000_000,
        "open": 1.0,
        "high": 1.2,
        "low": 0.9,
        "close": 1.1,
        "volume": 42,
    }]
    assert api.rate_args == ("EURUSD", api.TIMEFRAME_M5, 1, 25)
    assert api.position_reads == 0
    assert api.order_reads == 0


def test_market_api_mt5_bars_uses_only_position_free_adapter(monkeypatch):
    class Adapter:
        def __init__(self):
            self.called = False
            self.snapshot_called = False

        def market_bars(self, symbol, *, timeframe, bars):
            self.called = (symbol, timeframe, bars)
            return [{
                "timestamp": 1_700_000_000,
                "open": 1.0,
                "high": 1.2,
                "low": 0.9,
                "close": 1.1,
                "volume": 42,
            }]

        def snapshot(self, *_args, **_kwargs):
            self.snapshot_called = True
            raise AssertionError("Market API must not call adapter.snapshot")

    adapter = Adapter()
    monkeypatch.setattr(market_api, "_trading", lambda: SimpleNamespace(adapters={"mt5": adapter}))

    result = market_api.fetch_bars("EURUSD", source="mt5", timeframe="5m", bars=25)

    assert result["status"] == "available"
    assert result["source"] == "mt5:closed_bars_only"
    assert adapter.called == ("EURUSD", "5m", 25)
    assert adapter.snapshot_called is False


def test_broker_position_projection_fails_closed_without_adapter_snapshot(monkeypatch):
    class Adapter:
        called = False

        def snapshot(self, *_args, **_kwargs):
            self.called = True
            raise AssertionError("unfiltered snapshot must not be called")

    adapter = Adapter()
    monkeypatch.setattr(market_api, "_trading", lambda: SimpleNamespace(adapters={"mt5": adapter}))

    result = market_api._broker_positions({})

    assert result["available"] is False
    assert result["positions"] == []
    assert adapter.called is False


def test_protected_ticket_is_excluded_before_position_projection():
    status = {
        "orders": [
            {
                "id": "safe-order",
                "action": "open",
                "state": "open",
                "symbol": "EURUSD",
                "payload": json.dumps({
                    "position_id": "safe-position",
                    "ticket": "1001001",
                    "prepared": {"volume": 0.01, "entry": 1.1},
                }),
                "result": json.dumps({"ticket": "1001001"}),
            },
            {
                "id": "protected-order",
                "action": "open",
                "state": "open",
                "symbol": "EURUSD",
                "payload": json.dumps({
                    "position_id": "622748453",
                    "ticket": "622748453",
                    "prepared": {"volume": 0.01, "entry": 1.1},
                }),
                "result": json.dumps({"ticket": "622748453"}),
            },
        ]
    }

    rows = market_api._positions(status)

    assert len(rows) == 1
    assert rows[0]["position_id"] == "safe-position"
    assert "622748453" not in json.dumps(rows)


def test_protected_ticket_is_not_projected_as_an_order_ticket():
    status = {
        "orders": [
            {
                "id": "protected-order",
                "action": "open",
                "state": "open",
                "symbol": "EURUSD",
                "payload": json.dumps({"strategy": "test"}),
                "result": json.dumps({"ticket": 622748453}),
            }
        ]
    }

    assert market_api._project_orders(status) == []

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


@pytest.fixture()
def api_client(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("NIBLIT_CONTROL_READ_ONLY", raising=False)
    app = FastAPI()
    app.include_router(market_api.router)
    return TestClient(app, base_url="http://127.0.0.1:5000")


class RefusingMT5Adapter:
    def __init__(self):
        self.snapshot_calls = 0
        self.reconcile_calls = 0

    def snapshot(self, *_args, **_kwargs):
        self.snapshot_calls += 1
        raise AssertionError("MT5 snapshot must not be reached through Market Desk")

    def reconcile(self, *_args, **_kwargs):
        self.reconcile_calls += 1
        raise AssertionError("MT5 reconciliation must not be reached through Market Desk")


class RefusingTradingRuntime:
    def __init__(self):
        self.adapter = RefusingMT5Adapter()
        self.adapters = {"mt5": self.adapter}
        self.propose_calls = 0
        self.observe_calls = 0
        self.activate_calls = 0

    def status(self):
        return {"orders": [], "sessions": [], "events": []}

    def propose(self, *_args, **_kwargs):
        self.propose_calls += 1
        raise AssertionError("MT5 proposal must not be reached")

    def observe(self, *_args, **_kwargs):
        self.observe_calls += 1
        raise AssertionError("MT5 observer must not be started")

    def session(self, _ident):
        return {"spec": {"adapter": "mt5"}}

    def activate(self, *_args, **_kwargs):
        self.activate_calls += 1
        raise AssertionError("MT5 activation must not be reached")


def test_market_policy_rejects_automatic_execution(api_client):
    response = api_client.put("/market/policy", json={"execution_mode": "auto"})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "auto_mode_requires_core_approval"
    assert api_client.get("/market/policy").json()["execution_mode"] == "observe"


def test_market_session_start_refuses_mt5_before_observer_creation(api_client, monkeypatch):
    runtime = RefusingTradingRuntime()
    monkeypatch.setattr(market_api, "_trading", lambda: runtime)
    response = api_client.post("/market/session/start")
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "mt5_protected_position_boundary"
    assert runtime.observe_calls == 0
    assert runtime.adapter.snapshot_calls == 0


def test_market_reconcile_skips_mt5_adapter(api_client, monkeypatch):
    runtime = RefusingTradingRuntime()
    monkeypatch.setattr(market_api, "_trading", lambda: runtime)
    response = api_client.post("/market/reconcile")
    assert response.status_code == 200
    assert response.json()["reconciled"] is False
    assert response.json()["results"][0]["available"] is False
    assert runtime.adapter.reconcile_calls == 0
    assert runtime.adapter.snapshot_calls == 0


def test_market_execute_refuses_mt5_before_proposal(api_client, monkeypatch):
    runtime = RefusingTradingRuntime()
    monkeypatch.setattr(market_api, "_trading", lambda: runtime)
    monkeypatch.setattr(market_api, "eligibility", lambda *_args, **_kwargs: {"eligible": True, "reasons": []})
    monkeypatch.setattr(market_api, "_policy_store", lambda: SimpleNamespace(get=lambda: {
        "policy": {"execution_mode": "manual", "monitor_seconds": 300, "risk_per_trade_pct": 0.1}
    }))
    response = api_client.post("/market/execute", json={
        "signal": {"symbol": "EURUSD", "side": "buy"}, "confirm": True
    })
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "mt5_protected_position_boundary"
    assert runtime.propose_calls == 0
    assert runtime.adapter.snapshot_calls == 0


def test_market_session_activation_refuses_mt5_before_activation(api_client, monkeypatch):
    runtime = RefusingTradingRuntime()
    monkeypatch.setattr(market_api, "_trading", lambda: runtime)
    response = api_client.post("/market/session/activate", json={
        "id": "a" * 32,
        "spec_hash": "b" * 64,
        "acknowledgement": "ACTIVATE_BOUNDED_DEMO_SESSION",
    })
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "mt5_protected_position_boundary"
    assert runtime.activate_calls == 0
    assert runtime.adapter.snapshot_calls == 0


def test_market_close_refuses_without_echoing_position_identifier(api_client):
    response = api_client.post("/market/positions/622748453/close", json={})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "mt5_protected_position_boundary"
    assert "622748453" not in response.text

class AccountTelemetryFakeMT5(PositionFreeFakeMT5):
    ACCOUNT_TRADE_MODE_DEMO = 0
    ACCOUNT_TRADE_MODE_REAL = 1

    def __init__(self):
        super().__init__()
        self.account_reads = 0
        self.terminal_reads = 0

    def account_info(self):
        self.account_reads += 1
        return SimpleNamespace(
            currency="USD",
            trade_mode=self.ACCOUNT_TRADE_MODE_DEMO,
            login=55554444,
            server="Example-Demo",
            balance=1000.0,
            equity=1012.5,
            margin=12.0,
            margin_free=1000.5,
            leverage=100,
            trade_allowed=True,
        )

    def terminal_info(self):
        self.terminal_reads += 1
        return SimpleNamespace(
            connected=True,
            trade_allowed=True,
            tradeapi_disabled=False,
            build=5000,
            path="must-not-be-returned",
            data_path="must-not-be-returned",
        )


def test_mt5_account_projection_is_sanitized_and_never_enumerates_positions(monkeypatch):
    _known_demo_accounts(monkeypatch)
    api = AccountTelemetryFakeMT5()
    bridge = MT5Bridge(api)

    result = bridge.account_projection()

    assert result["connected"] is True
    assert result["mode"] == "demo"
    assert result["currency"] == "USD"
    assert result["balance"] == 1000.0
    assert result["equity"] == 1012.5
    assert result["free_margin"] == 1000.5
    assert result["trade_allowed"] is True
    assert result["positions_available"] is False
    assert result["positions_reason"] == "disabled_by_protected_position_boundary"
    assert "login" not in result and "server" not in result
    assert "terminal_path" not in result and "path" not in result
    assert api.account_reads == 1
    assert api.terminal_reads == 1
    assert api.position_reads == 0
    assert api.order_reads == 0

def test_market_account_exposes_only_sanitized_mt5_account_telemetry(api_client, monkeypatch):
    class AccountOnlyAdapter:
        def __init__(self):
            self.account_projection_calls = 0
            self.snapshot_calls = 0

        def account_projection(self):
            self.account_projection_calls += 1
            return {
                "connected": True,
                "available": True,
                "mode": "demo",
                "currency": "USD",
                "balance": 1000.0,
                "equity": 1005.0,
                "free_margin": 990.0,
                "positions_available": False,
                "positions_reason": "disabled_by_protected_position_boundary",
            }

        def snapshot(self, *_args, **_kwargs):
            self.snapshot_calls += 1
            raise AssertionError("account telemetry must not call MT5 snapshot")

    runtime = RefusingTradingRuntime()
    adapter = AccountOnlyAdapter()
    runtime.adapters["mt5"] = adapter
    monkeypatch.setattr(market_api, "_trading", lambda: runtime)
    monkeypatch.setattr(market_api, "_controls", lambda _status: {})

    response = api_client.get("/market/account")

    assert response.status_code == 200
    assert response.json()["mt5"]["connected"] is True
    assert response.json()["mt5"]["positions_available"] is False
    assert "login" not in response.json()["mt5"]
    assert "server" not in response.json()["mt5"]
    assert adapter.account_projection_calls == 1
    assert adapter.snapshot_calls == 0
