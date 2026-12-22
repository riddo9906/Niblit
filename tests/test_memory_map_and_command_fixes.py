"""Memory map pieces and the five live Core /chat command fixes."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

import server
from modules import access_approval_api, chat_tools, workspace_tools
from modules import workspace_map


@pytest.fixture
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


# ---------------------------------------------------------------------------
# P0 / portability
# ---------------------------------------------------------------------------

def test_workspace_selection_roots_are_derived_from_repo_not_fixed_machine(monkeypatch):
    from modules import workspace_selection
    monkeypatch.setenv("NIBLIT_WORKSPACE_ROOTS", json.dumps({
        "niblit-core": r"C:\somewhere\Niblit",
        "niblit-workspace": r"C:\somewhere\workspace",
        "not-a-root": r"C:\ignored",
    }))
    roots = workspace_selection._default_roots()
    assert str(roots["niblit-core"]) == r"C:\somewhere\Niblit"
    assert str(roots["niblit-workspace"]) == r"C:\somewhere\workspace"
    assert "not-a-root" not in roots
    assert roots["niblit-ui"].name == "niblit-ui"


# ---------------------------------------------------------------------------
# P3 bounded workspace readers and P5 workspace map
# ---------------------------------------------------------------------------

def test_workspace_readers_handle_json_html_and_csv(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_WORKSPACE_ROOT", str(tmp_path))
    (tmp_path / "data.json").write_text('{"name":"niblit","count":3}', encoding="utf-8")
    (tmp_path / "page.html").write_text(
        "<html><head><title>Desk page</title><style>x{}</style></head>"
        "<body><h1>Hello</h1><a href='/docs'>Docs</a><script>bad()</script></body></html>",
        encoding="utf-8")
    (tmp_path / "table.csv").write_text("name,value\nalpha,1\nbeta,2\n", encoding="utf-8")

    parsed = workspace_tools.read_workspace_json("data.json")
    assert parsed["data"]["name"] == "niblit" and parsed["keys"] == ["count", "name"]

    page = workspace_tools.read_workspace_html("page.html")
    assert page["title"] == "Desk page"
    assert "Hello" in page["text"] and "bad()" not in page["text"]
    assert page["links"] == [{"href": "/docs"}]

    table = workspace_tools.read_workspace_table("table.csv", max_rows=2)
    assert table["headers"] == ["name", "value"]
    assert table["rows"] == [["alpha", "1"]]
    assert table["truncated"] is True

    assert workspace_tools.read_workspace_json("missing.json") == {
        "error": "not_found", "path": "missing.json"}
    assert workspace_tools.read_workspace_html("data.json")["error"] == "html_file_required"
    assert workspace_tools.read_workspace_table("page.html")["error"] == "table_file_required"


def test_workspace_map_is_bounded_and_skips_secret_folders(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.md").write_text("# Guide\n## Install\n", encoding="utf-8")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n", encoding="utf-8")
    (tmp_path / ".env").write_text("KEY=secret", encoding="utf-8")
    (tmp_path / "notes").mkdir()
    (tmp_path / "notes" / "page.html").write_text(
        "<title>Notes</title><a href='x'>x</a>", encoding="utf-8")

    result = workspace_map.build_workspace_map(roots=[tmp_path], max_files=20)
    paths = {entry["path"] for entry in result["entries"]}
    assert "docs/guide.md" in paths and "notes/page.html" in paths
    assert ".git/config" not in paths and ".env" not in paths
    guide = next(item for item in result["entries"] if item["path"] == "docs/guide.md")
    assert guide["title"] == "Guide" and guide["headings"] == ["Guide", "Install"]
    assert result["files_scanned"] == 2 and result["truncated"] is False

    found = workspace_map.build_workspace_map(roots=[tmp_path], query="install")
    assert [item["path"] for item in found["entries"]] == ["docs/guide.md"]


def test_workspace_map_and_memory_tools_are_registered_in_core_runtime():
    from modules.core_tool_runtime import (
        COMMAND_PERMISSION_ACTIONS,
        GOVERNED_COMMAND_METADATA,
        WORKSPACE_FUNCTION_SCHEMAS,
    )
    for name in ("workspace_map", "memory_map", "memory_remember",
                 "workspace_read_json", "workspace_read_html", "workspace_read_table"):
        assert name in WORKSPACE_FUNCTION_SCHEMAS
        assert name in chat_tools.CHAT_TOOL_ALLOWLIST
    assert GOVERNED_COMMAND_METADATA["memory_map"]["side_effect_level"] == "read_only"
    assert GOVERNED_COMMAND_METADATA["memory_remember"]["requires_authorization"] is False
    assert COMMAND_PERMISSION_ACTIONS["memory_remember"] == "command.memory_remember"


# ---------------------------------------------------------------------------
# P1/P2/P4 memory desk note, map and kind filter
# ---------------------------------------------------------------------------

def test_memory_note_map_and_kind_filter_use_the_same_ledger(tmp_path, monkeypatch):
    from modules.memory_laboratory import web
    from modules.memory_laboratory.runtime import MemoryRuntime
    from test_memory_laboratory_gateway import Backend, gateway

    key = "test-local-tutor-key-not-a-real-secret-12345"
    desk_root = tmp_path / "desk"
    private = desk_root / "runtime/client-portal"
    private.mkdir(parents=True)
    (private / "gguf-api-key").write_text(key)
    runtime = MemoryRuntime(gateway(desk_root, Backend()))
    monkeypatch.setenv("NIBLIT_PORTAL_GGUF_KEY_FILE", str(private / "gguf-api-key"))
    app = web.create_app(runtime.gateway, root=desk_root, port=8772, runtime=runtime)
    desk = TestClient(app)
    headers = {"authorization": "Bearer " + key}

    saved = desk.post("/api/local-tutor/note", json={
        "request_id": "abc123-summary", "source": "chat_task_summary",
        "model": "qwen3-4b", "kind": "task_summary",
        "subject": "search workspace for niblit",
        "content": "Workspace search found the niblit match.",
        "sources": ["workspace_search"],
    }, headers=headers)
    assert saved.status_code == 200
    body = saved.json()
    assert body["stored"] is True and body["kind"] == "task_summary"
    assert body["verification"] == "unverified"
    runtime.tick()

    listed = TestClient(app).get("/api/records?kind=task_summary")
    assert listed.status_code == 200 and listed.json()["total"] == 1
    assert TestClient(app).get("/api/records?kind=workspace_note").json()["total"] == 0

    mapped = desk.post("/api/local-tutor/map", json={
        "query": "Workspace search found the niblit match", "limit": 5}, headers=headers)
    assert mapped.status_code == 200
    results = mapped.json()["results"]
    assert results and results[0]["kind"] == "task_summary"


def test_memory_desk_page_uses_configured_core_url_and_kind_filter(tmp_path, monkeypatch):
    from modules.memory_laboratory import web
    from modules.memory_laboratory.runtime import MemoryRuntime
    from test_memory_laboratory_gateway import Backend, gateway

    monkeypatch.setenv("NIBLIT_CORE_URL", "http://127.0.0.1:9999")
    g = gateway(tmp_path, Backend())
    app = web.create_app(g, root=tmp_path, runtime=MemoryRuntime(g))
    page = TestClient(app).get("/")
    assert page.status_code == 200
    assert "http://127.0.0.1:9999" in page.text
    assert "http://127.0.0.1:5000" not in page.text
    assert 'id="kind"' in page.text


# ---------------------------------------------------------------------------
# Failure 1 and 2: workspace search intent and refusal retry
# ---------------------------------------------------------------------------

def test_suggested_tool_line_maps_explicit_workspace_search_requests():
    assert chat_tools.suggested_tool_line("search the workspace for niblit") == "search niblit"
    assert chat_tools.suggested_tool_line(
        "use the workspace search command to find niblit") == "search niblit"
    assert chat_tools.suggested_tool_line("read") == ""
    assert chat_tools.suggested_tool_line("py app.py") == "py app.py"


def test_refusing_model_is_retried_then_calls_workspace_search(isolated_chat):
    loop = SimpleNamespace(
        calls=[], allowed_tool_names=lambda: list(chat_tools.CHAT_TOOL_ALLOWLIST),
        tool_schemas=lambda names: [{"type": "function", "function": {
            "name": name, "description": name, "parameters": {
                "type": "object", "properties": {}, "required": [],
                "additionalProperties": False}}} for name in names],
        prevalidate=lambda name, arguments: None,
        invoke=lambda name, arguments=None: (loop.calls.append((name, arguments)) or {
            "status": "success", "result": {"matches": [{"path": "docs/a.md"}]},
            "error": None, "duration_ms": 1.0}),
    )
    seen = []
    responses = iter(["I can't run commands.", "search niblit", "none"])

    def generate(messages, max_tokens=220):
        seen.append(messages)
        return {"choices": [{"message": {"content": next(responses)}}]}

    result = chat_tools.run_chat_tool_round(
        "use the workspace search command to find niblit",
        generate=generate, request_id="1" * 32, loop_getter=lambda: loop,
        timeout_seconds=1.0)
    assert loop.calls == [("workspace_search", {"query": "niblit"})]
    assert any("Reply with exactly this one command line" in item.get("content", "")
               for item in seen[1])
    assert result["tool_trace"][0]["tool"] == "workspace_search"
    assert result["tool_trace"][0]["status"] == "success"


def test_refusal_fallback_still_runs_the_governed_workspace_tool(isolated_chat):
    loop = SimpleNamespace(
        calls=[], allowed_tool_names=lambda: list(chat_tools.CHAT_TOOL_ALLOWLIST),
        tool_schemas=lambda names: [{"type": "function", "function": {
            "name": name, "description": name, "parameters": {
                "type": "object", "properties": {}, "required": [],
                "additionalProperties": False}}} for name in names],
        prevalidate=lambda name, arguments: None,
        invoke=lambda name, arguments=None: (loop.calls.append((name, arguments)) or {
            "status": "success", "result": {"matches": []}, "error": None,
            "duration_ms": 1.0}),
    )
    result = chat_tools.run_chat_tool_round(
        "search the workspace for niblit",
        generate=lambda messages, max_tokens=220: {
            "choices": [{"message": {"content": "I cannot run commands."}}]},
        request_id="2" * 32, loop_getter=lambda: loop, timeout_seconds=1.0)
    assert loop.calls == [("workspace_search", {"query": "niblit"})]
    assert result["tool_trace"][0]["call_form"] == "chat_command_suggested"


# ---------------------------------------------------------------------------
# Failure 3: py and explicit workspace commands use the chosen model's path
# ---------------------------------------------------------------------------

def test_chat_sync_routes_workspace_search_and_py_to_model_chat_tool_path(monkeypatch):
    monkeypatch.setattr(server, "get_core", lambda: object())
    calls = []
    monkeypatch.setattr(server, "_model_backed_chat",
                        lambda text, model=None, **kwargs: calls.append((text, model, kwargs)) or {"reply": "ok"})
    monkeypatch.setattr(server, "_answer_project_file_question",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("project route used")))

    for text in ("search the workspace for niblit",
                 "use the workspace search command to find niblit",
                 "py app.py", "run git status"):
        result = server._chat_sync(server.ChatBody(
            text=text, model="qwen3-4b", use_model=True, request_id="3" * 32))
        assert result == {"reply": "ok"}, text
    assert [item[1] for item in calls] == ["qwen3-4b"] * 4
    assert calls[2][0] == "py app.py"


# ---------------------------------------------------------------------------
# Failure 4: loopback operator context and visible approval tool name
# ---------------------------------------------------------------------------

def test_loopback_chat_without_origin_resolves_operator_context():
    request = SimpleNamespace(
        headers={"host": "127.0.0.1:8801"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    context = server._local_operator_principal_context(request)
    assert context is not None
    assert context["principal_id"] == "human.local_operator"
    agent = server._core_agent_principal_context(context)
    assert agent is not None and agent["principal_id"] == "agent.niblit"

    remote = SimpleNamespace(
        headers={"host": "10.0.0.5:8801"},
        client=SimpleNamespace(host="10.0.0.5"),
    )
    assert server._local_operator_principal_context(remote) is None
    foreign = SimpleNamespace(
        headers={"host": "127.0.0.1:8801", "origin": "https://evil.example"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    assert server._local_operator_principal_context(foreign) is None


def test_desktop_run_bounded_command_is_visible_in_agent_tool_approvals():
    assert "desktop_run_bounded_command" in access_approval_api.AGENT_TOOL_APPROVAL_NAMES


# ---------------------------------------------------------------------------
# Failure 5: tool error is reported; file content is never invented
# ---------------------------------------------------------------------------

def test_model_chat_reports_not_found_without_calling_the_model(monkeypatch):
    tool_trace = [{
        "tool_call_id": "chat_tool_1", "tool": "workspace_read",
        "arguments": {"path": "README.md"}, "status": "error",
        "call_form": "chat_command", "duration_ms": 1.0,
        "error": "not_found",
    }]
    monkeypatch.setattr(server, "_run_chat_tool_round", lambda *a, **k: {
        "tool_trace": tool_trace, "receipts": [], "observations": [],
        "tool_budget": {"tools_considered": ["workspace_read"], "tools_run": ["workspace_read"],
                        "result_sizes": [0], "rounds": 1, "stop_reason": "error"},
        "note": "Refused: not_found.",
    })
    monkeypatch.setattr(server, "memory", SimpleNamespace(add_exchange=lambda *a, **k: None))
    monkeypatch.setattr(server, "_openai_chat_completion",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("model was called")))

    result = server._model_backed_chat(
        "read README.md", "qwen3-4b", request_id="4" * 32)
    reply = result["reply"]
    assert "Tool failed" in reply and "not_found" in reply and "README.md" in reply
    assert "will not invent" in reply
    assert result["tool_trace"][0]["error"] == "not_found"


# ---------------------------------------------------------------------------
# P1/P4: request-id normalization and automatic task summary
# ---------------------------------------------------------------------------

def test_memory_request_id_normalizes_uuid_and_hashes_other_ids():
    import re
    uuid_like = "123e4567-e89b-12d3-a456-426614174000"
    assert server._normalized_memory_request_id(uuid_like) == "123e4567e89b12d3a456426614174000"
    hashed = server._normalized_memory_request_id("not-a-uuid")
    assert re.fullmatch(r"[a-f0-9]{32}", hashed)
    assert server._normalized_memory_request_id(hashed) == hashed


def test_completed_tool_task_saves_summary_without_approval(monkeypatch):
    calls = []

    class FakeBridge:
        def write_note(self, **kwargs):
            calls.append(kwargs)
            return {"id": "summary-id-1"}

    monkeypatch.setattr("modules.native_evidence_learning.NativeMemoryBridge", FakeBridge)
    response = {
        "reply": "The workspace contains docs/a.md.",
        "model": "qwen3-4b",
        "tool_trace": [{"tool": "workspace_search", "status": "success",
                        "arguments": {"query": "niblit"}}],
    }
    record_id = server._maybe_save_task_summary(
        "search the workspace for niblit", response, "5" * 32)
    assert record_id == "summary-id-1"
    assert calls[0]["kind"] == "task_summary"
    assert calls[0]["request_id"] == "5" * 32 + "-summary"
    assert calls[0]["content"] == "The workspace contains docs/a.md."
    assert response["saved_memory"]["record_id"] == "summary-id-1"
    assert response["saved_memory"]["label"] == "Saved to memory"
