"""Evaluation jobs: lifecycle, persistence and cancellation semantics."""

from __future__ import annotations

import hashlib
import json
import time

import pytest

from modules import evaluation_jobs as jobs


def _bars(count=120, start=1_700_000_000.0):
    rows = []
    price = 100.0
    for index in range(count):
        price += 0.1 if index % 3 else -0.15
        rows.append({"timestamp": start + index * 300.0, "open": price, "high": price + 0.4,
                     "low": price - 0.4, "close": price, "volume": 10.0})
    return rows


def _lean_body(request_id: str) -> dict:
    return {
        "contract_version": jobs.CONTRACT,
        "request_id": request_id,
        "dataset": {"dataset_id": "BTCUSDm:5m:abc", "sha256": "a" * 64},
        "split": {"name": "full", "bars": 120},
        "configuration": {"symbol": "BTCUSDm"},
        "trades": [{"pnl": 1.0}],
        "metrics": {"trades": 1, "net_profit": 1.0},
        "result_sha256": "b" * 64,
    }


def _store(tmp_path, *, post=None):
    store = jobs.EvaluationJobStore(tmp_path / "jobs.sqlite3", max_workers=1)
    store._endpoint = lambda: "http://lean.test"
    if post is not None:
        store._post = post
    return store


def _wait(store, job_id, timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        state = store.status(job_id)["state"]
        if state in jobs.TERMINAL:
            return state
        time.sleep(0.02)
    raise AssertionError("job did not reach a terminal state")


def test_completed_job_persists_result_and_digest(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (200, _lean_body(payload["request_id"]), None))
    job = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars(), split="full")
    assert job["state"] == jobs.CREATED
    assert _wait(store, job["job_id"]) == jobs.COMPLETED
    results = store.results(job["job_id"])
    assert results["result_sha256"] == "b" * 64
    assert results["dataset_sha256"] == job["dataset_sha256"]
    assert results["result"]["metrics"]["trades"] == 1


def test_result_survives_repository_restart(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (200, _lean_body(payload["request_id"]), None))
    job = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    _wait(store, job["job_id"])
    reopened = jobs.EvaluationJobStore(tmp_path / "jobs.sqlite3")
    restored = reopened.results(job["job_id"])
    assert restored["result_sha256"] == store.results(job["job_id"])["result_sha256"]


def test_lean_unavailable_fails_the_job_without_inventing_a_result(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (0, None, "lean_evaluation_unavailable"))
    job = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    assert _wait(store, job["job_id"]) == jobs.FAILED
    assert "lean_evaluation_unavailable" in store.status(job["job_id"])["error"]
    with pytest.raises(jobs.JobNotComplete):
        store.results(job["job_id"])


def test_rejected_dataset_fails_with_the_reason(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (
        422, {"detail": {"code": "dataset_rejected", "reasons": ["gap:4"]}}, None))
    job = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    assert _wait(store, job["job_id"]) == jobs.FAILED
    assert "dataset_rejected" in store.status(job["job_id"])["error"]


def test_cancelled_job_drops_a_late_result(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (200, _lean_body(payload["request_id"]), None))
    store._post = lambda endpoint, payload: (time.sleep(0.2), (200, _lean_body(payload["request_id"]), None))[1]
    job = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    cancelled = store.cancel(job["job_id"])
    assert cancelled["state"] == jobs.CANCELLED
    time.sleep(0.5)
    assert store.status(job["job_id"])["state"] == jobs.CANCELLED


def test_out_of_order_candles_are_refused(tmp_path):
    store = _store(tmp_path)
    bars = _bars(10)
    bars[5]["timestamp"] = bars[4]["timestamp"]
    with pytest.raises(jobs.JobRejected):
        store.submit(symbol="BTCUSDm", timeframe="5m", candles=bars)


def test_bar_limit_is_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "MAX_BARS", 20)
    store = _store(tmp_path)
    with pytest.raises(jobs.JobRejected):
        store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars(40))


def test_dataset_is_stored_once_with_its_digest(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (200, _lean_body(payload["request_id"]), None))
    first = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    second = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    assert first["dataset_sha256"] == second["dataset_sha256"]
    stored = store.dataset(first["dataset_sha256"])
    assert stored["bars"] == 120
    assert store.payload(first["dataset_sha256"])[0][0] == _bars()[0]["timestamp"]


def test_lifecycle_events_are_recorded(tmp_path):
    store = _store(tmp_path, post=lambda endpoint, payload: (200, _lean_body(payload["request_id"]), None))
    job = store.submit(symbol="BTCUSDm", timeframe="5m", candles=_bars())
    _wait(store, job["job_id"])
    transitions = [(event["from_state"], event["to_state"]) for event in store.events(job["job_id"])]
    assert ("created", "validating_dataset") in transitions
    assert ("running", "completed") in transitions


def test_unknown_job_is_reported(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(jobs.JobNotFound):
        store.status("eval-missing")
