"""Gap 2: the chat model can request a small set of read-only Core tools.

The model contract is strict JSON. Every tool call uses the existing governed
tool loop with the same request id, is recorded in the audit trail and trace,
and returns a compact result to the model. Failures fail closed with a short
note while the normal chat reply still comes back.
"""
from __future__ import annotations

import json
import sqlite3
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import server
from modules import chat_tools
from modules.chat_tools import chat_tool_need, parse_chat_tool_request, run_chat_tool_round


def _schema(name):
    return {"type": "function", "function": {
        "name": name, "description": f"{name} read-only tool",
        "parameters": {"type": "object", "properties": {}, "required": [],
                       "additionalProperties": False},
    }}


class _FakeLoop:
    def __init__(self, result=None, status="success", error=None, delay=0.0):
        self.result = {"status": "observed"} if result is None else result
        self.status = status
        self.error = error
        self.delay = delay
        self.calls = []
        self._schemas = {name: _schema(name) for name in chat_tools.CHAT_TOOL_ALLOWLIST}

    def allowed_tool_names(self):
        return list(self._schemas)

    def tool_schemas(self, names):
        return [self._schemas[name] for name in names]

    def prevalidate(self, name, arguments):
        if name not in self._schemas:
            return f"unknown tool: {name!r}"
        if not isinstance(arguments, dict):
            return "arguments must be an object"
        return None

    def invoke(self, name, arguments=None):
        self.calls.append((name, arguments))
        if self.delay:
            time.sleep(self.delay)
        if self.status != "success":
            return {"status": self.status, "result": None, "error": self.error,
                    "duration_ms": 1.0}
        return {"status": "success", "result": self.result, "error": None,
                "duration_ms": 1.0}


def _generate_from(responses):
    queue = list(responses)

    def _generate(messages, max_tokens=220):
        content = queue.pop(0) if queue else '{"tool":null,"arguments":{}}'
        return {"choices": [{"message": {"content": content}}]}

    return _generate


def test_tool_need_is_small_and_deterministic():
    for text in (
        "What is the system status?",
        "Is the local inference healthy?",
        "Search your memory for trace timeout",
        "What do you remember about the learning loop?",
        "List the files in modules",
        "What is the market status?",
    ):
        assert chat_tool_need(text) is not None, text

    for text in (
        "read README.md",
        "open notes.txt",
        "show config.json",
        "cat app.py",
        "run git status",
        "execute the tests with pytest",
        "Use workspace_search to find workspace_command",
        "Use workspace_read_pdf on report.pdf",
        "Use workspace_inspect_python on app.py",
        "list .",
        "read README.md",
        "search workspace_command",
        "pdf docs/guide.pdf",
        "py app.py",
        "run git status",
    ):
        assert chat_tool_need(text) is not None, text

    for text in (
        "hello",
        "Explain the market",
        "Explain predictions",
        "Explain this system",
        "Which model generated this response?",
        "Tell me a joke",
    ):
        assert chat_tool_need(text) is None, text


def test_parse_chat_tool_request_is_strict():
    schemas = {"runtime_status": _schema("runtime_status")}
    request, reason = parse_chat_tool_request(
        '{"tool":"runtime_status","arguments":{}}', schemas)
    assert reason == "" and request == {"tool": "runtime_status", "arguments": {}}

    request, reason = parse_chat_tool_request('{"tool":null,"arguments":{}}', schemas)
    assert request is None and reason == "no_tool"

    for content, expected in (
        ("I will check the status", "parse_error"),
        ('{"tool":"runtime_status","arguments":{},"extra":1}', "parse_error"),
        ('{"tool":"runtime_status","arguments":"nope"}', "parse_error"),
        ('{"tool":"shell","arguments":{}}', "denied"),
        ('{"arguments":{}}', "parse_error"),
    ):
        request, reason = parse_chat_tool_request(content, schemas)
        assert request is None and reason == expected, content


def test_command_tool_rejects_model_supplied_approval_id():
    schemas = {"mcp_desktop_run_bounded_command": _schema("mcp_desktop_run_bounded_command")}
    forged = ('{"tool":"mcp_desktop_run_bounded_command","arguments":'
              '{"command_id":"workspace_command","argv":["git status"],'
              '"approval_id":"mcp-test-appr-x"}}')
    request, reason = parse_chat_tool_request(forged, schemas)
    assert request is None and reason == "invalid_arguments"
    ok = ('{"tool":"mcp_desktop_run_bounded_command","arguments":'
          '{"command_id":"workspace_command","argv":["git status"]}}')
    request, reason = parse_chat_tool_request(ok, schemas)
    assert reason == "" and request["arguments"] == {
        "command_id": "workspace_command", "argv": ["git status"]}


def test_tool_round_read_is_not_bound_to_request_text(isolated_chat):
    loop = _FakeLoop(result={"path": "README.md", "content": "hi"})
    result = run_chat_tool_round(
        "read README.md",
        generate=_generate_from([
            '{"tool":"workspace_read","arguments":{"path":"README.md"}}',
            '{"tool":null,"arguments":{}}',
        ]),
        request_id="d" * 32, loop_getter=lambda: loop, timeout_seconds=1.0,
    )
    assert result["tool_budget"]["stop_reason"] == "no_tool"
    assert loop.calls == [("workspace_read", {"path": "README.md"})]


def test_tool_round_command_needs_approval_and_never_auto_runs(isolated_chat):
    loop = _FakeLoop(status="authorization_required", error="approval_required")
    result = run_chat_tool_round(
        "run git status",
        generate=_generate_from([
            '{"tool":"mcp_desktop_run_bounded_command","arguments":'
            '{"command_id":"workspace_command","argv":["git status"]}}',
        ]),
        request_id="e" * 32, loop_getter=lambda: loop, timeout_seconds=1.0,
    )
    assert loop.calls == [("mcp_desktop_run_bounded_command",
                           {"command_id": "workspace_command", "argv": ["git status"]})]
    assert result["tool_budget"]["stop_reason"] == "authorization_required"
    trace = result["tool_trace"][0]
    assert trace["status"] == "authorization_required"
    assert "approval_required" in (trace.get("error") or "")
    assert "Core needs your approval" in result["note"]
    assert "git status" in result["note"]
    assert result["receipts"] == [] and result["observations"] == []


def test_tool_round_runs_allowlisted_tool_and_returns_compact_result(isolated_chat):
    loop = _FakeLoop(result={"status": "ok", "secret": "api_key=sk-1234567890abcdef"})
    result = run_chat_tool_round(
        "What is the system status?",
        generate=_generate_from([
            '{"tool":"runtime_status","arguments":{}}',
            '{"tool":null,"arguments":{}}',
        ]),
        model_id="qwen-test", request_id="a" * 32, loop_getter=lambda: loop,
        max_rounds=2, timeout_seconds=1.0, max_result_chars=1200,
    )
    assert loop.calls == [("runtime_status", {})]
    budget = result["tool_budget"]
    assert "runtime_status" in budget["tools_considered"]
    assert budget["tools_run"] == ["runtime_status"]
    assert len(budget["result_sizes"]) == 1 and budget["result_sizes"][0] > 0
    assert budget["rounds"] == 2
    assert budget["stop_reason"] == "no_tool"
    assert result["note"] == ""
    assert result["tool_trace"][0]["tool"] == "runtime_status"
    assert result["tool_trace"][0]["status"] == "success"
    assert result["receipts"][0]["status"] == "success"
    assert "sk-1234567890abcdef" not in result["observations"][0]["result"]

    from modules.capability_registry import get_capability_registry
    registry = get_capability_registry()
    registry.flush_audit(timeout=2.0)
    connection = sqlite3.connect(str(isolated_chat / "capability_registry.db"))
    try:
        rows = connection.execute(
            "SELECT event, subject, outcome, detail FROM audit_events WHERE event='core.chat.tool'"
        ).fetchall()
        executions = connection.execute(
            "SELECT tool_id, status, trace_id FROM execution_records"
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 1
    assert rows[0][1] == "a" * 32 and rows[0][2] == "success"
    detail = json.loads(rows[0][3])
    assert detail["tool"] == "runtime_status" and detail["result_chars"] > 0
    assert executions == [("runtime_status", "success", "a" * 32)]


def test_tool_round_stops_on_parse_error_denial_error_and_timeout(isolated_chat):
    loop = _FakeLoop()
    result = run_chat_tool_round(
        "What is the system status?", generate=_generate_from(["not json"]),
        request_id="b" * 32, loop_getter=lambda: loop, timeout_seconds=1.0)
    assert loop.calls == []
    assert result["tool_budget"]["stop_reason"] == "unknown_command"
    assert result["tool_budget"]["tools_run"] == []
    assert result["note"].startswith("Unknown command: not.")

    result = run_chat_tool_round(
        "What is the system status?",
        generate=_generate_from(['{"tool":"shell","arguments":{}}']),
        request_id="b" * 32, loop_getter=lambda: loop, timeout_seconds=1.0)
    assert loop.calls == []
    assert result["tool_budget"]["stop_reason"] == "denied"
    assert "Tool step failed" in result["note"]

    error_loop = _FakeLoop(status="error", error="boom")
    result = run_chat_tool_round(
        "What is the system status?",
        generate=_generate_from(['{"tool":"runtime_status","arguments":{}}']),
        request_id="b" * 32, loop_getter=lambda: error_loop, timeout_seconds=1.0)
    assert result["tool_budget"]["stop_reason"] == "error"
    assert result["tool_trace"][0]["status"] == "error"
    assert "Tool step failed" in result["note"]

    slow_loop = _FakeLoop(delay=0.4)
    result = run_chat_tool_round(
        "What is the system status?",
        generate=_generate_from(['{"tool":"runtime_status","arguments":{}}']),
        request_id="b" * 32, loop_getter=lambda: slow_loop, timeout_seconds=0.05)
    assert result["tool_budget"]["stop_reason"] == "timeout"
    assert result["tool_trace"][0]["status"] == "timeout"
    assert "timed out" in result["note"]


def test_tool_round_is_bounded_by_max_rounds(isolated_chat):
    loop = _FakeLoop()
    result = run_chat_tool_round(
        "What is the system status?",
        generate=_generate_from([
            '{"tool":"runtime_status","arguments":{}}',
            '{"tool":"runtime_status","arguments":{}}',
            '{"tool":"runtime_status","arguments":{}}',
        ]),
        request_id="c" * 32, loop_getter=lambda: loop, max_rounds=2, timeout_seconds=1.0)
    assert len(loop.calls) == 2
    assert result["tool_budget"]["rounds"] == 2
    assert result["tool_budget"]["stop_reason"] == "max_rounds"
    assert result["tool_budget"]["tools_run"] == ["runtime_status", "runtime_status"]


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


def _wire_chat(monkeypatch, loop, responses):
    import modules.core_tool_runtime as runtime
    from modules import cognitive_chat, llm_chat_memory

    facts = {"controller": "Niblit Core", "available_models": ["qwen-test"],
             "provider": "niblit-cloud-managed-gguf", "endpoint": "managed_cloud_runtime",
             "default_model": "qwen-test", "selected_model": "qwen-test",
             "status": "observed", "observed_at": "now"}
    monkeypatch.setattr(cognitive_chat, "inference_snapshot", lambda: facts)
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(command_registry=None))
    monkeypatch.setattr(runtime, "get_governed_tool_loop", lambda getter: loop)
    memory = Mock()
    memory.load_messages.return_value = []
    memory.add_exchange.return_value = True
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    completion = Mock(side_effect=responses)
    monkeypatch.setattr(server, "_niblit_local_completion", completion)
    return completion


def test_chat_tool_turn_uses_result_and_records_budget_trace_and_audit(isolated_chat, monkeypatch):
    loop = _FakeLoop(result={"status": "running", "loops": 2})
    completion = _wire_chat(monkeypatch, loop, [
        {"choices": [{"message": {"content": '{"tool":"runtime_status","arguments":{}}'}}]},
        {"choices": [{"message": {"content": '{"tool":null,"arguments":{}}'}}]},
        {"choices": [{"message": {"content": "The runtime status is running with 2 loops."}}],
         "model": "qwen-test"},
    ])
    request_id = "d" * 32
    result = TestClient(server.app).post("/chat", json={
        "text": "What is the system status?", "model": "niblit", "request_id": request_id,
    })
    assert result.status_code == 200
    body = result.json()
    assert body["request_id"] == request_id
    assert "running with 2 loops" in body["reply"]
    assert completion.call_count == 3
    assert body["tool_budget"]["tools_run"] == ["runtime_status"]
    assert "runtime_status" in body["tool_budget"]["tools_considered"]
    assert body["tool_budget"]["result_sizes"][0] > 0
    assert body["budget_report"]["tools"]["count"] >= 1
    assert body["budget_report"]["tools"]["run"] == 1
    assert body["budget_report"]["tool_budget"]["tools_run"] == ["runtime_status"]
    assert body["cognitive"]["tools_executed"][0]["tool"] == "runtime_status"
    assert body["tool_trace"][0]["status"] == "success"

    from modules.capability_registry import get_capability_registry
    get_capability_registry().flush_audit(timeout=2.0)
    connection = sqlite3.connect(str(isolated_chat / "capability_registry.db"))
    try:
        turn_rows = connection.execute(
            "SELECT detail FROM audit_events WHERE event='core.chat.turn'"
        ).fetchall()
        tool_rows = connection.execute(
            "SELECT subject, outcome FROM audit_events WHERE event='core.chat.tool'"
        ).fetchall()
    finally:
        connection.close()
    assert len(turn_rows) == 1
    detail = json.loads(turn_rows[0][0])
    assert detail["tool_calls"][0]["tool"] == "runtime_status"
    assert detail["tool_budget"]["tools_run"] == ["runtime_status"]
    assert tool_rows == [(request_id, "success")]

    traces = list((isolated_chat / "traces").glob("*.jsonl"))
    assert traces
    records = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    record = records[-1]
    assert record["correlation_id"] == request_id
    assert record["tool_events"][0]["tool"] == "runtime_status"
    assert record["assembler"]["budget_report"]["tool_budget"]["tools_run"] == ["runtime_status"]


def test_chat_tool_failure_still_returns_normal_reply_with_note(isolated_chat, monkeypatch):
    loop = _FakeLoop()
    completion = _wire_chat(monkeypatch, loop, [
        {"choices": [{"message": {"content": "I think I should check something."}}]},
        {"choices": [{"message": {"content": "Here is the normal reply."}}],
         "model": "qwen-test"},
    ])
    result = TestClient(server.app).post("/chat", json={
        "text": "What is the system status?", "model": "niblit", "request_id": "e" * 32,
    })
    assert result.status_code == 200
    body = result.json()
    assert "Here is the normal reply." in body["reply"]
    assert "Tool step failed" in body["reply"]
    assert body["tool_budget"]["stop_reason"] == "parse_error"
    assert body["tool_budget"]["tools_run"] == []
    assert loop.calls == []
    assert completion.call_count == 2


def test_plain_chat_does_not_run_tool_round(isolated_chat, monkeypatch):
    loop = _FakeLoop()
    completion = _wire_chat(monkeypatch, loop, [
        {"choices": [{"message": {"content": "Hello there."}}], "model": "qwen-test"},
    ])
    result = TestClient(server.app).post("/chat", json={
        "text": "hello", "model": "niblit", "request_id": "f" * 32,
    })
    assert result.status_code == 200
    body = result.json()
    assert body["reply"] == "Hello there."
    assert body["tool_trace"] == []
    assert body["tool_budget"] is None
    assert loop.calls == []
    assert completion.call_count == 1


def test_stream_tool_turn_carries_tool_budget_and_trace(isolated_chat, monkeypatch):
    loop = _FakeLoop(result={"status": "ok"})
    _wire_chat(monkeypatch, loop, [
        {"choices": [{"message": {"content": '{"tool":"runtime_status","arguments":{}}'}}]},
        {"choices": [{"message": {"content": '{"tool":null,"arguments":{}}'}}]},
        {"choices": [{"message": {"content": "The runtime is ok."}}], "model": "qwen-test"},
    ])
    request_id = "1" * 32
    result = TestClient(server.app).post("/chat/stream", json={
        "text": "What is the system status?", "model": "niblit", "request_id": request_id,
    })
    assert result.status_code == 200
    assert '"tool_budget"' in result.text
    assert "runtime_status" in result.text
    traces = list((isolated_chat / "traces").glob("*.jsonl"))
    assert traces
    records = [json.loads(line) for line in traces[0].read_text(encoding="utf-8").splitlines() if line.strip()]
    record = records[-1]
    assert record["correlation_id"] == request_id
    assert record["tool_events"][0]["tool"] == "runtime_status"
    assert record["assembler"]["budget_report"]["tool_budget"]["tools_run"] == ["runtime_status"]



def test_command_grammar_loop_reads_and_uses_call_form(isolated_chat):
    loop = _FakeLoop(result={"path": "README.md", "content": "hi"})
    result = run_chat_tool_round(
        "read README.md",
        generate=_generate_from(["read README.md", "none"]),
        request_id="f" * 32, loop_getter=lambda: loop, timeout_seconds=1.0,
    )
    assert result["tool_budget"]["stop_reason"] == "no_tool"
    assert loop.calls == [("workspace_read", {"path": "README.md"})]
    assert result["tool_trace"][0]["call_form"] == "chat_command"
    assert result["tool_trace"][0]["status"] == "success"
    assert result["note"] == ""


def test_command_grammar_loop_run_needs_approval(isolated_chat):
    loop = _FakeLoop(status="authorization_required",
                     error="Layer 8 policy denied this capability: approval_required")
    result = run_chat_tool_round(
        "run git status",
        generate=_generate_from(["run git status"]),
        request_id="g" * 32, loop_getter=lambda: loop, timeout_seconds=1.0,
    )
    assert loop.calls == [("mcp_desktop_run_bounded_command",
                           {"command_id": "workspace_command", "argv": ["git status"]})]
    trace = result["tool_trace"][0]
    assert trace["call_form"] == "chat_command"
    assert trace["status"] == "authorization_required"
    assert "approval_required" in trace["error"]
    assert "Core needs your approval" in result["note"] and "git status" in result["note"]
    assert result["receipts"] == []


def test_command_grammar_refusals_write_trace_and_audit_without_calling_loop(isolated_chat):
    cases = (
        ("frobnicate file", "unknown_command", "Unknown command: frobnicate."),
        ("read", "usage_error", "Usage: read <path>."),
        ("read ../secret.txt", "invalid_arguments",
         "Refused: paths must stay inside the workspace."),
    )
    loop = _FakeLoop()
    for index, (line, reason, text) in enumerate(cases):
        result = run_chat_tool_round(
            line, generate=_generate_from([line]),
            request_id=f"{index:032d}", loop_getter=lambda: loop, timeout_seconds=1.0,
        )
        assert loop.calls == [], line
        assert result["tool_budget"]["stop_reason"] == reason, line
        assert text in result["note"], line
        trace = result["tool_trace"][0]
        assert trace["status"] == "rejected" and trace["call_form"] == "chat_command"
        assert trace["tool"] == "command_line" and trace["error"] == reason

    from modules.capability_registry import get_capability_registry
    registry = get_capability_registry()
    registry.flush_audit(timeout=2.0)
    connection = sqlite3.connect(str(isolated_chat / "capability_registry.db"))
    try:
        rows = connection.execute(
            "SELECT event, subject, outcome FROM audit_events WHERE event='core.chat.tool'"
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 3
    assert all(row[0] == "core.chat.tool" and row[2] == "rejected" for row in rows)


def test_command_grammar_tool_error_surfaces_refusal_text(isolated_chat):
    loop = _FakeLoop(result={"error": "not_found", "path": "missing.md"})
    result = run_chat_tool_round(
        "read missing.md",
        generate=_generate_from(["read missing.md"]),
        request_id="h" * 32, loop_getter=lambda: loop, timeout_seconds=1.0,
    )
    assert loop.calls == [("workspace_read", {"path": "missing.md"})]
    assert result["note"] == "Refused: not_found."
    assert result["tool_trace"][0]["status"] == "error"
