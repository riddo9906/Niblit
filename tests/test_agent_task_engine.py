"""R26 Gate 3: durable agent task engine tests.

These exercise the real SQLite ledger, not a mock: a task created by one engine
instance is resumed by a second instance against the same database, which is
what a Core restart looks like.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest

from modules.agent_task_engine import TaskEngine


class _Gateway:
    """Same contract as the portal store: a context manager yielding sqlite3."""

    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()


@pytest.fixture()
def gateway(tmp_path):
    return _Gateway(tmp_path / "tasks.sqlite")


def _steps(*capabilities):
    return [{"capability": name, "arguments": {"n": index}}
            for index, name in enumerate(capabilities)]


def test_create_records_real_lifecycle_states(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("audit the chat loop", _steps("read.one", "read.two"))
    assert task["state"] == "PLANNED"
    assert [step["status"] for step in task["steps"]] == ["pending", "pending"]
    kinds = [event["kind"] for event in engine.events(task["id"])]
    assert "state.received" in kinds
    assert "state.understood" in kinds
    assert "state.planned" in kinds


def test_run_requires_explicit_authorization(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("audit", _steps("read.one"))
    with pytest.raises(ValueError, match="run needs AUTHORIZED"):
        engine.run(task["id"], lambda capability, arguments: {"status": "success"})


def test_authorized_task_completes_and_records_every_step(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("audit", _steps("read.one", "read.two"))
    engine.authorize(task["id"])
    calls = []

    def invoke(capability, arguments):
        calls.append(capability)
        return {"status": "success", "result": {"ok": capability}}

    done = engine.run(task["id"], invoke)
    assert done["state"] == "COMPLETED"
    assert calls == ["read.one", "read.two"]
    assert [step["status"] for step in done["steps"]] == ["complete", "complete"]
    assert len(done["deliverable"]) == 2


def test_pause_checkpoint_is_resumed_by_a_fresh_engine_without_repeating_steps(gateway):
    first = TaskEngine(gateway)
    task = engine_id = first.create("audit", _steps("read.one", "read.two", "read.three"))["id"]
    first.authorize(engine_id)
    calls = []

    def invoke(capability, arguments):
        calls.append(capability)
        if capability == "read.one":
            first.pause(engine_id)  # operator pauses after the first checkpoint
        return {"status": "success", "result": {"ok": capability}}

    paused = first.run(engine_id, invoke)
    assert paused["state"] == "PAUSED"
    assert calls == ["read.one"]

    # A new process: only durable state is carried over.
    second = TaskEngine(_Gateway(gateway.path))
    resumed = second.run(engine_id, invoke)
    assert resumed["state"] == "COMPLETED"
    assert calls == ["read.one", "read.two", "read.three"]
    assert [step["status"] for step in resumed["steps"]] == ["complete"] * 3


def test_mutation_step_waits_for_approval_then_completes(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("write a report", _steps("read.one", "write.one", "read.two"))
    engine.authorize(task["id"])
    calls = []

    from modules.permission_manager import _TEMPORARY_PERMISSION_ACTIONS

    def invoke(capability, arguments):
        calls.append(capability)
        if capability == "write.one" and not _TEMPORARY_PERMISSION_ACTIONS.get():
            return {"status": "authorization_required",
                    "error": "authorization required for 'command.write.one'"}
        return {"status": "success", "result": {"ok": capability}}

    waiting = engine.run(task["id"], invoke)
    assert waiting["state"] == "WAITING_FOR_APPROVAL"
    assert waiting["steps"][1]["status"] == "awaiting_approval"
    assert calls == ["read.one", "write.one"]  # stopped at the gate, nothing after

    engine.approve_step(task["id"], 1)
    completed = engine.run(task["id"], invoke)
    assert completed["state"] == "COMPLETED"
    assert calls == ["read.one", "write.one", "write.one", "read.two"]
    assert completed["steps"][1]["approved"] is True


def test_failed_step_stops_the_task_and_records_the_error(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("audit", _steps("read.one", "read.two"))
    engine.authorize(task["id"])

    def invoke(capability, arguments):
        if capability == "read.two":
            return {"status": "error", "error": "capability exploded"}
        return {"status": "success", "result": {}}

    failed = engine.run(task["id"], invoke)
    assert failed["state"] == "FAILED"
    assert failed["steps"][1]["status"] == "failed"
    assert "capability exploded" in (failed["steps"][1]["error"] or "")
    assert failed["steps"][0]["status"] == "complete"


def test_cancel_stops_remaining_steps(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("audit", _steps("read.one", "read.two"))
    engine.authorize(task["id"])
    calls = []

    def invoke(capability, arguments):
        calls.append(capability)
        if capability == "read.one":
            engine.cancel(task["id"])
        return {"status": "success", "result": {}}

    outcome = engine.run(task["id"], invoke)
    assert outcome["state"] == "CANCELLED"
    assert calls == ["read.one"]


def test_recovery_replays_read_only_steps_and_quarantines_mutations(gateway, monkeypatch):
    engine = TaskEngine(gateway)
    task = engine.create("audit", _steps("read.one", "write.one"))
    engine.authorize(task["id"])
    # Simulate a process that died mid-step: RUNNING, owner gone, both steps
    # marked running.
    with gateway.db() as db:
        db.execute("UPDATE agent_tasks SET state='RUNNING', owner_pid=999999, "
                   "owner_started=0 WHERE id=?", (task["id"],))
        db.execute("UPDATE agent_task_steps SET status='running' WHERE task_id=?",
                   (task["id"],))
    monkeypatch.setattr(engine, "_read_only", lambda capability: capability == "read.one")

    recovered = engine.recover_stale()
    assert len(recovered) == 1
    assert recovered[0]["state"] == "RECOVERY_REQUIRED"
    statuses = [step["status"] for step in recovered[0]["steps"]]
    assert statuses == ["pending", "uncertain"]

    calls = []

    def invoke(capability, arguments):
        calls.append(capability)
        return {"status": "success", "result": {}}

    # Resuming must replay the read but stop at the ambiguous mutation.
    resumed = engine.run(task["id"], invoke)
    assert resumed["state"] == "RECOVERY_REQUIRED"
    assert calls == ["read.one"]
    assert "need operator review" in (resumed["error"] or "")

    # Only an explicit approval re-queues and completes the mutation.
    engine.approve_step(task["id"], 1)
    completed = engine.run(task["id"], invoke)
    assert completed["state"] == "COMPLETED"
    assert calls == ["read.one", "write.one"]
    assert completed["steps"][1]["approved"] is True


def test_live_task_store_survives_a_new_engine_instance(gateway):
    first = TaskEngine(gateway)
    created = first.create("durable", _steps("read.one"))
    second = TaskEngine(_Gateway(gateway.path))
    assert second.get(created["id"])["state"] == "PLANNED"

def test_task_engine_passes_persisted_workspace_and_hydrated_governance(gateway):
    engine = TaskEngine(gateway)
    task = engine.create("workspace-aware task", [{
        "capability": "read.one",
        "arguments": {"n": 1},
        "workspace_id": "research",
        "_governance": {"side_effect_level": "read_only", "capability_id": "read.one"},
    }])
    engine.authorize(task["id"])
    seen = []

    def invoke(capability, arguments, context):
        seen.append((capability, arguments, context))
        return {"status": "success", "result": {"ok": True}}

    completed = engine.run(task["id"], invoke)
    assert completed["state"] == "COMPLETED"
    assert seen[0][2]["workspace_id"] == "research"
    assert seen[0][2]["governance"]["side_effect_level"] == "read_only"
    assert completed["steps"][0]["workspace_id"] == "research"


def test_expire_stale_planned_task_is_safe_and_audited(gateway):
    import pytest

    engine = TaskEngine(gateway)
    task = engine.create("stale planned task", _steps("read.one"))
    with gateway.db() as db:
        db.execute("UPDATE agent_tasks SET created=?, updated=? WHERE id=?",
                   (1796148060.1, 1796148060.3, task["id"]))
    expired = engine.expire(task["id"])
    assert expired["state"] == "CANCELLED"
    assert "expired" in (expired["error"] or "")
    events = engine.events(task["id"])
    assert any(event["kind"] == "task.expired" for event in events)

    with pytest.raises(ValueError):
        engine.expire(task["id"])


def test_planned_task_can_be_cancelled_and_expire_rejects_authorized(gateway):
    import pytest

    engine = TaskEngine(gateway)
    planned = engine.create("cancel planned", _steps("read.one"))
    cancelled = engine.cancel(planned["id"], reason="cancelled stale plan")
    assert cancelled["state"] == "CANCELLED"
    assert cancelled["error"] == "cancelled stale plan"

    authorized = engine.create("authorized task", _steps("read.one"))
    engine.authorize(authorized["id"])
    with pytest.raises(ValueError, match="expire only applies to a PLANNED task"):
        engine.expire(authorized["id"])
