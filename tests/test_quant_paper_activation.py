"""Focused tests for the bounded paper activation hook.

Covers: live request refused, bounded N enforced (no default cap), idle makes
no calls, one paper run returns a rule result record through the audit path,
real completed bars come from Core's MT5 adapter, prose-only strategies are
refused, and each runnable rule is tested on its own bars.
"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import server
from modules import capability_registry, quant_strategies_registry as qsr
from modules.loopback_guard import is_loopback_host


class _AuditSink:
    def __init__(self):
        self.rows = []

    def queue_audit(self, event, subject, outcome, detail="", **_kwargs):
        self.rows.append((event, subject, outcome, detail))


@pytest.fixture()
def audit(monkeypatch):
    sink = _AuditSink()
    monkeypatch.setattr(capability_registry, "_registry", sink)
    return sink


@pytest.fixture()
def paper_env(monkeypatch, tmp_path):
    ledger = tmp_path / "signals.jsonl"
    monkeypatch.setenv("NIBLIT_TRADING_BACKEND", "paper")
    monkeypatch.setenv("NIBLIT_QUANT_PAPER_LEDGER", str(ledger))
    for flag in ("NIBLIT_TRADING_ALLOW_EXECUTION", "NIBLIT_FREQTRADE_ALLOW_EXECUTION",
                 "NIBLIT_LIVE_TRADING", "NIBLIT_ALLOW_LIVE_ORDERS"):
        monkeypatch.delenv(flag, raising=False)
    return ledger


def _loopback():
    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"))


def _payload(**overrides):
    body = {"strategy": "turtle-trading", "asset": "SPY", "bars": 2}
    body.update(overrides)
    return body


_BASE_TIME = 1700000000
_DAY = 86400


def _turtle_bars():
    """60 flat bars, then a 20/55-bar breakout bar, a hold bar and an exit bar."""
    bars = [{"time": _BASE_TIME + i * _DAY, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0} for i in range(60)]
    bars.append({"time": _BASE_TIME + 60 * _DAY, "open": 100.0, "high": 105.0,
                 "low": 100.0, "close": 104.0})
    bars.append({"time": _BASE_TIME + 61 * _DAY, "open": 104.0, "high": 105.0,
                 "low": 103.0, "close": 104.0})
    bars.append({"time": _BASE_TIME + 62 * _DAY, "open": 104.0, "high": 104.0,
                 "low": 98.0, "close": 99.0})
    return bars


def _short_turtle_bars():
    bars = [{"time": _BASE_TIME + i * _DAY, "open": 100.0, "high": 101.0,
             "low": 99.0, "close": 100.0} for i in range(60)]
    bars.append({"time": _BASE_TIME + 60 * _DAY, "open": 100.0, "high": 100.0,
                 "low": 95.0, "close": 96.0})
    bars.append({"time": _BASE_TIME + 61 * _DAY, "open": 96.0, "high": 97.0,
                 "low": 95.0, "close": 96.0})
    bars.append({"time": _BASE_TIME + 62 * _DAY, "open": 96.0, "high": 102.0,
                 "low": 96.0, "close": 101.5})
    return bars


def _trend_bars(count, start=100.0, step=1.0):
    bars = []
    price = start
    for i in range(count):
        prev = price
        price = start + step * (i + 1)
        open_, close = prev, price
        bars.append({"time": _BASE_TIME + i * _DAY, "open": open_,
                     "high": max(open_, close) + 0.5,
                     "low": min(open_, close) - 0.5, "close": close})
    return bars


def _flat_bars(count):
    return [{"time": _BASE_TIME + i * _DAY, "open": 100.0, "high": 100.0,
             "low": 100.0, "close": 100.0} for i in range(count)]


@pytest.fixture()
def market(monkeypatch):
    captured = {}

    def fake_fetch(asset, count=qsr.RULE_FETCH_COUNT):
        captured["asset"] = asset
        captured["count"] = count
        return _turtle_bars()

    monkeypatch.setattr(qsr, "_fetch_completed_bars", fake_fetch)
    return captured


def test_live_request_refused(paper_env, audit):
    response = server.quant_paper_run(_payload(mode="live"), _loopback())
    assert response.status_code == 403
    body = qsr.json.loads(response.body)
    assert body["refused"] is True and body["reason"].startswith("live_mode_refused")
    assert body["execution_authorized"] is False and body["live_order_path"] == "absent"
    assert not paper_env.exists()
    assert audit.rows and audit.rows[-1][2] == "refused"


def test_live_backend_env_refused(monkeypatch, paper_env, audit):
    monkeypatch.setenv("NIBLIT_TRADING_BACKEND", "live")
    response = server.quant_paper_run(_payload(), _loopback())
    assert response.status_code == 403
    body = qsr.json.loads(response.body)
    assert "paper_guard_refused" in body["reason"]
    assert not paper_env.exists()


def test_order_fields_refused(paper_env, audit):
    for extra in ({"order": {"symbol": "SPY"}}, {"quantity": 1}, {"side": "buy"},
                  {"broker": "x"}, {"live": True}):
        response = server.quant_paper_run(_payload(**extra), _loopback())
        assert response.status_code == 403, extra
        body = qsr.json.loads(response.body)
        assert body["reason"].startswith("order_field_refused"), extra
    assert not paper_env.exists()


def test_bounded_n_enforced_no_default(paper_env, audit):
    missing = server.quant_paper_run(_payload(bars=None), _loopback())
    assert missing.status_code == 400
    assert qsr.json.loads(missing.body)["reason"] == "bars_required_no_default"

    no_key = _payload()
    no_key.pop("bars")
    absent = server.quant_paper_run(no_key, _loopback())
    assert absent.status_code == 400
    assert qsr.json.loads(absent.body)["reason"] == "bars_required_no_default"

    zero = server.quant_paper_run(_payload(bars=0), _loopback())
    assert zero.status_code == 400
    over = server.quant_paper_run(_payload(bars=qsr.MAX_PAPER_BARS + 1), _loopback())
    assert over.status_code == 400
    assert "bars_out_of_bounds" in qsr.json.loads(over.body)["reason"]
    boolean = server.quant_paper_run(_payload(bars=True), _loopback())
    assert boolean.status_code == 400
    assert not paper_env.exists()


def test_idle_makes_no_calls(paper_env, audit):
    # Reading status or registry must not touch the adapter or the ledger.
    with patch.object(qsr, "_adapter", side_effect=AssertionError("adapter called while idle")):
        assert qsr.paper_status()["required_backend"] == "paper"
        assert qsr.list_capabilities()["counts"]["strategies"] == 14
        assert qsr.resolve_groups()["all_resolved"] is True
    assert not paper_env.exists()
    assert audit.rows == []


def test_one_paper_run_returns_result(paper_env, audit, market):
    response = server.quant_paper_run(_payload(bars=3, request_id="req-1"), _loopback())
    assert response.status_code == 200
    body = qsr.json.loads(response.body)
    assert body["ok"] is True and body["refused"] is False
    assert body["strategy"] == "turtle-trading"
    assert body["capability_id"] == "quant.strategy.turtle_trading"
    assert body["asset"] == "SPY"
    assert body["bars_requested"] == 3 and body["bars_completed"] == 3
    assert body["mode"] == "paper_simulation"
    assert body["execution_authorized"] is False and body["live_order_path"] == "absent"
    assert body["data"]["source"] == "mt5_adapter"
    assert body["data"]["timeframe"] == qsr.RULE_FETCH_TIMEFRAME
    assert body["data"]["completed_bars"] == len(_turtle_bars())
    assert "Turtle System 1" in body["rule"]
    signs = [row["side"] for row in body["signals"]]
    assert signs == ["long", "long", "flat"]
    assert [row["bar"] for row in body["signals"]] == [1, 2, 3]
    for row in body["signals"]:
        assert row["reason"] and row["bar_time"].endswith("Z")
    assert "breakout" in body["signals"][0]["reason"]
    assert "exit" in body["signals"][2]["reason"]
    assert body["audited"] is True
    lines = paper_env.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 3
    first_line = qsr.json.loads(lines[0])
    assert first_line["signal"]["side"] == "long"
    assert first_line["signal"]["reason"] == body["signals"][0]["reason"]
    assert first_line["signal"]["bar_time"] == body["signals"][0]["bar_time"]
    assert audit.rows[-1][0] == qsr.PAPER_RUN_EVENT
    assert audit.rows[-1][1] == "req-1" and audit.rows[-1][2] == "ok"
    assert "quant.strategy.turtle_trading" in audit.rows[-1][3]


def test_unknown_strategy_and_bad_asset_refused(paper_env, audit):
    bad_strategy = server.quant_paper_run(_payload(strategy="no-such"), _loopback())
    assert bad_strategy.status_code == 400
    assert qsr.json.loads(bad_strategy.body)["reason"] == "unknown_strategy"
    bad_asset = server.quant_paper_run(_payload(asset="../SPY"), _loopback())
    assert bad_asset.status_code == 400
    assert qsr.json.loads(bad_asset.body)["reason"] == "invalid_asset"
    assert not paper_env.exists()


def test_every_strategy_is_runnable_or_refused(paper_env, audit, monkeypatch):
    rules = qsr._paper_rules()
    components = qsr.load_registry()["components"]
    names = sorted(n for n, c in components.items() if c["kind"] == "strategy")
    assert len(names) == 14
    assert set(rules.runnable_names()) == {"aqr-century-trend", "aqr-tsmom", "turtle-trading"}
    assert set(rules.runnable_names()) | set(rules.refused_names()) == set(names)


def test_no_runnable_rule_strategies_refused(paper_env, audit, monkeypatch):
    rules = qsr._paper_rules()

    def no_fetch(asset, count=qsr.RULE_FETCH_COUNT):
        raise AssertionError("market fetch must not run for a refused strategy")

    monkeypatch.setattr(qsr, "_fetch_completed_bars", no_fetch)
    for name in rules.refused_names():
        response = server.quant_paper_run(_payload(strategy=name, bars=2), _loopback())
        assert response.status_code == 400, name
        body = qsr.json.loads(response.body)
        assert body["reason"].startswith("no_runnable_rule:"), body
        assert "has no runnable rule" in body["reason"], body
        assert body["execution_authorized"] is False
        assert audit.rows[-1][2] == "refused"
    assert not paper_env.exists()


def test_market_data_unavailable_writes_no_signal(paper_env, audit, monkeypatch):
    def no_bars(asset, count=qsr.RULE_FETCH_COUNT):
        raise qsr.MarketDataError(
            f"market_data_unavailable: MT5 adapter has no bars for this asset (rates_unavailable)", 404)

    monkeypatch.setattr(qsr, "_fetch_completed_bars", no_bars)
    response = server.quant_paper_run(_payload(bars=2), _loopback())
    assert response.status_code == 404
    body = qsr.json.loads(response.body)
    assert body["refused"] is True
    assert body["reason"].startswith("market_data_unavailable")
    assert body["execution_authorized"] is False
    assert not paper_env.exists()
    assert audit.rows[-1][2] == "refused"


def test_insufficient_market_history_refused(paper_env, audit, monkeypatch):
    monkeypatch.setattr(qsr, "_fetch_completed_bars",
                        lambda asset, count=qsr.RULE_FETCH_COUNT: _turtle_bars()[:10])
    response = server.quant_paper_run(_payload(bars=2), _loopback())
    assert response.status_code == 422
    body = qsr.json.loads(response.body)
    assert body["reason"].startswith("insufficient_market_history")
    assert "needs 56 completed bars, got 10" in body["reason"]
    assert not paper_env.exists()
    assert audit.rows[-1][2] == "refused"


def test_fetch_completed_bars_uses_adapter_completed_bars(monkeypatch):
    calls = {}
    candles = [
        {"time": _BASE_TIME + 2 * _DAY, "open": 102.0, "high": 103.0, "low": 101.0, "close": 102.5},
        {"time": _BASE_TIME + 1 * _DAY, "open": 100.0, "high": 101.0, "low": 99.0, "close": 100.5},
        {"time": _BASE_TIME, "open": 0.0, "high": 1.0, "low": 0.0, "close": 1.0},
        {"time": _BASE_TIME + 3 * _DAY, "open": 102.5, "high": 102.0, "low": 101.0, "close": 101.5},
    ]

    def fake_get(path, params):
        calls["path"] = path
        calls["params"] = params
        return {"symbol": "SPY", "timeframe": "D1", "candles": candles}

    monkeypatch.setattr(qsr, "_adapter_get", fake_get)
    bars = qsr._fetch_completed_bars("SPY")
    assert calls["path"] == "/v1/rates/SPY"
    assert calls["params"] == {"timeframe": "D1", "count": qsr.RULE_FETCH_COUNT, "start_pos": 1}
    assert [bar["time"] for bar in bars] == [_BASE_TIME + _DAY, _BASE_TIME + 2 * _DAY]
    assert set(bars[0]) == {"time", "open", "high", "low", "close"}


def test_fetch_completed_bars_errors_on_empty_or_bad_bars(monkeypatch):
    monkeypatch.setattr(qsr, "_adapter_get", lambda path, params: {"candles": []})
    with pytest.raises(qsr.MarketDataError) as empty:
        qsr._fetch_completed_bars("SPY")
    assert empty.value.status == 404
    assert "no usable bars" in empty.value.reason

    monkeypatch.setattr(qsr, "_adapter_get", lambda path, params: {"candles": "bad"})
    with pytest.raises(qsr.MarketDataError):
        qsr._fetch_completed_bars("SPY")


def test_adapter_get_maps_refusal_and_missing_asset(monkeypatch):
    class _FakeResponse:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body

        def json(self):
            if self._body is None:
                raise ValueError("non-json")
            return self._body

    class _FakeClient:
        status = 403
        body = {"error": "core_process_identity_required"}

        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, path, params=None):
            return _FakeResponse(type(self).status, type(self).body)

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    with pytest.raises(qsr.MarketDataError) as refused:
        qsr._fetch_completed_bars("SPY")
    assert refused.value.status == 503
    assert "refused the Core read" in refused.value.reason

    _FakeClient.status = 404
    _FakeClient.body = {"error": "rates_unavailable"}
    with pytest.raises(qsr.MarketDataError) as missing:
        qsr._fetch_completed_bars("SPY")
    assert missing.value.status == 404
    assert "no bars for this asset" in missing.value.reason

    _FakeClient.status = 200
    _FakeClient.body = None
    with pytest.raises(qsr.MarketDataError) as non_json:
        qsr._fetch_completed_bars("SPY")
    assert "non-JSON" in non_json.value.reason


def test_turtle_rule_breaks_out_and_exits(paper_env):
    rules = qsr._paper_rules()
    signals = rules.turtle_signals(_turtle_bars(), 3)
    assert [s["side"] for s in signals] == ["long", "long", "flat"]
    assert "breakout" in signals[0]["reason"]
    assert "hold_long" in signals[1]["reason"]
    assert "exit_10bar_opposite_extreme" in signals[2]["reason"]
    assert signals[2]["bar_time"] == rules.iso_utc(_BASE_TIME + 62 * _DAY)


def test_turtle_rule_short_breakout_and_exit(paper_env):
    rules = qsr._paper_rules()
    signals = rules.turtle_signals(_short_turtle_bars(), 3)
    assert [s["side"] for s in signals] == ["short", "short", "flat"]
    assert "short" in signals[0]["reason"] and "breakout" in signals[0]["reason"]
    assert "exit_10bar_opposite_extreme" in signals[2]["reason"]


def test_tsmom_rule_long_short_flat(paper_env):
    rules = qsr._paper_rules()
    up = rules.tsmom_signals(_trend_bars(260, start=100.0, step=1.0), 2)
    assert [s["side"] for s in up] == ["long", "long"]
    assert all("tsmom_12m_return=+" in s["reason"] for s in up)

    down = rules.tsmom_signals(_trend_bars(260, start=500.0, step=-1.0), 2)
    assert [s["side"] for s in down] == ["short", "short"]
    assert all("tsmom_12m_return=-" in s["reason"] for s in down)

    flat = rules.tsmom_signals(_flat_bars(260), 2)
    assert [s["side"] for s in flat] == ["flat", "flat"]
    assert all("tsmom_12m_return=+0.0000%" in s["reason"] for s in flat)


def test_century_trend_rule_signs(paper_env):
    rules = qsr._paper_rules()
    up = rules.century_trend_signals(_trend_bars(260, start=100.0, step=1.0), 2)
    assert [s["side"] for s in up] == ["long", "long"]
    assert all("mean=+1.00" in s["reason"] for s in up)

    down = rules.century_trend_signals(_trend_bars(260, start=500.0, step=-1.0), 2)
    assert [s["side"] for s in down] == ["short", "short"]
    assert all("mean=-1.00" in s["reason"] for s in down)

    closes = [100.0] * 8 + [200.0] * 251 + [150.0]
    mixed = [{"time": _BASE_TIME + i * _DAY, "open": c, "high": c, "low": c, "close": c}
             for i, c in enumerate(closes)]
    signals = rules.century_trend_signals(mixed, 1)
    assert signals[-1]["side"] == "short"
    assert signals[-1]["reason"] == "century_trend_signs_1m=-1,3m=-1,12m=+1,mean=-0.33"


def test_route_is_loopback_only(paper_env, audit):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as blocked:
        server._require_loopback(SimpleNamespace(client=SimpleNamespace(host="10.0.0.5")))
    assert blocked.value.status_code == 403
    # The middleware allows a local client address.
    client = TestClient(server.app, raise_server_exceptions=False)
    assert is_loopback_host("127.0.0.1") is True
    assert not paper_env.exists()
