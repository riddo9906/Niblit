from __future__ import annotations

import multiprocessing
import os
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import executor_api as authority


@pytest.fixture()
def authority_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "executor.sqlite3"
    monkeypatch.setenv(authority.DB_ENV, str(path))
    monkeypatch.setenv(authority.SERVICE_TOKEN_ENV, "test-cloud-executor-token-" + "x" * 40)
    monkeypatch.delenv("NIBLIT_CONTROL_API_TOKEN", raising=False)
    return path


def ticket(**changes):
    value = {
        "symbol": "EURUSD",
        "side": "buy",
        "volume": 0.01,
        "price": 1.075,
        "sl": 1.07,
        "tp": 1.08,
        "executing_identity": "cloud-demo-executor:terminal-A:login-fingerprint-A",
    }
    value.update(changes)
    return value


def _consume_worker(approval_id: str, payload: dict):
    try:
        return authority.consume_approval(
            approval_id=approval_id,
            ticket_payload=payload,
            trace_id="trace-concurrent-1",
        )["consumed"]
    except authority.ExecutorAuthorityError as exc:
        return exc.code


def _lease_worker(path: str, queue):
    os.environ[authority.DB_ENV] = path
    try:
        result = authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="worker-B",
            host="test-host", pid=os.getpid(), trace_id="trace-worker-B",
            ttl_seconds=3,
        )
        queue.put(("acquired", result["lease_id"]))
    except authority.ExecutorAuthorityError as exc:
        queue.put((exc.code, exc.detail))


def _lease_holder(path: str, queue, stop_event):
    os.environ[authority.DB_ENV] = path
    result = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="process-A",
        host="test-host", pid=os.getpid(), trace_id="trace-process-A",
        ttl_seconds=3,
    )
    queue.put((result["lease_id"], os.getpid()))
    stop_event.wait(30)


def _lease_acquire_and_exit(path: str, queue):
    os.environ[authority.DB_ENV] = path
    result = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="core-before-restart",
        host="test-host", pid=os.getpid(), trace_id="trace-before-restart",
        ttl_seconds=3,
    )
    queue.put(result["lease_id"])


def test_approval_is_single_use_under_true_concurrency(authority_db):
    issued = authority.issue_approval(
        ticket_payload=ticket(), trace_id="trace-concurrent-1", ttl_seconds=60
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: _consume_worker(issued["approval_id"], ticket()), range(2)
        ))
    assert sorted(str(x) for x in results) == ["True", "already_consumed"]
    db = authority._connect()
    try:
        row = db.execute(
            "SELECT status FROM executor_approvals WHERE approval_hash=?",
            (__import__("hashlib").sha256(issued["approval_id"].encode()).hexdigest(),),
        ).fetchone()
        audit = db.execute(
            "SELECT result,reason,trace_id FROM executor_audit WHERE event_type='approval.consume'"
        ).fetchall()
        assert row["status"] == "consumed"
        assert len(audit) == 2
        assert {item["trace_id"] for item in audit} == {"trace-concurrent-1"}
    finally:
        db.close()


@pytest.mark.parametrize("field,value", [
    ("symbol", "GBPUSD"), ("side", "sell"), ("volume", 0.02),
    ("price", 1.076), ("sl", 1.071), ("tp", 1.081),
    ("executing_identity", "different-terminal"),
])
def test_ticket_change_is_digest_mismatch(authority_db, field, value):
    issued = authority.issue_approval(
        ticket_payload=ticket(), trace_id="trace-mismatch", ttl_seconds=60
    )
    changed = ticket(**{field: value})
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=changed,
            trace_id="trace-mismatch",
        )
    assert error.value.code == "approval_digest_mismatch"


def test_account_switch_invalidates_existing_approval(authority_db):
    approved_identity = "mt5-demo-executor:terminal-A:account-A"
    switched_identity = "mt5-demo-executor:terminal-B:account-B"
    issued = authority.issue_approval(
        ticket_payload=ticket(executing_identity=approved_identity),
        trace_id="trace-account-switch",
        ttl_seconds=60,
    )

    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"],
            ticket_payload=ticket(executing_identity=switched_identity),
            trace_id="trace-account-switch",
        )

    assert error.value.code == "approval_digest_mismatch"
    db = authority._connect()
    try:
        approval_hash = __import__("hashlib").sha256(
            issued["approval_id"].encode("utf-8")
        ).hexdigest()
        row = db.execute(
            "SELECT status FROM executor_approvals WHERE approval_hash=?",
            (approval_hash,),
        ).fetchone()
        receipt = db.execute(
            "SELECT result,reason FROM executor_audit "
            "WHERE event_type='approval.consume' AND trace_id=? ORDER BY event_id DESC LIMIT 1",
            ("trace-account-switch",),
        ).fetchone()
        assert row["status"] == "approved"
        assert tuple(receipt) == ("refused", "approval_digest_mismatch")
    finally:
        db.close()


def test_expired_approval_persists_transition_and_receipt(authority_db):
    issued = authority.issue_approval(
        ticket_payload=ticket(), trace_id="trace-expiry", ttl_seconds=1
    )
    time.sleep(1.1)
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=ticket(),
            trace_id="trace-expiry",
        )
    assert error.value.code == "expired"
    db = authority._connect()
    try:
        digest = __import__("hashlib").sha256(issued["approval_id"].encode()).hexdigest()
        row = db.execute(
            "SELECT status,consumed_at FROM executor_approvals WHERE approval_hash=?",
            (digest,),
        ).fetchone()
        receipt = db.execute(
            "SELECT result,reason,trace_id FROM executor_audit WHERE event_type='approval.expire'"
        ).fetchone()
        assert row["status"] == "expired"
        assert row["consumed_at"] is None
        assert tuple(receipt) == ("refused", "expired", "trace-expiry")
    finally:
        db.close()


def test_lease_conflict_retry_after_and_clean_release(authority_db):
    first = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="worker-A",
        host="test-host", pid=101, trace_id="trace-A", ttl_seconds=30,
    )
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="worker-B",
            host="test-host", pid=102, trace_id="trace-B", ttl_seconds=30,
        )
    assert error.value.code == "lease_conflict"
    assert int(error.value.detail) >= 1
    released = authority.release_lease(
        lease_id=first["lease_id"], owner_identity="worker-A", trace_id="trace-A"
    )
    assert released["released"] is True
    second = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="worker-B",
        host="test-host", pid=102, trace_id="trace-B", ttl_seconds=30,
    )
    assert second["lease_id"] != first["lease_id"]


def test_lease_survives_database_reopen_and_reclaims_after_ttl(authority_db):
    first = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="worker-A",
        host="test-host", pid=101, trace_id="trace-persist", ttl_seconds=3,
    )
    # Closing/reopening the SQLite connection models a Core process restart.
    db = authority._connect()
    db.close()
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="worker-B",
            host="test-host", pid=102, trace_id="trace-blocked", ttl_seconds=3,
        )
    assert error.value.code == "lease_conflict"
    time.sleep(3.1)
    second = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="worker-B",
        host="test-host", pid=102, trace_id="trace-reclaimed", ttl_seconds=3,
    )
    assert second["lease_id"] != first["lease_id"]


def test_lease_rejects_non_allowlisted_mutation(authority_db):
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="live.order.submit", owner_identity="worker",
            host="test-host", pid=1, trace_id="trace-live",
        )
    assert error.value.code == "mutation_not_allowlisted"


def test_api_returns_423_and_retry_after(authority_db):
    app = FastAPI()
    app.include_router(authority.router)
    client = TestClient(app)
    headers = {"Authorization": "Bearer " + os.environ[authority.SERVICE_TOKEN_ENV]}
    first = client.post("/v1/executor/leases/acquire", headers=headers, json={
        "mutation": "demo.order.submit", "owner_identity": "A",
        "host": "test-host", "pid": 1, "trace_id": "trace-http-A", "ttl_seconds": 30,
    })
    assert first.status_code == 200
    second = client.post("/v1/executor/leases/acquire", headers=headers, json={
        "mutation": "demo.order.submit", "owner_identity": "B",
        "host": "test-host", "pid": 2, "trace_id": "trace-http-B", "ttl_seconds": 30,
    })
    assert second.status_code == 423
    assert int(second.headers["Retry-After"]) >= 1
    assert second.json()["detail"]["code"] == "lease_conflict"


def test_core_executor_authority_has_no_broker_dependency():
    source = Path(authority.__file__).read_text(encoding="utf-8")
    assert "MetaTrader5" not in source
    assert "order_send" not in source


def test_killed_process_lease_holder_is_reclaimed_after_ttl(authority_db):
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    stop_event = context.Event()
    holder = context.Process(
        target=_lease_holder, args=(str(authority_db), queue, stop_event)
    )
    holder.start()
    first_lease_id, holder_pid = queue.get(timeout=15)
    assert holder.is_alive()
    assert holder.pid == holder_pid
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="process-B",
            host="test-host", pid=os.getpid(), trace_id="trace-process-B",
            ttl_seconds=3,
        )
    assert error.value.code == "lease_conflict"
    holder.terminate()
    holder.join(timeout=10)
    assert not holder.is_alive()
    time.sleep(3.1)
    reclaimed = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="process-B",
        host="test-host", pid=os.getpid(), trace_id="trace-process-B-reclaimed",
        ttl_seconds=3,
    )
    assert reclaimed["lease_id"] != first_lease_id


def test_mounted_executor_api_issues_and_consumes_only_through_core(authority_db, monkeypatch):
    operator_token = "test-operator-control-token-" + "y" * 40
    monkeypatch.setenv("NIBLIT_CONTROL_API_TOKEN", operator_token)
    app = FastAPI()
    app.include_router(authority.router)
    client = TestClient(app)
    issued = client.post("/v1/executor/approvals", headers={"Authorization": "Bearer " + operator_token}, json={
        "ticket": ticket(), "trace_id": "trace-api-issue", "ttl_seconds": 60,
    })
    assert issued.status_code == 200
    approval_id = issued.json()["approval_id"]
    service_headers = {"Authorization": "Bearer " + os.environ[authority.SERVICE_TOKEN_ENV]}
    consumed = client.post(
        f"/v1/executor/approvals/{approval_id}/consume",
        headers=service_headers,
        json={"ticket": ticket(), "trace_id": "trace-api-issue"},
    )
    assert consumed.status_code == 200
    assert consumed.json()["consumed"] is True
    replay = client.post(
        f"/v1/executor/approvals/{approval_id}/consume",
        headers=service_headers,
        json={"ticket": ticket(), "trace_id": "trace-api-issue"},
    )
    assert replay.status_code == 409
    assert replay.json()["detail"]["code"] == "already_consumed"


def test_execution_lease_persists_across_core_process_exit(authority_db):
    context = multiprocessing.get_context("spawn")
    queue = context.Queue()
    before_restart = context.Process(
        target=_lease_acquire_and_exit, args=(str(authority_db), queue)
    )
    before_restart.start()
    lease_id = queue.get(timeout=15)
    before_restart.join(timeout=15)
    assert before_restart.exitcode == 0
    # A fresh process observes the persisted lease and cannot acquire it early.
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="core-after-restart",
            host="test-host", pid=os.getpid(), trace_id="trace-after-restart",
            ttl_seconds=3,
        )
    assert error.value.code == "lease_conflict"
    time.sleep(3.1)
    reclaimed = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="core-after-restart",
        host="test-host", pid=os.getpid(), trace_id="trace-after-restart-reclaimed",
        ttl_seconds=3,
    )
    assert reclaimed["lease_id"] != lease_id


def test_cloud_service_identity_is_mandatory_for_consume_and_lease(authority_db, monkeypatch):
    monkeypatch.delenv(authority.SERVICE_TOKEN_ENV, raising=False)
    app = FastAPI()
    app.include_router(authority.router)
    response = TestClient(app).post("/v1/executor/leases/acquire", json={
        "mutation": "demo.order.submit", "owner_identity": "cloud",
        "host": "test-host", "pid": 1, "trace_id": "trace-no-token",
    })
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "executor_service_identity_unconfigured"


def test_cloud_service_identity_cannot_issue_operator_approval(authority_db, monkeypatch):
    monkeypatch.setenv("NIBLIT_CONTROL_API_TOKEN", "operator-control-token-" + "z" * 40)
    app = FastAPI()
    app.include_router(authority.router)
    headers = {"Authorization": "Bearer " + os.environ[authority.SERVICE_TOKEN_ENV]}
    response = TestClient(app).post("/v1/executor/approvals", headers=headers, json={
        "ticket": ticket(), "trace_id": "trace-cloud-cannot-issue", "ttl_seconds": 60,
    })
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "operator_control_auth_required"
