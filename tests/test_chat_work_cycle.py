"""Gap 1 / link 7: one /chat turn starts at most one bounded work cycle.

The trigger is deterministic and rule-based. When it fires, the turn uses the
existing operator ALE activation (permission, approval, ledger, audit), waits a
bounded time, returns the outcome with the request id, and fails closed when
the cycle cannot start. Plain chat never starts a cycle.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import server
from modules import learning_commands
from modules.cognitive_chat import work_request


class _Thread:
    def __init__(self, alive: bool = False):
        self.alive = alive
        self.joined: list[float | None] = []

    def join(self, timeout=None):
        self.joined.append(timeout)

    def is_alive(self):
        return self.alive


def _core(thread=None):
    return SimpleNamespace(
        command_registry=SimpleNamespace(commands={}),
        autonomous_engine=SimpleNamespace(learning_thread=thread or _Thread()),
    )


@pytest.fixture()
def isolated_chat(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_CHAT_TRACE_DIR", str(tmp_path / "traces"))
    from modules.capability_registry import reset_capability_registry

    reset_capability_registry()
    try:
        yield tmp_path
    finally:
        try:
            from modules.capability_registry import get_capability_registry

            get_capability_registry().flush_audit(timeout=2.0)
        except Exception:
            pass
        reset_capability_registry()


@pytest.fixture(autouse=True)
def _clean_work_state():
    learning_commands._chat_cycle_results.clear()
    learning_commands._chat_tasks.clear()
    yield
    learning_commands._chat_cycle_results.clear()
    learning_commands._chat_tasks.clear()


def test_work_trigger_matches_work_asks_and_not_plain_chat():
    for text in (
        "Please investigate the trace timeout",
        "Continue the investigation",
        "Find out why the service restarted",
        "Research memory durability",
        "Plan the migration",
        "Can you check the learning lifecycle?",
        "review the retrieval gap",
    ):
        request = work_request(text)
        assert request is not None, text
        assert request["topic"] == " ".join(text.split())

    for text in (
        "hello",
        "hi there",
        "What is the weather?",
        "Which model generated this response?",
        "Who are you?",
        "check",
        "plan?",
        "Tell me a joke",
        "Perform a safe read-only self-assessment",
    ):
        assert work_request(text) is None, text


def test_completed_cycle_returns_outcome_steps_summary_and_next_step(monkeypatch):
    thread = _Thread(alive=False)
    core = _core(thread)

    def _start(_core, topic):
        return {"state": "started", "execution_started": True, "task_id": "task-7",
                "topic": topic, "cycles": 1}

    report = {
        "state": "incomplete", "learning_succeeded": True, "reason": "",
        "model_calls": 1,
        "research_attempted": True,
        "research_trace": {"memory_recall_attempted": True},
        "evidence": [{"url": "https://example.org/a"}],
        "memory": {"stored": True},
        "outcome": {"next_action": "Validate the cited source before relying on it."},
    }
    monkeypatch.setattr(learning_commands, "start", _start)
    monkeypatch.setattr(learning_commands, "_read_task",
                        lambda ident: {"id": ident, "state": "completed", "result": report})

    outcome = learning_commands.run_chat_cycle(
        core, "investigate the retrieval gap", request_id="a" * 32, wait_seconds=1.0)

    assert outcome["cycle_id"] == "task-7"
    assert outcome["request_id"] == "a" * 32
    assert outcome["status"] == "completed"
    assert outcome["stop_reason"] == "evidence_found"
    assert outcome["steps_used"] == 4
    assert outcome["steps"] == ["memory_recall", "research", "local_model", "memory_write"]
    assert "1 local model call(s)" in outcome["summary"]
    assert outcome["next_step"] == "Validate the cited source before relying on it."
    assert thread.joined == [1.0]


def test_nothing_useful_and_failed_cycles_have_clear_stop_reasons(monkeypatch):
    monkeypatch.setattr(learning_commands, "start", lambda core, topic: {
        "state": "started", "execution_started": True, "task_id": "task-8"})
    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "failed",
        "result": {"state": "retrieval_failure", "reason": "No usable source was found."}})

    outcome = learning_commands.run_chat_cycle(_core(), "research empty topic",
                                                request_id="b" * 32, wait_seconds=0.1)
    assert outcome["status"] == "failed"
    assert outcome["stop_reason"] == "nothing_useful"
    assert outcome["steps_used"] == 0
    assert "no usable evidence" in outcome["summary"]
    assert "No usable source was found." in outcome["next_step"]


def test_time_cap_returns_running_without_waiting_forever(monkeypatch):
    thread = _Thread(alive=True)
    monkeypatch.setattr(learning_commands, "start", lambda core, topic: {
        "state": "started", "execution_started": True, "task_id": "task-9"})
    monkeypatch.setattr(learning_commands, "_read_task",
                        lambda ident: (_ for _ in ()).throw(AssertionError("must not read early")))

    outcome = learning_commands.run_chat_cycle(_core(thread), "analyze the queue",
                                                request_id="c" * 32, wait_seconds=0.25)
    assert outcome["status"] == "running"
    assert outcome["stop_reason"] == "time_cap_reached"
    assert outcome["steps_used"] == 0
    assert thread.joined == [0.25]


def test_repeat_request_id_returns_existing_outcome_without_second_start(monkeypatch):
    learning_commands._chat_cycle_results.clear()
    calls = []

    def _start(_core, topic):
        calls.append(topic)
        return {"state": "started", "execution_started": True, "task_id": "task-repeat"}

    monkeypatch.setattr(learning_commands, "start", _start)
    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "completed",
        "result": {"state": "incomplete", "learning_succeeded": True,
                   "reason": "Validate the source.", "model_calls": 1,
                   "research_attempted": True, "evidence": [{"url": "https://example.org"}]}})
    request_id = "9" * 32
    first = learning_commands.run_chat_cycle(
        _core(), "investigate the trace timeout", request_id=request_id, wait_seconds=0.1)
    second = learning_commands.run_chat_cycle(
        _core(), "investigate the trace timeout", request_id=request_id, wait_seconds=0.1)
    assert len(calls) == 1, "a repeat request_id must not start a second ALE cycle"
    assert second["cycle_id"] == first["cycle_id"] == "task-repeat"
    assert second["status"] == first["status"] == "completed"
    assert second["stop_reason"] == "evidence_found"
    assert second["steps_used"] == first["steps_used"]


def test_start_failures_fail_closed_with_reason(monkeypatch):
    def _denied(_core, topic):
        raise PermissionError("not allowed")

    monkeypatch.setattr(learning_commands, "start", _denied)
    outcome = learning_commands.run_chat_cycle(_core(), "check the ledger", request_id="d" * 32)
    assert outcome["status"] == "not_started"
    assert outcome["stop_reason"] == "not_authorized"
    assert "permission" in outcome["summary"]

    monkeypatch.setattr(learning_commands, "start", lambda core, topic: {
        "state": "busy", "execution_started": False, "reason": "Existing ALE work still owns its lifecycle"})
    outcome = learning_commands.run_chat_cycle(_core(), "check the ledger", request_id="d" * 32)
    assert outcome["status"] == "not_started"
    assert outcome["stop_reason"] == "busy"

    monkeypatch.setattr(learning_commands, "start", lambda core, topic: {
        "state": "unavailable", "execution_started": False,
        "reason": "Local learning dependencies are not ready"})
    outcome = learning_commands.run_chat_cycle(_core(), "check the ledger", request_id="d" * 32)
    assert outcome["status"] == "not_started"
    assert outcome["stop_reason"] == "unavailable"
    assert "did not run" in outcome["summary"]

    def _boom(_core, topic):
        raise RuntimeError("broken")

    monkeypatch.setattr(learning_commands, "start", _boom)
    outcome = learning_commands.run_chat_cycle(_core(), "check the ledger", request_id="d" * 32)
    assert outcome["status"] == "not_started"
    assert outcome["stop_reason"] == "start_failed"
    assert "RuntimeError" in outcome["summary"]


def test_chat_work_turn_returns_outcome_and_writes_trace_and_audit(isolated_chat, monkeypatch):
    request_id = "f" * 32
    seen = {}

    def _cycle(core, topic, *, request_id="", wait_seconds=None):
        seen["topic"] = topic
        seen["request_id"] = request_id
        return {
            "cycle_id": "task-77", "request_id": request_id, "topic": topic,
            "status": "completed", "steps_used": 3,
            "steps": ["memory_recall", "research", "local_model"],
            "stop_reason": "evidence_found",
            "summary": "One bounded work cycle studied the topic.",
            "next_step": "Validate the cited source.",
            "learning_succeeded": True,
            "task_id": "task-77", "task_status": "completed", "cycles_run": 1,
            "cycle_ids": ["task-77"], "last_stop_reason": "evidence_found",
        }

    monkeypatch.setattr(learning_commands, "run_chat_cycle", _cycle)
    monkeypatch.setattr(server, "get_core", lambda: _core())

    result = TestClient(server.app).post("/chat", json={
        "text": "Please investigate the retrieval gap",
        "model": "niblit", "use_model": False, "request_id": request_id,
    })
    assert result.status_code == 200
    body = result.json()
    assert body["request_id"] == request_id
    assert body["source"] == "core_work_cycle"
    cycle = body["work_cycle"]
    assert cycle["cycle_id"] == "task-77"
    assert cycle["request_id"] == request_id
    assert cycle["status"] == "completed"
    assert cycle["steps_used"] == 3
    assert cycle["stop_reason"] == "evidence_found"
    assert cycle["summary"] in body["reply"]
    assert "Next step: Validate the cited source." in body["reply"]
    assert seen == {"topic": "Please investigate the retrieval gap", "request_id": request_id}

    from modules.capability_registry import get_capability_registry
    get_capability_registry().flush_audit(timeout=2.0)
    connection = sqlite3.connect(str(isolated_chat / "capability_registry.db"))
    try:
        rows = connection.execute(
            "SELECT subject, outcome, detail FROM audit_events WHERE event='core.chat.turn'"
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 1
    assert rows[0][0] == request_id
    detail = json.loads(rows[0][2])
    assert detail["work_cycle"]["cycle_id"] == "task-77"
    assert detail["work_cycle"]["status"] == "completed"
    assert detail["work_cycle"]["steps_used"] == 3
    assert detail["work_cycle"]["stop_reason"] == "evidence_found"
    assert detail["work_cycle"]["task_id"] == "task-77"
    assert detail["work_cycle"]["cycles_run"] == 1
    assert detail["work_cycle"]["cycle_ids"] == ["task-77"]
    assert detail["work_cycle"]["next_step"] == "Validate the cited source."

    traces = list((isolated_chat / "traces").glob("*.jsonl"))
    assert traces
    records = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    assert records[-1]["correlation_id"] == request_id
    assert records[-1]["work_cycle"]["cycle_id"] == "task-77"
    assert records[-1]["work_cycle"]["status"] == "completed"
    assert records[-1]["work_cycle"]["task_id"] == "task-77"
    assert records[-1]["work_cycle"]["cycles_run"] == 1


def test_chat_still_replies_when_work_cycle_cannot_start(isolated_chat, monkeypatch):
    request_id = "e" * 32

    def _cycle(core, topic, *, request_id="", wait_seconds=None):
        return {
            "cycle_id": "task-none", "request_id": request_id, "topic": topic,
            "status": "not_started", "steps_used": 0, "steps": [],
            "stop_reason": "not_authorized",
            "summary": "Work cycle did not run: the existing operator learning permission is not granted.",
            "next_step": "Grant command.operator.autonomous_learn_start in the Core permission file, then try again.",
            "learning_succeeded": False,
        }

    monkeypatch.setattr(learning_commands, "run_chat_cycle", _cycle)
    monkeypatch.setattr(server, "get_core", lambda: _core())

    result = TestClient(server.app).post("/chat", json={
        "text": "Plan the migration", "model": "niblit", "request_id": request_id,
    })
    assert result.status_code == 200
    body = result.json()
    assert body["request_id"] == request_id
    assert body["work_cycle"]["status"] == "not_started"
    assert body["work_cycle"]["stop_reason"] == "not_authorized"
    assert "Work cycle did not run." in body["reply"]
    assert "permission" in body["reply"]


def test_plain_chat_does_not_start_a_work_cycle(isolated_chat, monkeypatch):
    called = []
    monkeypatch.setattr(learning_commands, "run_chat_cycle",
                        lambda *a, **k: called.append(1) or {})
    monkeypatch.setattr(server, "get_core", lambda: _core())
    monkeypatch.setattr(server, "_niblit_assistant_chat",
                        lambda core, text, attachment_ids=None: {
                            "reply": "hello back", "source": "chat", "model": "niblit"})

    result = TestClient(server.app).post("/chat", json={
        "text": "hello there", "model": "niblit", "request_id": "1" * 32,
    })
    assert result.status_code == 200
    assert called == []
    assert "work_cycle" not in result.json()
    assert result.json()["reply"] == "hello back"


def test_stream_turn_carries_work_cycle_in_done_frame_and_trace(isolated_chat, monkeypatch):
    request_id = "2" * 32

    def _cycle(core, topic, *, request_id="", wait_seconds=None):
        return {
            "cycle_id": "task-stream", "request_id": request_id, "topic": topic,
            "status": "completed", "steps_used": 2, "steps": ["research", "local_model"],
            "stop_reason": "evidence_found",
            "summary": "One bounded work cycle studied the stream topic.",
            "next_step": "Review the result.", "learning_succeeded": True,
        }

    monkeypatch.setattr(learning_commands, "run_chat_cycle", _cycle)
    monkeypatch.setattr(server, "get_core", lambda: _core())

    result = TestClient(server.app).post("/chat/stream", json={
        "text": "Investigate stream durability", "model": "niblit", "request_id": request_id,
    })
    assert result.status_code == 200
    assert '"work_cycle"' in result.text
    assert "task-stream" in result.text

    traces = list((isolated_chat / "traces").glob("*.jsonl"))
    assert traces
    records = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    assert records[-1]["correlation_id"] == request_id
    assert records[-1]["work_cycle"]["cycle_id"] == "task-stream"
    assert records[-1]["work_cycle"]["status"] == "completed"


def test_useful_next_step_runs_second_cycle_then_stops_on_completed(monkeypatch):
    starts = []

    def _start(_core, topic):
        ident = f"task-m{len(starts) + 1}"
        starts.append(ident)
        return {"state": "started", "execution_started": True, "task_id": ident, "topic": topic}

    reports = {
        "task-m1": {"state": "incomplete", "learning_succeeded": False,
                   "reason": "Check the second source.", "model_calls": 1,
                   "research_attempted": True, "evidence": []},
        "task-m2": {"state": "completed", "learning_succeeded": False,
                   "reason": "", "model_calls": 1,
                   "research_attempted": True, "evidence": []},
    }
    monkeypatch.setattr(learning_commands, "start", _start)
    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "completed", "result": reports[ident]})

    outcome = learning_commands.run_chat_cycle(
        _core(), "investigate the retrieval gap", request_id="4" * 32, wait_seconds=1.0)
    assert starts == ["task-m1", "task-m2"]
    assert outcome["status"] == "completed"
    assert outcome["task_status"] == "completed"
    assert outcome["stop_reason"] == "completed"
    assert outcome["cycles_run"] == 2
    assert outcome["cycle_ids"] == ["task-m1", "task-m2"]
    assert outcome["cycle_id"] == "task-m2"
    assert outcome["task_id"] == "task-m1"
    assert outcome["next_step"]
    record = learning_commands._chat_tasks["4" * 32]
    assert record["status"] == "completed"
    assert record["cycles_run"] == 2


def test_no_useful_next_step_and_no_progress_stop_after_one_cycle(monkeypatch):
    starts = []

    def _start(_core, topic):
        ident = f"task-n{len(starts) + 1}"
        starts.append(ident)
        return {"state": "started", "execution_started": True, "task_id": ident}

    monkeypatch.setattr(learning_commands, "start", _start)
    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "completed",
        "result": {"state": "incomplete", "learning_succeeded": False,
                   "reason": "", "research_attempted": True}})

    outcome = learning_commands.run_chat_cycle(
        _core(), "investigate the trace timeout", request_id="5" * 32, wait_seconds=1.0)
    assert starts == ["task-n1"]
    assert outcome["cycles_run"] == 1
    assert outcome["task_status"] == "stopped"
    assert outcome["stop_reason"] == "incomplete"

    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "completed",
        "result": {"state": "incomplete", "learning_succeeded": False,
                   "reason": "Do more work."}})
    outcome = learning_commands.run_chat_cycle(
        _core(), "investigate the trace timeout", request_id="6" * 32, wait_seconds=1.0)
    assert starts == ["task-n1", "task-n2"]
    assert outcome["cycles_run"] == 1
    assert outcome["steps_used"] == 0
    assert outcome["task_status"] == "stopped"


def test_cycle_cap_stops_task_that_would_keep_going(monkeypatch):
    monkeypatch.setenv("NIBLIT_CHAT_WORK_MAX_CYCLES", "2")
    starts = []

    def _start(_core, topic):
        ident = f"task-cap-{len(starts) + 1}"
        starts.append(ident)
        return {"state": "started", "execution_started": True, "task_id": ident}

    monkeypatch.setattr(learning_commands, "start", _start)
    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "completed",
        "result": {"state": "incomplete", "learning_succeeded": False,
                   "reason": "More work remains.", "model_calls": 1,
                   "research_attempted": True}})

    outcome = learning_commands.run_chat_cycle(
        _core(), "research memory durability", request_id="7" * 32, wait_seconds=1.0)
    assert starts == ["task-cap-1", "task-cap-2"]
    assert outcome["status"] == "stopped"
    assert outcome["task_status"] == "stopped"
    assert outcome["stop_reason"] == "cycle_cap"
    assert outcome["last_stop_reason"] == "incomplete"
    assert outcome["cycles_run"] == 2
    assert outcome["cycle_ids"] == ["task-cap-1", "task-cap-2"]
    assert outcome["next_step"] == "More work remains."


def test_wall_time_bound_pauses_with_next_step_and_same_request_id_continues(monkeypatch):
    import time as _time

    starts = []

    def _start(_core, topic):
        ident = f"task-c{len(starts) + 1}"
        starts.append(ident)
        return {"state": "started", "execution_started": True, "task_id": ident}

    def _read(ident):
        _time.sleep(0.01)
        return {"id": ident, "state": "completed",
                "result": {"state": "incomplete", "learning_succeeded": False,
                           "reason": "More work remains.", "model_calls": 1,
                           "research_attempted": True}}

    monkeypatch.setattr(learning_commands, "start", _start)
    monkeypatch.setattr(learning_commands, "_read_task", _read)
    request_id = "8" * 32
    first = learning_commands.run_chat_cycle(
        _core(), "analyze the queue", request_id=request_id, wait_seconds=0.001)
    assert starts == ["task-c1"]
    assert first["status"] == "paused"
    assert first["task_status"] == "paused"
    assert first["stop_reason"] == "time_cap_reached"
    assert first["cycles_run"] == 1
    assert first["next_step"] == "More work remains."
    record = learning_commands._chat_tasks[request_id]
    assert record["status"] == "paused"
    assert record["goal"] == "analyze the queue"
    assert record["cycles_run"] == 1
    assert record["cycle_ids"] == ["task-c1"]
    assert record["last_stop_reason"] == "incomplete"
    assert record["next_step"] == "More work remains."

    monkeypatch.setattr(learning_commands, "_read_task", lambda ident: {
        "id": ident, "state": "completed",
        "result": {"state": "completed", "learning_succeeded": False,
                   "reason": "", "model_calls": 1, "research_attempted": True}})
    second = learning_commands.run_chat_cycle(
        _core(), "analyze the queue", request_id=request_id, wait_seconds=5.0)
    assert starts == ["task-c1", "task-c2"]
    assert second["status"] == "completed"
    assert second["task_status"] == "completed"
    assert second["cycles_run"] == 2
    assert second["cycle_ids"] == ["task-c1", "task-c2"]

    third = learning_commands.run_chat_cycle(
        _core(), "analyze the queue", request_id=request_id, wait_seconds=5.0)
    assert len(starts) == 2
    assert third["cycle_ids"] == second["cycle_ids"]
    assert third["status"] == second["status"] == "completed"
    assert third["cycles_run"] == 2


def test_multi_cycle_chat_reply_lists_cycles(isolated_chat, monkeypatch):
    request_id = "3" * 32

    def _cycle(core, topic, *, request_id="", wait_seconds=None):
        return {
            "cycle_id": "task-b", "cycle_ids": ["task-a", "task-b"],
            "request_id": request_id, "task_id": "task-a",
            "topic": topic, "status": "completed", "task_status": "completed",
            "cycles_run": 2, "steps_used": 3, "steps": ["research", "local_model"],
            "stop_reason": "completed", "last_stop_reason": "incomplete",
            "summary": "Work task ran 2 bounded cycles.",
            "next_step": "Review the result.", "learning_succeeded": False,
        }

    monkeypatch.setattr(learning_commands, "run_chat_cycle", _cycle)
    monkeypatch.setattr(server, "get_core", lambda: _core())
    result = TestClient(server.app).post("/chat", json={
        "text": "Please investigate the retrieval gap",
        "model": "niblit", "use_model": False, "request_id": request_id,
    })
    assert result.status_code == 200
    body = result.json()
    assert body["work_cycle"]["cycles_run"] == 2
    assert body["work_cycle"]["cycle_ids"] == ["task-a", "task-b"]
    assert "cycles run 2" in body["reply"]
    assert "task-a, task-b" in body["reply"]
    assert "Next step: Review the result." in body["reply"]
