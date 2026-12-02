from __future__ import annotations

from modules.agent_task_engine import TaskEngine, _StoreGateway


def test_operator_approval_can_be_recorded_before_first_mutating_attempt(tmp_path):
    engine = TaskEngine(gateway=_StoreGateway(tmp_path / "tasks.sqlite3"))
    task = engine.create(
        "bounded write test",
        [{
            "capability": "desktop_write_file",
            "arguments": {"path": r"D:\\NiblitAIOS\\tmp\\dry-run.txt", "content": "test"},
            "workspace_id": "code",
        }],
    )
    try:
        engine.approve_step(task["id"], 0)
    except ValueError:
        pass
    else:
        raise AssertionError("a PLANNED task must be authorized before step approval")

    engine.authorize(task["id"])
    approved = engine.approve_step(task["id"], 0)
    assert approved["steps"][0]["approved"] is True
    assert approved["steps"][0]["status"] == "pending"


def test_step_approval_flag_is_consumed_before_dispatch_and_cannot_be_reused(tmp_path):
    engine = TaskEngine(gateway=_StoreGateway(tmp_path / "tasks.sqlite3"))
    task = engine.create(
        "bounded dry-run",
        [{
            "capability": "desktop_write_file",
            "arguments": {"path": r"D:\\NiblitAIOS\\tmp\\dry-run.txt", "content": "test"},
            "workspace_id": "code",
        }],
    )
    engine.authorize(task["id"])
    engine.approve_step(task["id"], 0)
    observed = []

    def governed_dispatch(capability, arguments, context):
        observed.append((capability, dict(arguments), dict(context)))
        return {"status": "success", "result": {"dry_run": True, "mutated": False}}

    completed = engine.run(task["id"], governed_dispatch)
    assert completed["state"] == "COMPLETED"
    assert completed["steps"][0]["approved"] is True
    assert completed["steps"][0]["approval_consumed"] is True
    assert len(observed) == 1
    events = engine.events(task["id"])
    kinds = [event["kind"] for event in events]
    assert "step.approval.consumed" in kinds
    assert kinds.index("step.approval.consumed") < kinds.index("step.started")
