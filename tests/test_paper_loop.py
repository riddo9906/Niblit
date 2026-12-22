from __future__ import annotations

import hashlib
import json
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import market_api, paper_loop
from modules.paper_loop import PaperLoopError, PaperRunLedger, run_paper


def _bars(count=500, symbol="EURUSDm", timeframe="5m"):
    rows = []
    price = 1.1000
    for index in range(count):
        price += 0.0002 if index % 7 else -0.00015
        rows.append({
            "timestamp": 1_700_000_000.0 + index * 300.0,
            "open": price,
            "high": price + 0.0004,
            "low": price - 0.0004,
            "close": price,
            "volume": 12.0,
        })
    return rows


def _bars_response():
    return {"status": "available", "source": "mt5:closed_bars_only", "detail": "",
            "bars": _bars(), "timeframe": "5m"}


def _canonical_bars(rows):
    return [[float(row["timestamp"]), float(row["open"]), float(row["high"]),
             float(row["low"]), float(row["close"]), float(row.get("volume") or 0.0)]
            for row in rows]


def _dataset_digest(rows):
    encoded = json.dumps(_canonical_bars(rows), separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _result_digest(result):
    fields = ("dataset", "split", "configuration", "trades", "metrics", "algorithm_versions")
    encoded = json.dumps({key: result.get(key) for key in fields}, sort_keys=True,
                         separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _evaluation_record(*, bars=None, symbol="EURUSDm", timeframe="5m", split="holdout",
                       dataset_sha_override=None, parent_sha_override=None,
                       result_sha_override=None):
    rows = bars or _bars()
    dataset_sha = dataset_sha_override or _dataset_digest(rows)
    result = {
        "contract_version": "niblit.lean-evaluation/1",
        "symbol": symbol,
        "timeframe": timeframe,
        "parent_dataset": {"sha256": parent_sha_override or dataset_sha,
                           "bars": len(rows), "start_timestamp": rows[0]["timestamp"],
                           "end_timestamp": rows[-1]["timestamp"]},
        "dataset": {"sha256": "a" * 64, "bars": len(rows) // 5,
                    "dataset_id": f"{symbol}:{timeframe}:{dataset_sha[:16]}:{split}"},
        "split": {"name": split, "bars": len(rows) // 5},
        "configuration": {"symbol": symbol, "timeframe": timeframe, "parameters": {}},
        "trades": [],
        "metrics": {"net_pnl": 0.0, "trade_count": 0},
        "algorithm_versions": {"backtest": "test-1"},
    }
    result_sha = result_sha_override or _result_digest(result)
    return {
        "job_id": "eval-test-1",
        "state": "completed",
        "dataset_sha256": dataset_sha,
        "result_sha256": result_sha,
        "result": result,
        "created_at": 1.0,
        "finished_at": 2.0,
        "job_symbol": symbol,
        "job_timeframe": timeframe,
        "job_split": split,
    }


def _quote(bid=1.10000, ask=1.10012, *, fresh=True, age=0.0, side_symbol="EURUSDm"):
    return {"symbol": side_symbol, "bid": bid, "ask": ask,
            "source": "test.tick", "observed_at": time.time() - age,
            "tick_timestamp": time.time(), "fresh": fresh, "age_seconds": age,
            "freshness_basis": "test tick advance"}


def _sim_success(*, key="paper-test-key-001", side="long", volume=0.02, bid=1.10000, ask=1.10012):
    fill = ask if side == "long" else bid
    exit_price = bid if side == "long" else ask
    pnl = (exit_price - fill) * 100000.0 * volume if side == "long" else (fill - exit_price) * 100000.0 * volume
    return {
        "environment": "niblit-local-simulation",
        "simulated": True,
        "steps": ["observation", "risk_permitted", "authorization_consumed_on_submission",
                  "simulated_acknowledgement", "market_update", "closed_by_operator", "reconciled"],
        "permit": {"permitted": True, "permit_id": "permit-test-1"},
        "duplicate": False,
        "order": {"order_id": "sim-order-1", "position_id": "sim-pos-1", "status": "closed",
                  "idempotency_key": key, "fills": [{"price": fill, "volume": volume,
                                                        "slippage_points": 0.0}]},
        "closed": [{"exit_price": exit_price, "close_reason": "simulated_manual",
                     "realized_pnl": pnl}],
        "reconcile": {"matched": True, "discrepancies": []},
        "account": {"starting_balance": 10000.0, "balance": 10000.0 + pnl,
                    "equity": 10000.0 + pnl, "realized_pnl": pnl},
    }


def _sim_rejected():
    return {
        "environment": "niblit-local-simulation",
        "simulated": True,
        "steps": ["observation", "risk_rejected"],
        "permit": {"permitted": False, "permit_id": None,
                   "reasons": ["spread 12.0 points exceeds maximum 5.0"]},
        "order": None,
        "closed": None,
        "reconcile": {"matched": True, "discrepancies": []},
        "account": {"starting_balance": 10000.0, "balance": 10000.0,
                    "equity": 10000.0, "realized_pnl": 0.0},
        "detail": "Pre-trade risk refused the scenario; no simulated order was created.",
    }


def _base_kwargs(ledger, **overrides):
    kwargs = {
        "symbol": "EURUSDm", "timeframe": "5m", "side": "long", "volume": 0.02,
        "stop_loss": 1.0950, "take_profit": 1.1100,
        "idempotency_key": "paper-test-key-001", "bar_count": 500,
        "split": "holdout", "parameters": {},
        "ledger": ledger,
        "bars_fetcher": lambda symbol, timeframe, count: _bars_response(),
        "evaluation_runner": lambda bars, **kwargs: _evaluation_record(bars=bars, **{
            key: kwargs.get(key) for key in ("symbol", "timeframe", "split") if key in kwargs}),
        "quote_provider": lambda symbol: _quote(),
        "cloud_runner": lambda payload: _sim_success(
            key=payload["idempotency_key"], side=payload["side"],
            volume=payload["volume"], bid=payload["entry_bid"], ask=payload["entry_ask"]),
    }
    kwargs.update(overrides)
    return kwargs


def test_normal_fill_records_complete_proof_and_closes(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    result = run_paper(**_base_kwargs(ledger))

    assert result["status"] == "completed"
    assert result["duplicate"] is False
    assert result["live"] is False
    assert result["run_id"].startswith("paper-")
    assert result["evaluation"]["dataset_sha256"] == _dataset_digest(_bars())
    assert result["evaluation"]["result_sha256"]
    assert result["simulation"]["permit"]["permitted"] is True
    assert result["result"]["permitted"] is True
    assert result["result"]["order_id"] == "sim-order-1"
    assert result["result"]["position_id"] == "sim-pos-1"
    assert result["result"]["fill_price"] == 1.10012
    assert result["result"]["exit_price"] == 1.10000
    assert result["result"]["realized_pnl"] == pytest.approx(-0.24)
    assert result["result"]["reconcile_matched"] is True
    assert result["result"]["drawdown"] == pytest.approx(0.24 / 10000.0)
    assert result["expected_vs_actual"]["expected_entry_price"] == 1.10012
    assert result["expected_vs_actual"]["actual_fill_price"] == 1.10012
    assert result["expected_vs_actual"]["exit_difference"] == pytest.approx(0.0)
    assert result["ledger"]["seq"] == 1
    assert ledger.verify_chain()["ok"] is True

    again = ledger.get(result["run_id"])
    assert again is not None
    assert again["payload"]["status"] == "completed"
    assert again["payload"]["simulation"]["closed"][0]["exit_price"] == 1.10000


def test_risk_rejection_stores_refused_run_with_zero_orders_and_positions(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    result = run_paper(**_base_kwargs(ledger, cloud_runner=lambda payload: _sim_rejected()))

    assert result["status"] == "risk_rejected"
    assert result["result"]["permitted"] is False
    assert result["result"]["order_id"] is None
    assert result["result"]["position_id"] is None
    assert result["simulation"]["order"] is None
    assert result["simulation"]["closed"] is None
    assert result["result"]["permit_reasons"] == ["spread 12.0 points exceeds maximum 5.0"]
    stored = ledger.get(result["run_id"])["payload"]
    assert stored["status"] == "risk_rejected"
    assert stored["simulation"]["order"] is None
    assert ledger.verify_chain()["ok"] is True


@pytest.mark.parametrize("mutation,code", [
    ({"parent_sha_override": "f" * 64}, "dataset_hash_mismatch"),
    ({"result_sha_override": "b" * 64}, "result_hash_mismatch"),
])
def test_hash_mismatch_is_refused_and_recorded(tmp_path, mutation, code):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    calls = {"cloud": 0}
    def cloud(payload):
        calls["cloud"] += 1
        return _sim_success()

    def evaluation(bars, **kwargs):
        return _evaluation_record(bars=bars, **mutation)

    with pytest.raises(PaperLoopError) as raised:
        run_paper(**_base_kwargs(ledger, evaluation_runner=evaluation, cloud_runner=cloud))
    assert raised.value.code == code
    assert raised.value.status_code == 409
    assert calls["cloud"] == 0
    assert raised.value.run_id
    stored = ledger.get(raised.value.run_id)["payload"]
    assert stored["status"] == "refused"
    assert stored["error"]["code"] == code
    assert ledger.verify_chain()["ok"] is True


def test_stale_quote_is_refused_before_simulation(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    calls = {"cloud": 0}
    def cloud(payload):
        calls["cloud"] += 1
        return _sim_success()

    with pytest.raises(PaperLoopError) as raised:
        run_paper(**_base_kwargs(ledger, quote_provider=lambda symbol: _quote(fresh=False),
                                 cloud_runner=cloud))
    assert raised.value.code == "stale_quote"
    assert calls["cloud"] == 0
    stored = ledger.get(raised.value.run_id)["payload"]
    assert stored["status"] == "refused"
    assert stored["error"]["code"] == "stale_quote"


def test_old_quote_is_refused(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    with pytest.raises(PaperLoopError) as raised:
        run_paper(**_base_kwargs(ledger, quote_provider=lambda symbol: _quote(age=6.0)))
    assert raised.value.code == "stale_quote"


def test_duplicate_key_returns_same_run_without_second_cloud_call(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    calls = {"cloud": 0}
    def cloud(payload):
        calls["cloud"] += 1
        return _sim_success(key=payload["idempotency_key"])

    first = run_paper(**_base_kwargs(ledger, cloud_runner=cloud))
    second = run_paper(**_base_kwargs(ledger, cloud_runner=cloud))

    assert first["run_id"] == second["run_id"]
    assert second["duplicate"] is True
    assert second["status"] == first["status"]
    assert second["ledger"]["seq"] == 1
    assert calls["cloud"] == 1
    assert ledger.verify_chain()["entries"] == 1


def test_same_key_different_request_is_refused(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    first = run_paper(**_base_kwargs(ledger))
    with pytest.raises(PaperLoopError) as raised:
        run_paper(**_base_kwargs(ledger, side="short"))
    assert raised.value.code == "idempotency_conflict"
    assert ledger.verify_chain()["entries"] == 1
    assert ledger.get(first["run_id"]) is not None


def test_proof_survives_restart_and_hash_chain_detects_tampering(tmp_path):
    path = tmp_path / "paper_runs.sqlite3"
    first = run_paper(**_base_kwargs(PaperRunLedger(path)))
    reopened = PaperRunLedger(path)
    assert reopened.get(first["run_id"])["payload"]["status"] == "completed"
    assert reopened.verify_chain()["ok"] is True

    with sqlite3.connect(path) as connection:
        connection.execute(
            "UPDATE paper_runs SET payload=? WHERE run_id=?",
            (json.dumps({**reopened.get(first["run_id"])["payload"], "status": "tampered"}),
             first["run_id"]),
        )
    verified = PaperRunLedger(path).verify_chain()
    assert verified["ok"] is False
    assert verified["broken_at"] == 1


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("NIBLIT_CONTROL_READ_ONLY", raising=False)
    monkeypatch.delenv("NIBLIT_PAPER_LOOP_LEDGER", raising=False)
    app = FastAPI()
    app.include_router(market_api.router)
    return TestClient(app, base_url="http://127.0.0.1:5000")


def test_route_runs_and_reads_back_persisted_record(client, monkeypatch):
    monkeypatch.setattr(paper_loop, "default_bars_fetcher",
                        lambda symbol, timeframe, count: _bars_response())
    monkeypatch.setattr(paper_loop, "default_evaluation_runner",
                        lambda bars, **kwargs: _evaluation_record(bars=bars, **{
                            key: kwargs.get(key) for key in ("symbol", "timeframe", "split") if key in kwargs}))
    monkeypatch.setattr(paper_loop, "default_quote_provider", lambda symbol: _quote())
    monkeypatch.setattr(paper_loop, "default_cloud_runner",
                        lambda payload: _sim_success(key=payload["idempotency_key"],
                                                     side=payload["side"], volume=payload["volume"],
                                                     bid=payload["entry_bid"], ask=payload["entry_ask"]))
    body = {"symbol": "EURUSDm", "timeframe": "5m", "side": "long", "volume": 0.02,
            "stop_loss": 1.0950, "take_profit": 1.1100,
            "idempotency_key": "route-paper-key-001", "bar_count": 500, "split": "holdout"}
    response = client.post("/market/paper/run", json=body)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "completed"
    assert payload["result"]["order_id"] == "sim-order-1"

    fetched = client.get(f"/market/paper/runs/{payload['run_id']}")
    assert fetched.status_code == 200
    stored = fetched.json()
    assert stored["run_id"] == payload["run_id"]
    assert stored["status"] == "completed"
    assert stored["evaluation"]["dataset_sha256"] == payload["evaluation"]["dataset_sha256"]

    replay = client.post("/market/paper/run", json=body)
    assert replay.status_code == 200
    assert replay.json()["run_id"] == payload["run_id"]
    assert replay.json()["duplicate"] is True

    listed = client.get("/market/paper/runs")
    assert listed.status_code == 200
    summary = listed.json()
    assert summary["ledger"]["ok"] is True
    assert summary["ledger"]["entries"] == 1
    assert summary["runs"][0]["run_id"] == payload["run_id"]
    assert summary["runs"][0]["operation"] == "run"
    assert summary["runs"][0]["status"] == "completed"


def test_route_refuses_live_flag_and_wrong_symbol_or_volume(client):
    base = {"symbol": "EURUSDm", "timeframe": "5m", "side": "long", "volume": 0.02,
            "stop_loss": 1.0950, "take_profit": 1.1100,
            "idempotency_key": "route-paper-key-002"}
    assert client.post("/market/paper/run", json={**base, "live": True}).status_code == 422
    assert client.post("/market/paper/run", json={**base, "symbol": "XAUUSDm"}).status_code == 422
    assert client.post("/market/paper/run", json={**base, "volume": 0.50}).status_code == 422
    assert client.get("/market/paper/runs/missing-run").status_code == 404


# ── held position lifecycle (slice 3) ───────────────────────────────────────

from modules.paper_loop import close_paper, mark_paper, open_paper


def _enter_response(*, key="paper-open-key-001", side="long", volume=0.02,
                    bid=1.10000, ask=1.10012):
    fill = ask if side == "long" else bid
    return {
        "environment": "niblit-local-simulation", "simulated": True,
        "steps": ["observation", "risk_permitted", "authorization_consumed_on_submission",
                  "simulated_acknowledgement", "position_opened"],
        "permit": {"permitted": True, "permit_id": "permit-open-1"},
        "duplicate": False,
        "order": {"order_id": "sim-order-9", "position_id": "sim-pos-9", "status": "filled",
                  "idempotency_key": key,
                  "fills": [{"price": fill, "volume": volume, "slippage_points": 0.0}]},
        "position": {
            "position_id": "sim-pos-9", "order_id": "sim-order-9", "symbol": "EURUSDm",
            "side": side, "volume": volume, "entry_price": fill, "stop_loss": 1.0950,
            "take_profit": 1.1100, "status": "open", "opened_at": 100.0,
            "last_mark": fill, "unrealized_pnl": 0.0, "marks": 0,
            "exit_price": None, "closed_at": None, "close_reason": "",
            "realized_pnl": None, "gross_pnl": None, "commission_cost": 0.0,
            "financing_cost": 0.0, "costs_status": "incomplete",
            "costs_missing": ["commission_per_lot"],
        },
        "account": {"starting_balance": 10000.0, "balance": 10000.0, "equity": 10000.0,
                    "unrealized_pnl": 0.0, "open_positions": 1, "risk_day": "2026-12-22",
                    "day_start_equity": 10000.0, "peak_equity": 10000.0},
        "reconcile": {"matched": True, "discrepancies": []},
    }


def _enter_rejected():
    return {
        "environment": "niblit-local-simulation", "simulated": True,
        "steps": ["observation", "risk_rejected"],
        "permit": {"permitted": False, "permit_id": None,
                   "reasons": ["instrument_position_count: open=1 limit=1"]},
        "duplicate": False, "order": None, "position": None,
        "account": {"starting_balance": 10000.0, "balance": 10000.0, "equity": 10000.0,
                    "unrealized_pnl": 0.0, "open_positions": 1, "risk_day": "2026-12-22",
                    "day_start_equity": 10000.0, "peak_equity": 10000.0},
        "reconcile": {"matched": True, "discrepancies": []},
    }


def _mark_response(*, status="open", bid=1.10005, ask=1.10012, side="long", volume=0.02,
                   entry=1.10012, exit_price=None, close_reason="", realized_pnl=None,
                   closed_now=False, marks=1):
    unrealized = 0.0 if status == "closed" else (bid - entry) * volume * 100000.0
    position = {
        "position_id": "sim-pos-9", "order_id": "sim-order-9", "symbol": "EURUSDm",
        "side": side, "volume": volume, "entry_price": entry, "stop_loss": 1.0950,
        "take_profit": 1.1100, "status": status, "opened_at": 100.0,
        "last_mark": exit_price if exit_price is not None else bid,
        "unrealized_pnl": unrealized, "marks": marks,
        "exit_price": exit_price, "closed_at": 200.0 if status == "closed" else None,
        "close_reason": close_reason, "realized_pnl": realized_pnl, "gross_pnl": realized_pnl,
        "commission_cost": 0.0, "financing_cost": 0.0, "costs_status": "incomplete",
        "costs_missing": ["commission_per_lot"],
    }
    balance = 10000.0 + (realized_pnl or 0.0)
    return {
        "environment": "niblit-local-simulation", "simulated": True,
        "quote": {"symbol": "EURUSDm", "bid": bid, "ask": ask},
        "position": position, "closed_now": closed_now,
        "reconcile": {"matched": True, "discrepancies": []},
        "account": {"starting_balance": 10000.0, "balance": balance, "equity": balance,
                    "realized_pnl": realized_pnl or 0.0, "unrealized_pnl": unrealized,
                    "open_positions": 0 if status == "closed" else 1,
                    "risk_day": "2026-12-22", "day_start_equity": 10000.0,
                    "peak_equity": 10000.0},
    }


def _close_response(*, exit_price=1.10005, realized_pnl=-0.14):
    balance = 10000.0 + realized_pnl
    return {
        "environment": "niblit-local-simulation", "simulated": True,
        "position": {
            "position_id": "sim-pos-9", "order_id": "sim-order-9", "symbol": "EURUSDm",
            "side": "long", "volume": 0.02, "entry_price": 1.10012, "stop_loss": 1.0950,
            "take_profit": 1.1100, "status": "closed", "opened_at": 100.0,
            "last_mark": exit_price, "unrealized_pnl": 0.0, "marks": 1,
            "exit_price": exit_price, "closed_at": 300.0, "close_reason": "operator_close",
            "realized_pnl": realized_pnl, "gross_pnl": realized_pnl,
            "commission_cost": 0.0, "financing_cost": 0.0, "costs_status": "incomplete",
            "costs_missing": ["commission_per_lot"],
        },
        "account": {"starting_balance": 10000.0, "balance": balance, "equity": balance,
                    "realized_pnl": realized_pnl, "unrealized_pnl": 0.0,
                    "open_positions": 0, "risk_day": "2026-12-22",
                    "day_start_equity": 10000.0, "peak_equity": 10000.0},
        "reconcile": {"matched": True, "discrepancies": []},
    }


def _open_kwargs(ledger, **overrides):
    kwargs = {
        "symbol": "EURUSDm", "timeframe": "5m", "side": "long", "volume": 0.02,
        "stop_loss": 1.0950, "take_profit": 1.1100,
        "idempotency_key": "paper-open-key-001", "bar_count": 500,
        "split": "holdout", "parameters": {},
        "ledger": ledger,
        "bars_fetcher": lambda symbol, timeframe, count: _bars_response(),
        "evaluation_runner": lambda bars, **kwargs: _evaluation_record(bars=bars, **{
            key: kwargs.get(key) for key in ("symbol", "timeframe", "split") if key in kwargs}),
        "quote_provider": lambda symbol: _quote(),
        "cloud_caller": lambda path, payload: _enter_response(
            key=payload["idempotency_key"], side=payload["side"],
            volume=payload["volume"], bid=payload["bid"], ask=payload["ask"]),
    }
    kwargs.update(overrides)
    return kwargs


def test_open_records_held_position(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    result = open_paper(**_open_kwargs(ledger))

    assert result["status"] == "open"
    assert result["operation"] == "open"
    assert result["live"] is False
    assert result["duplicate"] is False
    assert result["result"]["permitted"] is True
    assert result["result"]["position_id"] == "sim-pos-9"
    assert result["result"]["order_id"] == "sim-order-9"
    assert result["result"]["fill_price"] == 1.10012
    assert result["result"]["position_status"] == "open"
    assert result["result"]["reconcile_matched"] is True
    assert result["expected_vs_actual"]["expected_entry_price"] == 1.10012
    assert result["expected_vs_actual"]["entry_difference"] == pytest.approx(0.0)
    assert result["ledger"]["seq"] == 1
    assert ledger.verify_chain()["ok"] is True


def test_second_open_while_position_open_is_risk_rejected(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    first = open_paper(**_open_kwargs(ledger))
    second = open_paper(**_open_kwargs(
        ledger, idempotency_key="paper-open-key-002",
        cloud_caller=lambda path, payload: _enter_rejected()))

    assert second["status"] == "risk_rejected"
    assert second["result"]["permitted"] is False
    assert second["result"]["order_id"] is None
    assert second["result"]["position_id"] is None
    assert second["result"]["permit_reasons"] == ["instrument_position_count: open=1 limit=1"]
    assert ledger.verify_chain()["entries"] == 2
    assert ledger.get(first["run_id"])["payload"]["status"] == "open"


def test_mark_stays_open_then_closes_on_stop_loss(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    opened = open_paper(**_open_kwargs(ledger))
    position_id = opened["result"]["position_id"]

    open_step = mark_paper(
        position_id, "paper-mark-key-001", ledger=ledger,
        quote_provider=lambda symbol: _quote(bid=1.10005, ask=1.10012),
        cloud_caller=lambda path, payload: _mark_response(status="open", bid=1.10005))
    assert open_step["status"] == "open"
    assert open_step["operation"] == "mark"
    assert open_step["result"]["position_status"] == "open"
    assert open_step["result"]["last_mark"] == 1.10005
    assert open_step["result"]["closed_now"] is False
    assert open_step["expected_vs_actual"]["expected_exit_price"] == 1.10005
    assert open_step["expected_vs_actual"]["exit_difference"] is None

    stop_step = mark_paper(
        position_id, "paper-mark-key-002", ledger=ledger,
        quote_provider=lambda symbol: _quote(bid=1.09490, ask=1.09500),
        cloud_caller=lambda path, payload: _mark_response(
            status="closed", bid=1.09490, exit_price=1.0950,
            close_reason="simulated_stop_loss", realized_pnl=-10.24, closed_now=True, marks=2))
    assert stop_step["status"] == "closed"
    assert stop_step["result"]["closed_now"] is True
    assert stop_step["result"]["close_reason"] == "simulated_stop_loss"
    assert stop_step["result"]["exit_price"] == 1.0950
    assert stop_step["result"]["realized_pnl"] == pytest.approx(-10.24)
    assert stop_step["expected_vs_actual"]["expected_exit_price"] == 1.09490
    assert stop_step["expected_vs_actual"]["exit_difference"] == pytest.approx(0.00010)
    assert stop_step["result"]["account"]["open_positions"] == 0
    assert ledger.verify_chain()["ok"] is True


def test_manual_close_records_closed_position(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    opened = open_paper(**_open_kwargs(ledger))
    position_id = opened["result"]["position_id"]
    closed = close_paper(
        position_id, "paper-close-key-001", ledger=ledger,
        cloud_caller=lambda path, payload: _close_response())

    assert closed["status"] == "closed"
    assert closed["operation"] == "close"
    assert closed["result"]["closed_now"] is True
    assert closed["result"]["close_reason"] == "operator_close"
    assert closed["result"]["exit_price"] == 1.10005
    assert closed["result"]["realized_pnl"] == pytest.approx(-0.14)
    assert closed["result"]["reconcile_matched"] is True
    assert ledger.verify_chain()["entries"] == 2
    assert ledger.verify_chain()["ok"] is True


def test_mark_idempotency_replay_and_conflict(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    opened = open_paper(**_open_kwargs(ledger))
    position_id = opened["result"]["position_id"]
    calls = {"cloud": 0}

    def cloud(path, payload):
        calls["cloud"] += 1
        return _mark_response(status="open")

    first = mark_paper(position_id, "paper-mark-key-003", ledger=ledger,
                       quote_provider=lambda symbol: _quote(bid=1.10005, ask=1.10012),
                       cloud_caller=cloud)
    replay = mark_paper(position_id, "paper-mark-key-003", ledger=ledger,
                        quote_provider=lambda symbol: _quote(bid=1.10005, ask=1.10012),
                        cloud_caller=cloud)
    assert replay["run_id"] == first["run_id"]
    assert replay["duplicate"] is True
    assert calls["cloud"] == 1

    with pytest.raises(PaperLoopError) as raised:
        mark_paper("sim-pos-other", "paper-mark-key-003", ledger=ledger,
                   quote_provider=lambda symbol: _quote(), cloud_caller=cloud)
    assert raised.value.code == "idempotency_conflict"
    assert ledger.verify_chain()["ok"] is True


def test_mark_cloud_refusal_is_recorded(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    opened = open_paper(**_open_kwargs(ledger))
    position_id = opened["result"]["position_id"]

    def cloud(path, payload):
        raise PaperLoopError("cloud_refused", "position_not_open:sim-pos-9", 409)

    with pytest.raises(PaperLoopError) as raised:
        mark_paper(position_id, "paper-mark-key-004", ledger=ledger,
                   quote_provider=lambda symbol: _quote(), cloud_caller=cloud)
    assert raised.value.code == "cloud_refused"
    assert raised.value.status_code == 409
    stored = ledger.get(raised.value.run_id)["payload"]
    assert stored["status"] == "refused"
    assert stored["operation"] == "mark"
    assert stored["error"]["detail"] == "position_not_open:sim-pos-9"
    assert ledger.verify_chain()["ok"] is True


def test_stale_quote_is_refused_before_mark_call(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    opened = open_paper(**_open_kwargs(ledger))
    position_id = opened["result"]["position_id"]
    calls = {"cloud": 0}

    def cloud(path, payload):
        calls["cloud"] += 1
        return _mark_response(status="open")

    with pytest.raises(PaperLoopError) as raised:
        mark_paper(position_id, "paper-mark-key-005", ledger=ledger,
                   quote_provider=lambda symbol: _quote(fresh=False), cloud_caller=cloud)
    assert raised.value.code == "stale_quote"
    assert calls["cloud"] == 0
    assert ledger.verify_chain()["ok"] is True


def test_routes_open_mark_and_close_held_position(client, monkeypatch):
    monkeypatch.setattr(paper_loop, "default_bars_fetcher",
                        lambda symbol, timeframe, count: _bars_response())
    monkeypatch.setattr(paper_loop, "default_evaluation_runner",
                        lambda bars, **kwargs: _evaluation_record(bars=bars, **{
                            key: kwargs.get(key) for key in ("symbol", "timeframe", "split")
                            if key in kwargs}))
    monkeypatch.setattr(paper_loop, "default_quote_provider", lambda symbol: _quote())
    state = {"mark": 0}

    def cloud(path, payload):
        if path == "/trading/sim/enter":
            return _enter_response(key=payload["idempotency_key"])
        if path == "/trading/sim/mark":
            state["mark"] += 1
            if state["mark"] == 1:
                return _mark_response(status="open")
            return _mark_response(status="closed", exit_price=1.0950,
                                  close_reason="simulated_stop_loss", realized_pnl=-10.24,
                                  closed_now=True, marks=2)
        if path == "/trading/sim/close":
            return _close_response()
        raise AssertionError(path)

    monkeypatch.setattr(paper_loop, "default_cloud_call", cloud)
    body = {"symbol": "EURUSDm", "timeframe": "5m", "side": "long", "volume": 0.02,
            "stop_loss": 1.0950, "take_profit": 1.1100,
            "idempotency_key": "route-open-key-001", "bar_count": 500, "split": "holdout"}
    opened = client.post("/market/paper/open", json=body)
    assert opened.status_code == 200, opened.text
    payload = opened.json()
    assert payload["status"] == "open"
    position_id = payload["result"]["position_id"]

    replay = client.post("/market/paper/open", json=body)
    assert replay.status_code == 200
    assert replay.json()["duplicate"] is True
    assert replay.json()["run_id"] == payload["run_id"]

    mark = client.post(f"/market/paper/positions/{position_id}/mark",
                       json={"idempotency_key": "route-mark-key-001"})
    assert mark.status_code == 200, mark.text
    assert mark.json()["status"] == "open"

    closed = client.post(f"/market/paper/positions/{position_id}/mark",
                         json={"idempotency_key": "route-mark-key-002"})
    assert closed.status_code == 200, closed.text
    assert closed.json()["status"] == "closed"
    assert closed.json()["result"]["close_reason"] == "simulated_stop_loss"

    read_back = client.get(f"/market/paper/runs/{closed.json()['run_id']}")
    assert read_back.status_code == 200
    assert read_back.json()["result"]["realized_pnl"] == pytest.approx(-10.24)
    assert client.post("/market/paper/positions/pos/close",
                       json={"idempotency_key": "short"}).status_code == 422


def test_route_refuses_unknown_paper_field_on_open(client):
    body = {"symbol": "EURUSDm", "timeframe": "5m", "side": "long", "volume": 0.02,
            "stop_loss": 1.0950, "take_profit": 1.1100,
            "idempotency_key": "route-open-key-002", "live": True}
    assert client.post("/market/paper/open", json=body).status_code == 422


# ── volatility cap inputs (slice 4) ─────────────────────────────────────────

from modules.paper_loop import atr_price_from_bars, volatility_fields_from_bars


def test_atr_is_the_simple_true_range_average_in_price_units():
    bars = [{"timestamp": 1000.0 + i * 300.0, "open": 1.1000, "high": 1.1004,
             "low": 1.0996, "close": 1.1000, "volume": 1.0} for i in range(20)]
    assert atr_price_from_bars(bars) == pytest.approx(0.0008)

    gap = [
        {"timestamp": 1000.0, "open": 1.1000, "high": 1.1004, "low": 1.0996, "close": 1.1000},
        {"timestamp": 1300.0, "open": 1.1008, "high": 1.1010, "low": 1.1008, "close": 1.1009},
    ]
    assert atr_price_from_bars(gap, period=1) == pytest.approx(0.0010)


def test_atr_refuses_short_or_broken_bars():
    assert atr_price_from_bars([]) is None
    assert atr_price_from_bars([{"high": 1.1, "low": 1.0, "close": 1.05}]) is None
    broken = [{"high": 1.1, "low": 1.0, "close": 1.05},
              {"high": 1.0, "low": 1.1, "close": 1.05}]
    assert atr_price_from_bars(broken, period=1) is None
    nan_bar = [{"high": 1.1, "low": 1.0, "close": 1.05},
               {"high": float("nan"), "low": 1.0, "close": 1.05}]
    assert atr_price_from_bars(nan_bar, period=1) is None


def test_volatility_fields_carry_measure_source_and_last_bar_time():
    bars = _bars()
    fields = volatility_fields_from_bars(bars, "mt5:closed_bars_only")
    assert fields["volatility_atr_price"] == pytest.approx(atr_price_from_bars(bars))
    assert fields["volatility_measure"] == "atr14_5m"
    assert fields["volatility_source"] == "closed_bars:mt5:closed_bars_only"
    assert fields["volatility_observed_at"] == bars[-1]["timestamp"]


def test_run_paper_sends_volatility_inputs_to_cloud_and_records_them(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    captured = {}

    def cloud(payload):
        captured.update(payload)
        return _sim_success(key=payload["idempotency_key"], side=payload["side"],
                            volume=payload["volume"], bid=payload["entry_bid"], ask=payload["entry_ask"])

    result = run_paper(**_base_kwargs(ledger, cloud_runner=cloud))
    expected = volatility_fields_from_bars(_bars(), "mt5:closed_bars_only")
    assert captured["volatility_atr_price"] == pytest.approx(expected["volatility_atr_price"])
    assert captured["volatility_measure"] == "atr14_5m"
    assert captured["volatility_source"] == "closed_bars:mt5:closed_bars_only"
    assert captured["volatility_observed_at"] == expected["volatility_observed_at"]
    assert result["volatility_inputs"]["volatility_atr_price"] == pytest.approx(expected["volatility_atr_price"])
    stored = ledger.get(result["run_id"])["payload"]
    assert stored["volatility_inputs"]["volatility_measure"] == "atr14_5m"


def test_open_paper_sends_volatility_inputs_to_enter(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    captured = {}

    def cloud(path, payload):
        captured["path"] = path
        captured["payload"] = payload
        return _enter_response(key=payload["idempotency_key"], side=payload["side"],
                               volume=payload["volume"], bid=payload["bid"], ask=payload["ask"])

    result = open_paper(**_open_kwargs(ledger, cloud_caller=cloud))
    assert result["status"] == "open"
    assert captured["path"] == "/trading/sim/enter"
    expected = volatility_fields_from_bars(_bars(), "mt5:closed_bars_only")
    payload = captured["payload"]
    assert payload["volatility_atr_price"] == pytest.approx(expected["volatility_atr_price"])
    assert payload["volatility_measure"] == "atr14_5m"
    assert payload["volatility_source"] == "closed_bars:mt5:closed_bars_only"
    assert result["volatility_inputs"]["volatility_atr_price"] == pytest.approx(expected["volatility_atr_price"])


def test_route_quote_returns_live_quote(client, monkeypatch):
    monkeypatch.setattr(paper_loop, "default_quote_provider", lambda symbol: _quote())
    response = client.get("/market/paper/quote")
    assert response.status_code == 200
    body = response.json()
    assert body["symbol"] == "EURUSDm"
    assert body["bid"] == pytest.approx(1.10000)
    assert body["ask"] == pytest.approx(1.10012)
    assert body["fresh"] is True


# ── market desk paper controls (slice 5) ────────────────────────────────────

def test_ledger_recent_lists_newest_first_with_summaries(tmp_path):
    ledger = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    completed = run_paper(**_base_kwargs(ledger))
    opened = open_paper(**_open_kwargs(ledger))
    runs = ledger.recent(10)
    assert [row["seq"] for row in runs] == [2, 1]
    assert runs[0]["run_id"] == opened["run_id"]
    assert runs[0]["operation"] == "open"
    assert runs[0]["status"] == "open"
    assert runs[0]["side"] == "long"
    assert runs[0]["volume"] == pytest.approx(0.02)
    assert runs[0]["position_id"] == opened["result"]["position_id"]
    assert runs[0]["fill_price"] == pytest.approx(opened["result"]["fill_price"])
    assert runs[0]["ledger"]["seq"] == 2
    assert runs[1]["run_id"] == completed["run_id"]
    assert runs[1]["operation"] == "run"
    assert runs[1]["status"] == "completed"
    assert len(ledger.recent(1)) == 1
    assert len(ledger.recent(0)) == 1
