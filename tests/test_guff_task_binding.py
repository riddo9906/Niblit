"""GUFF Council as a durable task on the existing TaskEngine ledger.

No second store and no second executor: these tests use the real SQLite
``TaskEngine`` and the real governed capability registration/dispatch, and
inject a dispatcher only where the test is about ledger semantics.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path

from modules.agent_task_engine import TaskEngine
from modules.guff_council import CouncilCoordinator


class _Gateway:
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


def _coordinator_with_council_invoke():
    coordinator = CouncilCoordinator()
    calls = []

    def invoke(capability, arguments, context=None):
        calls.append((capability, dict(arguments)))
        session = coordinator.run_council(
            arguments["goal"], verification_result={"passed": True}
        )
        return {"status": "success", "result": session.to_dict()}

    return coordinator, invoke, calls


def test_council_runs_as_task_and_records_verdict(tmp_path):
    engine = TaskEngine(_Gateway(tmp_path / "tasks.sqlite"))
    coordinator, invoke, calls = _coordinator_with_council_invoke()

    result = coordinator.run_as_task(
        "Verify the GUFF task binding",
        engine=engine,
        invoke=invoke,
        auto_authorize=True,
    )

    assert calls and calls[0][0] == "guff_council_run"
    assert calls[0][1]["goal"] == "Verify the GUFF task binding"
    assert result["task"]["state"] == "COMPLETED"
    assert result["session"]["verdict"] == "approved"

    events = engine.events(result["task"]["id"])
    kinds = [event["kind"] for event in events]
    assert "guff.council.completed" in kinds
    verdict_event = next(e for e in events if e["kind"] == "guff.council.completed")
    assert verdict_event["payload"]["session_id"] == result["session"]["session_id"]
    assert verdict_event["payload"]["verdict"] == "approved"

    # The task is the ledger: the council session is attached, not duplicated.
    stored = engine.get(result["task"]["id"])
    assert stored["intent"] == "guff.council"
    assert stored["steps"][0]["capability"] == "guff_council_run"
    assert stored["steps"][0]["result"]["session_id"] == result["session"]["session_id"]


def test_auto_authorize_is_an_explicit_opt_in(tmp_path):
    """Without auto_authorize the task waits in PLANNED and nothing is invoked."""
    engine = TaskEngine(_Gateway(tmp_path / "tasks.sqlite"))
    coordinator, invoke, calls = _coordinator_with_council_invoke()

    result = coordinator.run_as_task(
        "Await an operator authorization decision", engine=engine, invoke=invoke
    )

    assert calls == []
    assert result["session"] is None
    assert result["awaiting_authorization"] is True
    assert result["task"]["state"] == "PLANNED"
    assert engine.get(result["task"]["id"])["state"] == "PLANNED"

    # The same ledger path can then be authorized and run by an operator.
    engine.authorize(result["task"]["id"])
    completed = engine.run(result["task"]["id"], invoke)
    assert completed["state"] == "COMPLETED"
    assert calls and calls[0][0] == "guff_council_run"


def test_default_invoke_uses_the_real_registered_governed_capability(tmp_path, monkeypatch):
    """No injected invoke: the production registration + governed dispatch runs.

    ``build_governed_tool_loop`` registers ``guff_council_run`` through
    ``register_guff_capabilities``; ``_default_task_invoke`` then dispatches it
    through ``execute_governed_command`` (schema validation, availability,
    permission, audit event). A missing registration would fail the task.
    """
    import server as server_module
    from modules.core_tool_runtime import (
        get_governed_tool_loop,
        reset_governed_tool_loop,
    )
    from modules.event_bus import get_event_bus

    # Never construct Core as a side effect of the default task dispatcher.
    monkeypatch.setattr(server_module, "get_core", lambda: None)

    source = tmp_path / "clean.py"
    source.write_text(
        '"""Clean."""\n\ndef add(a: int, b: int) -> int:\n    return a + b\n',
        encoding="utf-8",
    )
    governed = []

    def _on_command(event):
        if event.type == "command.execution.completed" and event.payload.get("command") == "guff_council_run":
            governed.append(event.payload)

    bus = get_event_bus()
    bus.subscribe("command.execution.completed", _on_command)
    reset_governed_tool_loop()
    try:
        engine = TaskEngine(_Gateway(tmp_path / "tasks.sqlite"))
        result = CouncilCoordinator().run_as_task(
            "Exercise the registered governed council capability",
            engine=engine,
            auto_authorize=True,
            target=str(tmp_path),
            files=[str(source)],
        )

        loop = get_governed_tool_loop()
        assert "guff_council_run" in loop.allowed_tool_names()

        assert result["task"]["state"] == "COMPLETED", result["task"]["error"]
        assert result["session"] is not None
        assert result["session"]["session_id"]
        step = engine.get(result["task"]["id"])["steps"][0]
        assert step["status"] == "complete"
        assert step["result"]["session_id"] == result["session"]["session_id"]
        # The ledger holds a reference, not a second copy of the session.
        assert "contributions" not in step["result"]
        assert "evidence" not in step["result"]
        assert "review_report" not in step["result"]
        assert "review_approved" in step["result"]
        assert step["result"]["evidence_counts"]["contributions"] > 0
        # Durable mode keeps nothing in the coordinator's in-memory cache.
        from modules.guff_council import get_council_coordinator

        assert get_council_coordinator().get_session(step["result"]["session_id"]) is None
        # Proof the step went through the governed command dispatcher, not a
        # direct call to the coordinator.
        assert governed and governed[0]["status"] == "success"
    finally:
        bus.unsubscribe("command.execution.completed", _on_command)
        reset_governed_tool_loop()


def test_unregistered_capability_fails_with_a_clear_error(tmp_path, monkeypatch):
    """A loop without the GUFF registration must fail loudly, never succeed."""
    import server as server_module
    from modules import core_tool_runtime
    from modules.llm_tool_loop import LlmToolLoop

    monkeypatch.setattr(server_module, "get_core", lambda: None)
    monkeypatch.setattr(
        core_tool_runtime, "get_governed_tool_loop", lambda getter=None: LlmToolLoop()
    )

    engine = TaskEngine(_Gateway(tmp_path / "tasks.sqlite"))
    result = CouncilCoordinator().run_as_task(
        "Never silently succeed without a registration", engine=engine, auto_authorize=True
    )

    assert result["task"]["state"] == "FAILED"
    assert result["session"] is None
    step = engine.get(result["task"]["id"])["steps"][0]
    assert step["status"] == "failed"
    assert "unknown_command" in (step["error"] or "")
    assert "guff_council_run" in (step["error"] or "")


def test_cancelled_task_never_invokes_the_council(tmp_path):
    engine = TaskEngine(_Gateway(tmp_path / "tasks.sqlite"))
    task = engine.create(
        "guff.council",
        [{"capability": "guff_council_run", "arguments": {"goal": "do not run"}}],
    )
    engine.cancel(task["id"], reason="operator cancelled before run")

    invoked = []
    outcome = engine.run(task["id"], lambda capability, arguments: invoked.append(capability))
    assert outcome["state"] == "CANCELLED"
    assert invoked == []


def test_rejected_step_fails_the_task_instead_of_reporting_success(tmp_path):
    engine = TaskEngine(_Gateway(tmp_path / "tasks.sqlite"))
    coordinator = CouncilCoordinator()

    def invoke(capability, arguments, context=None):
        return {"status": "rejected", "error": "capability_not_permitted"}

    result = coordinator.run_as_task(
        "Blocked objective", engine=engine, invoke=invoke, auto_authorize=True
    )
    assert result["task"]["state"] == "FAILED"
    assert result["session"] is None
    assert "step 0" in (result["task"]["error"] or "")
