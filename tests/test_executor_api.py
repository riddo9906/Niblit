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


def _approve(trace_id: str, payload: dict | None = None, ttl_seconds: int = 60):
    return authority.issue_approval(
        ticket_payload=payload or ticket(), trace_id=trace_id, ttl_seconds=ttl_seconds
    )


def _lease(trace_id: str, approval_id: str, *, owner: str = "worker-A",
           host: str = "test-host", pid: int = 101, mutation: str = "demo.order.submit",
           ttl_seconds: int = 30):
    return authority.acquire_lease(
        mutation=mutation, owner_identity=owner, host=host, pid=pid,
        trace_id=trace_id, approval_id=approval_id, ttl_seconds=ttl_seconds,
    )


def _approve_and_lease(trace_id: str, payload: dict | None = None, *,
                       ttl_seconds: int = 60, lease_ttl: int = 30,
                       owner: str = "worker-A", host: str = "test-host", pid: int = 101):
    issued = _approve(trace_id, payload, ttl_seconds=ttl_seconds)
    lease = _lease(trace_id, issued["approval_id"], owner=owner, host=host, pid=pid,
                   ttl_seconds=lease_ttl)
    return issued, lease


def _consume_worker(args: tuple[str, dict, str, str]):
    approval_id, payload, lease_id, owner = args
    try:
        return authority.consume_approval(
            approval_id=approval_id, ticket_payload=payload,
            trace_id="trace-concurrent-1", lease_id=lease_id,
            owner_identity=owner, mutation="demo.order.submit",
        )["consumed"]
    except authority.ExecutorAuthorityError as exc:
        return exc.code


def _lease_worker(path: str, queue):
    os.environ[authority.DB_ENV] = path
    try:
        approval = authority.issue_approval(
            ticket_payload=ticket(), trace_id="trace-worker-B", ttl_seconds=60
        )
        result = authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="worker-B",
            host="test-host", pid=os.getpid(), trace_id="trace-worker-B",
            approval_id=approval["approval_id"], ttl_seconds=3,
        )
        queue.put(("acquired", result["lease_id"]))
    except authority.ExecutorAuthorityError as exc:
        queue.put((exc.code, exc.detail))


def _lease_holder(path: str, queue, stop_event):
    os.environ[authority.DB_ENV] = path
    approval = authority.issue_approval(
        ticket_payload=ticket(), trace_id="trace-process-A", ttl_seconds=60
    )
    result = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="process-A",
        host="test-host", pid=os.getpid(), trace_id="trace-process-A",
        approval_id=approval["approval_id"], ttl_seconds=3,
    )
    queue.put((result["lease_id"], os.getpid()))
    stop_event.wait(30)


def _lease_acquire_and_exit(path: str, queue):
    os.environ[authority.DB_ENV] = path
    approval = authority.issue_approval(
        ticket_payload=ticket(), trace_id="trace-before-restart", ttl_seconds=60
    )
    result = authority.acquire_lease(
        mutation="demo.order.submit", owner_identity="core-before-restart",
        host="test-host", pid=os.getpid(), trace_id="trace-before-restart",
        approval_id=approval["approval_id"], ttl_seconds=3,
    )
    queue.put(result["lease_id"])


def test_approval_is_single_use_under_true_concurrency(authority_db):
    issued, lease = _approve_and_lease("trace-concurrent-1")
    args = (issued["approval_id"], ticket(), lease["lease_id"], "worker-A")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_consume_worker, [args, args]))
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
    issued, lease = _approve_and_lease("trace-mismatch")
    changed = ticket(**{field: value})
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=changed,
            trace_id="trace-mismatch", lease_id=lease["lease_id"],
            owner_identity="worker-A", mutation="demo.order.submit",
        )
    assert error.value.code == "approval_digest_mismatch"


def test_account_switch_invalidates_existing_approval(authority_db):
    approved_identity = "mt5-demo-executor:terminal-A:account-A"
    switched_identity = "mt5-demo-executor:terminal-B:account-B"
    issued, lease = _approve_and_lease(
        "trace-account-switch", ticket(executing_identity=approved_identity)
    )
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"],
            ticket_payload=ticket(executing_identity=switched_identity),
            trace_id="trace-account-switch", lease_id=lease["lease_id"],
            owner_identity="worker-A", mutation="demo.order.submit",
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
    issued, lease = _approve_and_lease("trace-expiry", ttl_seconds=1, lease_ttl=30)
    time.sleep(1.1)
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=ticket(),
            trace_id="trace-expiry", lease_id=lease["lease_id"],
            owner_identity="worker-A", mutation="demo.order.submit",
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


def test_consume_requires_lease_and_reports_stable_codes(authority_db):
    issued = _approve("trace-required")
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=ticket(),
            trace_id="trace-required",
        )
    assert error.value.code == "lease_required"
    lease = _lease("trace-required", issued["approval_id"])
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=ticket(),
            trace_id="trace-required", lease_id=lease["lease_id"],
            owner_identity="different-owner", mutation="demo.order.submit",
        )
    assert error.value.code == "lease_not_owned"
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=ticket(),
            trace_id="trace-required", lease_id=lease["lease_id"],
            owner_identity="worker-A", mutation="live.position.close",
        )
    assert error.value.code == "mutation_not_allowlisted"


def test_acquire_requires_approved_unconsumed_approval(authority_db):
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="demo.order.submit", owner_identity="worker-A",
            host="test-host", pid=101, trace_id="trace-no-approval",
        )
    assert error.value.code == "approval_required"
    issued, lease = _approve_and_lease("trace-single")
    authority.consume_approval(
        approval_id=issued["approval_id"], ticket_payload=ticket(),
        trace_id="trace-single", lease_id=lease["lease_id"],
        owner_identity="worker-A", mutation="demo.order.submit",
    )
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        _lease("trace-single", issued["approval_id"])
    assert error.value.code == "already_consumed"


def test_expired_lease_is_refused_with_lease_expired(authority_db):
    issued = _approve("trace-lease-expiry", ttl_seconds=60)
    lease = _lease("trace-lease-expiry", issued["approval_id"], ttl_seconds=3)
    time.sleep(3.1)
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.consume_approval(
            approval_id=issued["approval_id"], ticket_payload=ticket(),
            trace_id="trace-lease-expiry", lease_id=lease["lease_id"],
            owner_identity="worker-A", mutation="demo.order.submit",
        )
    assert error.value.code == "lease_expired"


def test_lease_conflict_retry_after_and_clean_release(authority_db):
    first_approval = _approve("trace-A")
    second_approval = _approve("trace-B")
    first = _lease("trace-A", first_approval["approval_id"])
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        _lease("trace-B", second_approval["approval_id"], owner="worker-B", pid=102)
    assert error.value.code == "lease_conflict"
    assert int(error.value.detail) >= 1
    released = authority.release_lease(
        lease_id=first["lease_id"], owner_identity="worker-A", trace_id="trace-A"
    )
    assert released["released"] is True
    second = _lease("trace-B", second_approval["approval_id"], owner="worker-B", pid=102)
    assert second["lease_id"] != first["lease_id"]


def test_lease_survives_database_reopen_and_reclaims_after_ttl(authority_db):
    first_approval = _approve("trace-persist")
    first = _lease("trace-persist", first_approval["approval_id"], ttl_seconds=3)
    db = authority._connect()
    db.close()
    blocked_approval = _approve("trace-blocked")
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        _lease("trace-blocked", blocked_approval["approval_id"], owner="worker-B", pid=102, ttl_seconds=3)
    assert error.value.code == "lease_conflict"
    time.sleep(3.1)
    reclaimed_approval = _approve("trace-reclaimed")
    second = _lease("trace-reclaimed", reclaimed_approval["approval_id"], owner="worker-B", pid=102, ttl_seconds=3)
    assert second["lease_id"] != first["lease_id"]


def test_lease_rejects_non_allowlisted_mutation(authority_db):
    issued = _approve("trace-live")
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        authority.acquire_lease(
            mutation="live.order.close", owner_identity="worker",
            host="test-host", pid=1, trace_id="trace-live",
            approval_id=issued["approval_id"],
        )
    assert error.value.code == "mutation_not_allowlisted"


def test_api_returns_423_and_retry_after(authority_db):
    app = FastAPI()
    app.include_router(authority.router)
    client = TestClient(app)
    headers = {"Authorization": "Bearer " + os.environ[authority.SERVICE_TOKEN_ENV]}
    first_approval = _approve("trace-http-A")
    second_approval = _approve("trace-http-B")
    first = client.post("/v1/executor/leases/acquire", headers=headers, json={
        "mutation": "demo.order.submit", "owner_identity": "A",
        "host": "test-host", "pid": 1, "trace_id": "trace-http-A",
        "approval_id": first_approval["approval_id"], "ttl_seconds": 30,
    })
    assert first.status_code == 200
    second = client.post("/v1/executor/leases/acquire", headers=headers, json={
        "mutation": "demo.order.submit", "owner_identity": "B",
        "host": "test-host", "pid": 2, "trace_id": "trace-http-B",
        "approval_id": second_approval["approval_id"], "ttl_seconds": 30,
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
    blocked_approval = _approve("trace-process-B")
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        _lease("trace-process-B", blocked_approval["approval_id"], owner="process-B", pid=os.getpid(), ttl_seconds=3)
    assert error.value.code == "lease_conflict"
    holder.terminate()
    holder.join(timeout=10)
    assert not holder.is_alive()
    time.sleep(3.1)
    reclaimed_approval = _approve("trace-process-B-reclaimed")
    reclaimed = _lease("trace-process-B-reclaimed", reclaimed_approval["approval_id"], owner="process-B", pid=os.getpid(), ttl_seconds=3)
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
    lease = client.post("/v1/executor/leases/acquire", headers=service_headers, json={
        "mutation": "demo.order.submit", "owner_identity": "cloud",
        "host": "test-host", "pid": 42, "trace_id": "trace-api-issue",
        "approval_id": approval_id, "ttl_seconds": 30,
    })
    assert lease.status_code == 200, lease.text
    lease_id = lease.json()["lease_id"]
    consume_body = {
        "ticket": ticket(), "trace_id": "trace-api-issue", "lease_id": lease_id,
        "owner_identity": "cloud", "mutation": "demo.order.submit",
    }
    consumed = client.post(
        f"/v1/executor/approvals/{approval_id}/consume",
        headers=service_headers, json=consume_body,
    )
    assert consumed.status_code == 200, consumed.text
    assert consumed.json()["consumed"] is True
    assert consumed.json()["lease_consumed"] is True
    replay = client.post(
        f"/v1/executor/approvals/{approval_id}/consume",
        headers=service_headers, json=consume_body,
    )
    assert replay.status_code == 409
    assert replay.json()["detail"]["code"] == "already_consumed"
    no_lease = client.post(
        f"/v1/executor/approvals/{approval_id}/consume",
        headers=service_headers, json={"ticket": ticket(), "trace_id": "trace-api-issue"},
    )
    assert no_lease.status_code == 422
    assert no_lease.json()["detail"]["code"] == "lease_required"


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
    blocked_approval = _approve("trace-after-restart")
    with pytest.raises(authority.ExecutorAuthorityError) as error:
        _lease("trace-after-restart", blocked_approval["approval_id"], owner="core-after-restart", pid=os.getpid(), ttl_seconds=3)
    assert error.value.code == "lease_conflict"
    time.sleep(3.1)
    reclaimed_approval = _approve("trace-after-restart-reclaimed")
    reclaimed = _lease("trace-after-restart-reclaimed", reclaimed_approval["approval_id"], owner="core-after-restart", pid=os.getpid(), ttl_seconds=3)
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
