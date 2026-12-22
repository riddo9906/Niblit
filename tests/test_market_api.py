"""Market API: policy enforcement, real-source labelling and refusals."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import market_api


def _bars(symbol="BTCUSDm", count=140, start=1_700_000_000.0, base=100.0):
    rows = []
    price = base
    for index in range(count):
        price += 0.25 if index % 7 else -0.2
        rows.append({"timestamp": start + index * 300.0, "open": price,
                     "high": price + 0.5, "low": price - 0.5, "close": price,
                     "volume": 12.0})
    return rows


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("NIBLIT_CONTROL_READ_ONLY", raising=False)
    app = FastAPI()
    app.include_router(market_api.router)
    return TestClient(app, base_url="http://127.0.0.1:5000")


def test_policy_defaults_are_served(client):
    payload = client.get("/market/policy").json()
    assert payload["execution_mode"] == "observe"
    assert payload["allowed_sides"] == ["buy", "sell"]
    assert 0 < payload["risk_per_trade_pct"] <= 5


def test_policy_update_persists_and_versions(client):
    first = client.put("/market/policy", json={"risk_per_trade_pct": 0.75})
    assert first.status_code == 200
    assert first.json()["risk_per_trade_pct"] == 0.75
    history = client.get("/market/policy/history").json()
    assert history["version"] == 2
    assert history["history"][0]["patched"] == {"risk_per_trade_pct": 0.75}
    assert history["history"][0]["actor"]


def test_out_of_range_policy_is_refused_not_clamped(client):
    response = client.put("/market/policy", json={"risk_per_trade_pct": 99})
    assert response.status_code == 422
    assert client.get("/market/policy").json()["risk_per_trade_pct"] != 99


def test_unknown_policy_field_is_refused(client):
    assert client.put("/market/policy", json={"leverage": 10}).status_code == 422


def test_strategy_records_come_from_the_live_registry(client):
    records = client.get("/market/strategies").json()["strategies"]
    names = {record["strategy_id"] for record in records}
    assert {"trend_v1", "breakout_v1"} <= names
    assert all(record["source"].startswith("modules.demo_strategy") for record in records)


def test_strategy_suspend_round_trips(client):
    response = client.patch("/market/strategies/trend_v1", json={"status": "suspended"})
    assert response.status_code == 200
    assert response.json()["status"] == "suspended"
    records = client.get("/market/strategies").json()["strategies"]
    assert next(r for r in records if r["strategy_id"] == "trend_v1")["status"] == "suspended"


def test_unknown_strategy_is_refused(client):
    assert client.patch("/market/strategies/nope", json={"status": "active"}).status_code == 422


def test_ccxt_ohlcv_arrays_are_normalised_to_seconds():
    # CCXT returns positional arrays with millisecond timestamps.
    raw = [[1_700_000_000_000 + index * 300_000, 100 + index, 101 + index,
            99 + index, 100.5 + index, 5.0] for index in range(3)]
    bars, note = market_api._normalise_bars(raw)
    assert note == "list"
    assert len(bars) == 3
    assert bars[0]["timestamp"] == 1_700_000_000.0
    assert bars[1]["timestamp"] - bars[0]["timestamp"] == 300.0
    assert bars[0]["close"] == 100.5
    assert bars[0]["volume"] == 5.0


def test_synthetic_observation_is_refused(client):
    response = client.post("/market/observe", json={"source": "simulated", "symbols": ["BTCUSDm"]})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "synthetic_data_refused"


def test_observation_uses_supplied_market_data_and_policy(client, monkeypatch):
    monkeypatch.setattr(market_api, "fetch_bars", lambda symbol, **kwargs: {
        "status": "available", "source": "test_provider:dataframe", "detail": "",
        "bars": _bars(symbol), "timeframe": kwargs.get("timeframe", "5m")})
    client.put("/market/policy", json={"allowed_symbols": ["BTCUSDm", "ETHUSDm"],
                                       "min_confidence": 0.0, "execution_mode": "manual"})
    response = client.post("/market/observe",
                           json={"source": "recorded", "symbols": ["BTCUSDm"]})
    assert response.status_code == 200
    payload = response.json()
    assert payload["errors"] == []
    assert len(payload["evaluations"]) == 1
    evaluation = payload["evaluations"][0]
    assert evaluation["symbol"] == "BTCUSDm"
    assert evaluation["detail"]["features"]["data_source"] == "test_provider:dataframe"
    assert evaluation["detail"]["features"]["evaluation_id"].startswith("evaluation-")
    assert payload["data_quality"]["symbols_evaluated"] == 1


def test_market_data_failure_is_reported_per_symbol(client, monkeypatch):
    monkeypatch.setattr(market_api, "fetch_bars", lambda symbol, **kwargs: {
        "status": "unavailable", "source": "market_data_providers",
        "detail": "no provider available", "bars": [], "timeframe": "5m"})
    payload = client.post("/market/observe",
                          json={"source": "recorded", "symbols": ["BTCUSDm"]}).json()
    assert payload["evaluations"] == []
    assert payload["errors"][0]["symbol"] == "BTCUSDm"
    assert "no provider available" in payload["errors"][0]["error"]


def test_trading_endpoints_refuse_when_no_core_is_bound(client, monkeypatch):
    # An unbound Core means no trading runtime: an empty positions list would be
    # a lie about a flat account, so the endpoint refuses instead.
    import server

    monkeypatch.setattr(market_api, "_BOUND_CORE", [None])
    monkeypatch.setattr(server, "bound_core", lambda: None)
    response = client.get("/market/positions")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "trading_runtime_unavailable"


def test_market_read_never_constructs_a_core(client, monkeypatch):
    # Constructing a Core on a GET would start schedulers and providers. The
    # read path must only take a Core that is already bound and refuse otherwise.
    import server

    monkeypatch.setattr(market_api, "_BOUND_CORE", [None])
    monkeypatch.setattr(server, "bound_core", lambda: None)
    monkeypatch.setattr(
        server, "get_core",
        lambda: pytest.fail("market reads must not construct a NiblitCore"),
    )
    assert market_api.control_state_core() is None
    response = client.get("/market/positions")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "trading_runtime_unavailable"


def test_market_read_uses_an_already_bound_core(monkeypatch):
    import server

    bound = object()
    monkeypatch.setattr(market_api, "_BOUND_CORE", [None])
    monkeypatch.setattr(server, "bound_core", lambda: bound)
    monkeypatch.setattr(
        server, "get_core",
        lambda: pytest.fail("market reads must not construct a NiblitCore"),
    )
    assert market_api.control_state_core() is bound


def test_exposure_calculation_is_exact_and_unit_checked(client):
    response = client.post("/market/exposure", json={
        "positions": [{"position_id": "p1", "symbol": "EURUSD", "side": "buy",
                       "volume": 1, "strategy_id": "s1"}],
        "instrument_metadata": {"EURUSD": {"contract_size": 100_000, "quote_currency": "USD"}},
        "prices": {"EURUSD": 1.10},
        "currency_rates": {"USD": 1.0},
        "equity": 20_000.0,
    })
    assert response.status_code == 200
    report = response.json()["exposure"]
    assert report["per_instrument"]["EURUSD"] == pytest.approx(110_000.0)
    assert report["leverage"] == pytest.approx(5.5)


def test_exposure_refuses_an_unpriced_position(client):
    response = client.post("/market/exposure", json={
        "positions": [{"symbol": "EURUSD", "side": "buy", "volume": 1}],
        "instrument_metadata": {"EURUSD": {"contract_size": 100_000}},
        "prices": {},
        "currency_rates": {"USD": 1.0},
    })
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "exposure_rejected"


def test_correlation_returns_a_validated_matrix(client, monkeypatch):
    series = {"BTCUSDm": _bars("BTCUSDm", base=30_000.0),
              "ETHUSDm": _bars("ETHUSDm", base=2_000.0),
              "XAUUSD": _bars("XAUUSD", base=1_800.0)}
    monkeypatch.setattr(market_api, "fetch_bars", lambda symbol, **kwargs: {
        "status": "available", "source": "test_provider", "detail": "",
        "bars": series[symbol], "timeframe": "1d"})
    response = client.get("/market/correlation?symbols=BTCUSDm,ETHUSDm,XAUUSD")
    assert response.status_code == 200
    payload = response.json()
    matrix = payload["matrix"]
    assert len(matrix) == 3
    for row in range(3):
        assert matrix[row][row] == 1.0
        for column in range(3):
            assert matrix[row][column] == pytest.approx(matrix[column][row])
    assert payload["data_status"] == "available"
    assert payload["return_convention"] == "simple_returns"
    assert payload["observations"] > 0


def test_correlation_refuses_a_single_instrument(client):
    response = client.get("/market/correlation?symbols=BTCUSDm")
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "insufficient_instruments"


def test_backtest_requires_a_real_dataset(client, monkeypatch):
    monkeypatch.setattr(market_api, "fetch_bars", lambda symbol, **kwargs: {
        "status": "unavailable", "source": "market_data_providers",
        "detail": "no provider available", "bars": [], "timeframe": "5m"})
    response = client.post("/market/backtest", json={"symbol": "BTCUSDm", "bar_count": 500})
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "dataset_unavailable"


def test_evaluation_status_of_unknown_job_is_404(client):
    assert client.get("/market/evaluations/eval-missing").status_code == 404


def test_governance_policy_lifecycle_is_enforced_over_http(client):
    created = client.post("/market/policies", json={
        "policy_id": "risk-policy", "owner": "risk-owner",
        "scope": {"environment": "demo"}, "rules": {"max_position_notional": 10_000}})
    assert created.status_code == 200
    assert created.json()["status"] == "draft"
    illegal = client.post("/market/policies/risk-policy/transitions",
                          json={"to_state": "active"})
    assert illegal.status_code == 409
    assert illegal.json()["detail"]["code"] == "invalid_transition"
    validated = client.post("/market/policies/risk-policy/transitions",
                            json={"to_state": "validated"})
    assert validated.status_code == 200
    history = client.get("/market/policies/risk-policy/history").json()
    assert [row["to_state"] for row in history["transitions"]] == ["draft", "validated"]


def test_account_uses_active_demo_and_real_adapter_observation():
    status = {"mt5_accounts": {
        "connected": True,
        "active": {"identity": "demo-1", "environment": "demo", "login": "2"},
        "known": [{"identity": "stale", "environment": "contest",
                    "equity": None, "trade_allowed": False}],
        "observation": {"available": True, "connected": True, "mode": "demo",
                        "equity": 9993.07, "balance": 10000.0, "currency": "USD",
                        "trade_allowed": True},
    }}
    account = market_api._account(status)
    assert account["connected"] is True
    assert account["mode"] == "demo"
    assert account["equity"] == 9993.07
    assert account["balance"] == 10000.0
    assert account["currency"] == "USD"
    assert account["trade_allowed"] is True
    assert account["source"] == "mt5 adapter account projection"


def test_account_does_not_invent_metrics_without_observation():
    status = {"mt5_accounts": {
        "connected": True,
        "active": {"identity": "demo-1", "environment": "demo"},
        "known": [{"identity": "stale", "environment": "contest"}],
    }}
    account = market_api._account(status)
    assert account["connected"] is True
    assert account["mode"] == "demo"
    assert account["equity"] is None
    assert account["balance"] is None
    assert account["currency"] is None
    assert account["trade_allowed"] is False
    assert "unavailable" in account["source"]


def test_account_is_honest_when_connected_has_no_active_profile():
    status = {"mt5_accounts": {"connected": True, "active": None,
                               "known": [{"environment": "contest"}]}}
    account = market_api._account(status)
    assert account["connected"] is False
    assert account["mode"] is None
    assert "active verified account profile" in account["error"]
