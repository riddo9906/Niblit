"""Phase 1 tests for the one Niblit agent harness registry and shared workspace.

Covers: registry contract and no inline secrets; selection, persistence and
validation; tool exposure per harness (subset of the governed loop); local
inference transport injection into the ONE LlmToolLoop; approval behaviour on
the one approval store (approval_required -> issue -> approve -> single use);
shared workspace, roadmap, memory scope and harness run wiring.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from modules import approval_authority, shared_workspace, workspace_selection
from modules import core_tool_runtime as ctr
from modules import harness_registry as hr
from modules import harness_runtime as hrun
from modules.core_tool_runtime import build_governed_tool_loop, command_scope, reset_governed_tool_loop
from modules.workspace_tools import workspace_context


AGENT = {
    "principal_id": "agent.niblit",
    "role": "niblit.engineering_operator",
    "client_id": "niblit.core.agent",
    "scopes": ["niblit.read", "niblit.tasks.write", "niblit.engineering",
               "niblit.research.write", "niblit.collab"],
    "workspaces": ["chat", "code", "planning"],
    "auth_method": "core_agent",
    "initiated_by": "human.local_operator",
}


@pytest.fixture(autouse=True)
def _reset_singleton():
    reset_governed_tool_loop()
    yield
    reset_governed_tool_loop()


@pytest.fixture
def shared_jail(tmp_path, monkeypatch):
    """A temp shared workspace mapped onto the niblit-workspace root."""
    root = tmp_path / "NiblitAIOS"
    ws = root / "workspace"
    ws.mkdir(parents=True)
    (root / "repo").mkdir()
    monkeypatch.setattr(workspace_selection, "ROOTS", {
        root_id: root for root_id in workspace_selection.ROOTS
    })
    monkeypatch.setitem(workspace_selection.ROOTS, "niblit-workspace", ws)
    monkeypatch.setenv("NIBLIT_WORKSPACE_ROOT", str(ws))
    monkeypatch.setenv("NIBLIT_MCP_DESKTOP_ROOTS", str(ws))
    monkeypatch.delenv("NIBLIT_MCP_CLIENT_PROFILE", raising=False)
    from modules import mcp_desktop_tools as mdt
    monkeypatch.setattr(mdt, "_audit", lambda *a, **k: True)
    return ws


@pytest.fixture
def approvals(tmp_path, monkeypatch):
    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *a, **k: True)


# ── registry contract ────────────────────────────────────────────────────────

def test_registry_contract_lists_five_harnesses_without_inline_secrets():
    config = hr.load_config()
    assert config["contract"] == "niblit.agent-harness/1"
    assert set(config["harnesses"]) == {"local", "freebuff", "antigravity", "codex", "claude-code"}
    for harness_id, harness in config["harnesses"].items():
        assert harness["enabled"] is True
        assert harness["execution"] in {"core_governed_loop", "core_codex_cli",
                                        "core_antigravity_cli", "core_freebuff_cli",
                                        "desktop_client_via_niblit_mcp"}
        assert harness["shared"]["workspace"] is True
        assert harness["shared"]["collab_room"] == "agent-collab"
        assert harness["shared"]["roadmap"] == "ROADMAP.md"
        if harness["kind"] == "external_agent":
            assert harness["execution"] in {"desktop_client_via_niblit_mcp", "core_codex_cli",
                                            "core_antigravity_cli", "core_freebuff_cli"}
            assert harness.get("credentials_file") in (None, *[harness["credentials_file"]])
            assert "recommended_profile" in harness
        text = json.dumps(harness).lower()
        for marker in ("bearer ", "sk-", "password", "secret=", "token="):
            assert marker not in text, f"{harness_id} must not hold inline secrets"
        for key in ("api_key", "secret", "password", "token", "credentials"):
            assert key not in harness, f"{harness_id} must reference credentials by file only"
    assert config["harnesses"]["local"]["tool_surface"] == "shared_agent_v1"


def test_tool_surface_is_subset_of_governed_loop_capabilities():
    loop = build_governed_tool_loop(lambda: None)
    surface = hr.resolve_tool_surface("shared_agent_v1")
    assert "mcp_desktop_run_bounded_command" in surface
    assert {"workspace_read", "workspace_write", "memory_map", "memory_remember"} <= set(surface)
    missing = set(surface) - set(loop.allowed_tool_names())
    assert not missing, f"surface lists tools the governed loop does not register: {missing}"
    schemas = loop.tool_schemas(surface)
    assert [item["function"]["name"] for item in schemas] == surface


def test_local_model_tiering_and_ceiling():
    limits = {"chat_max_params_b": 4, "hard_max_params_b": 8}
    assert hr.model_param_b("qwen2.5-coder-3b") == 3.0
    assert hr.model_param_b("llama3.2-1b") == 1.0
    assert hr.model_param_b("qwen3:8b") == 8.0
    assert hr.model_param_b("unknown") is None
    assert hr.model_tier(3.0, limits) == "chat"
    assert hr.model_tier(8.0, limits) == "hard"
    assert hr.model_tier(14.0, limits) == "above_ceiling"
    assert hr.model_tier(None, limits) == "unknown"


# ── selection ────────────────────────────────────────────────────────────────

def _fake_probe():
    return {
        "schema": "niblit.agent-harness.models/1",
        "default_model": "qwen2.5-coder-3b",
        "limits": {"chat_max_params_b": 4, "hard_max_params_b": 8},
        "models": [
            {"id": "qwen2.5-coder-3b", "harness": "local", "params_b": 3.0, "tier": "chat",
             "available": True, "capabilities": {"chat": True, "tools": True},
             "routes": [{"backend": "managed_llamacpp", "transport": "core_loop_default",
                         "endpoint": "http://127.0.0.1:8791", "available": True}]},
            {"id": "qwen3:8b", "harness": "local", "params_b": 8.0, "tier": "hard",
             "available": True, "capabilities": {"chat": True},
             "routes": [{"backend": "ollama", "transport": "local_inference_layer",
                         "endpoint": "http://127.0.0.1:11435", "available": True}]},
            {"id": "qwen3:14b", "harness": "local", "params_b": 14.0, "tier": "above_ceiling",
             "available": True, "capabilities": {"chat": True},
             "routes": [{"backend": "ollama", "transport": "local_inference_layer",
                         "endpoint": "http://127.0.0.1:11435", "available": True}]},
            {"id": "dead-model-1b", "harness": "local", "params_b": 1.0, "tier": "chat",
             "available": False, "capabilities": {"chat": True}, "routes": []},
        ],
        "sources": {},
    }


def test_select_local_harness_persists_and_validates(tmp_path, monkeypatch, shared_jail):
    monkeypatch.setenv("NIBLIT_HARNESS_SELECTION_FILE", str(tmp_path / "selection.json"))

    async def fake_probe(path=None):
        return _fake_probe()

    monkeypatch.setattr(hr, "probe_local_models", fake_probe)
    from modules import codex_harness
    monkeypatch.setattr(codex_harness, "probe_codex", lambda **kwargs: {
        "available": True, "reason": None, "model": "gpt-5.6-luna", "version": "codex-cli test"})
    record = asyncio.run(hr.select_harness("local", "qwen2.5-coder-3b"))
    assert record["harness"] == "local" and record["model"] == "qwen2.5-coder-3b"
    assert record["runnable_from_core"] is True and record["tier"] == "chat"
    stored = hr.current_selection()
    assert stored["harness"] == "local" and stored["model"] == "qwen2.5-coder-3b"
    assert stored["shared"]["workspace_root"] == str(shared_jail.resolve())
    assert stored["shared"]["contract"] == "niblit.shared-workspace/1"

    # Default model applies when none is named.
    defaulted = asyncio.run(hr.select_harness("local"))
    assert defaulted["model"] == "qwen2.5-coder-3b"

    with pytest.raises(hr.HarnessRegistryError) as exc:
        asyncio.run(hr.select_harness("unknown-harness"))
    assert exc.value.code == "unknown_harness"

    with pytest.raises(hr.HarnessRegistryError) as exc:
        asyncio.run(hr.select_harness("local", "model-that-does-not-exist-1b"))
    assert exc.value.code == "model_not_found"

    with pytest.raises(hr.HarnessRegistryError) as exc:
        asyncio.run(hr.select_harness("local", "qwen3:14b"))
    assert exc.value.code == "model_above_local_ceiling"

    with pytest.raises(hr.HarnessRegistryError) as exc:
        asyncio.run(hr.select_harness("local", "dead-model-1b"))
    assert exc.value.code == "model_unavailable"

    with pytest.raises(hr.HarnessRegistryError) as exc:
        asyncio.run(hr.select_harness("codex", "some-model"))
    assert exc.value.code == "model_not_found"

    external = asyncio.run(hr.select_harness("codex"))
    assert external["harness"] == "codex"
    assert external["model"] == "gpt-5.6-luna"
    assert external["chat_model_id"] == "codex/gpt-5.6-luna"
    assert external["runnable_from_core"] is True
    assert external["execution"] == "core_codex_cli"
    assert hr.current_selection()["harness"] == "codex"


def test_external_detection_is_honest_about_missing_niblit_mcp(tmp_path):
    claude = tmp_path / "claude.json"
    claude.write_text(json.dumps({"mcpServers": {"desktop-commander": {"command": "x"}}}),
                      encoding="utf-8")
    result = hr.detect_external({"config_file": str(claude), "detect": "claude_mcp_json"})
    assert result["config_found"] is True
    assert result["niblit_mcp_configured"] is False
    assert result["status"] == "client_found_mcp_not_configured"
    assert "desktop-commander" in result["detail"]

    codex = tmp_path / "config.toml"
    codex.write_text('[mcp_servers.niblit_mcp]\nenabled = true\nurl = "https://example.invalid/mcp"\n',
                     encoding="utf-8")
    result = hr.detect_external({"config_file": str(codex), "detect": "codex_toml"})
    assert result["niblit_mcp_configured"] is True
    assert result["status"] == "configured"
    assert result["endpoint"] == "https://example.invalid/mcp"

    missing = hr.detect_external({"config_file": str(tmp_path / "nope.json"),
                                  "detect": "claude_mcp_json"})
    assert missing["status"] == "client_not_found"


def test_list_harnesses_exposes_tools_and_shared_definition(tmp_path, monkeypatch, shared_jail):
    monkeypatch.setenv("NIBLIT_HARNESS_SELECTION_FILE", str(tmp_path / "selection.json"))

    async def fake_probe(path=None):
        return _fake_probe()

    monkeypatch.setattr(hr, "probe_local_models", fake_probe)
    from modules import codex_harness, antigravity_harness, freebuff_harness
    monkeypatch.setattr(codex_harness, "probe_codex", lambda **kwargs: {
        "available": True, "reason": None, "model": "gpt-5.6-luna", "version": "codex-cli test"})
    monkeypatch.setattr(antigravity_harness, "probe_antigravity", lambda **kwargs: {
        "available": False, "reason": "binary_not_found", "models": [], "mcp_tools_cached": False,
        "chat_model_id": "antigravity/gemini-helium-low"})
    monkeypatch.setattr(freebuff_harness, "probe_freebuff", lambda **kwargs: {
        "available": False, "runnable": False, "reason": "freebuff_desktop_not_running",
        "desktop_running": False, "cli_found": False, "models": ["efficient"],
        "chat_model_id": "freebuff/efficient"})
    listing = asyncio.run(hr.list_harnesses(probe=True))
    assert listing["contract"] == "niblit.agent-harness/1"
    by_id = {item["id"]: item for item in listing["harnesses"]}
    assert by_id["local"]["status"] == "available"
    assert by_id["local"]["runnable_from_core"] is True
    assert by_id["local"]["tool_exposure"]["tools"] == hr.resolve_tool_surface("shared_agent_v1")
    assert by_id["local"]["available_models"] == [m["id"] for m in _fake_probe()["models"] if m["available"]]
    for harness_id in ("freebuff", "antigravity", "claude-code"):
        entry = by_id[harness_id]
        assert entry["runnable_from_core"] is False
        assert entry["tool_exposure"]["mode"] == "niblit_mcp_profile"
        if harness_id == "claude-code":
            assert entry["status"] in {"configured", "client_found_mcp_not_configured",
                                       "client_not_found", "config_unreadable"}
        elif harness_id == "antigravity":
            assert entry["status"] == "binary_not_found"
            assert entry["recommended_profile"] == "antigravity.user"
        else:
            assert entry["status"] == "freebuff_desktop_not_running"
            assert entry["recommended_profile"] == "freebuff.user"
        assert entry["shared"]["contract"] == "niblit.shared-workspace/1"
    codex = by_id["codex"]
    assert codex["runnable_from_core"] is True
    assert codex["status"] == "available"
    assert codex["available_models"] == ["gpt-5.6-luna"]
    assert codex["models"][0]["chat_model_id"] == "codex/gpt-5.6-luna"
    assert codex["tool_exposure"]["mode"] == "niblit_mcp_profile"
    assert listing["shared"]["collab"]["room_id"] == "agent-collab"


# ── shared workspace, roadmap and memory ────────────────────────────────────

def test_shared_workspace_seeds_roadmap_once_and_describes_memory_scope(shared_jail, monkeypatch):
    monkeypatch.setenv("NIBLIT_MEMORY_LAB_NAMESPACE", "desktop")
    monkeypatch.setenv("NIBLIT_MEMORY_LAB_PRINCIPAL", "desktop_operator")
    first = shared_workspace.describe(ensure=True)
    roadmap = shared_jail / "ROADMAP.md"
    assert roadmap.is_file()
    assert first["roadmap"]["created"] is True
    assert first["roadmap"]["path"] == str(roadmap)
    assert first["workspace_id"] == "chat" and first["root_id"] == "niblit-workspace"
    assert first["workspace_root"] == str(shared_jail.resolve())
    assert first["memory"]["scope"] == {"namespace": "desktop", "principal": "desktop_operator"}
    assert first["memory"]["provenance_required"] is True
    assert "Shared Agent Roadmap" in roadmap.read_text(encoding="utf-8")

    roadmap.write_text("# edited by an agent\n", encoding="utf-8")
    second = shared_workspace.describe(ensure=True)
    assert second["roadmap"]["created"] is False
    assert roadmap.read_text(encoding="utf-8") == "# edited by an agent\n"

    monkeypatch.setenv("NIBLIT_MEMORY_LAB_NAMESPACE", "team-x")
    assert shared_workspace.memory_scope()["namespace"] == "team-x"

    from modules.agent_collab_room import DEFAULT_ROOM_ID, COLLAB_SCOPE
    assert shared_workspace.COLLAB_ROOM_ID == DEFAULT_ROOM_ID
    assert shared_workspace.COLLAB_SCOPE == COLLAB_SCOPE


def test_shared_memory_scope_defaults_without_env(monkeypatch):
    monkeypatch.delenv("NIBLIT_MEMORY_LAB_NAMESPACE", raising=False)
    monkeypatch.delenv("NIBLIT_MEMORY_LAB_PRINCIPAL", raising=False)
    assert shared_workspace.memory_scope() == {"namespace": "desktop",
                                               "principal": "desktop_operator"}


# ── one loop with injectable local inference ────────────────────────────────

def test_loop_chat_uses_injected_inference_and_keeps_governance(shared_jail, approvals, monkeypatch):
    loop = build_governed_tool_loop(lambda: None)
    surface = hr.resolve_tool_surface("shared_agent_v1")
    tools = loop.tool_schemas(surface)
    monkeypatch.setenv("NIBLIT_CHAT_TOOL_TOP_K", "12")
    state = {"calls": []}

    def fake_inference(payload):
        state["calls"].append(payload)
        if payload.get("tools") and len(state["calls"]) == 1:
            offered = {t["function"]["name"] for t in payload["tools"]}
            assert "mcp_desktop_run_bounded_command" in offered
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_1", "type": "function", "function": {
                    "name": "mcp_desktop_run_bounded_command",
                    "arguments": json.dumps({"command_id": "python_version"}),
                }}],
            }, "finish_reason": "tool_calls"}]}
        return {"choices": [{"message": {"role": "assistant",
                                         "content": "Waiting for approval."},
                             "finish_reason": "stop"}]}

    with workspace_context("chat"):
        with command_scope(workspace_id="chat", actor_id="agent.niblit",
                           request_id="rid-harness-loop", principal_context=AGENT):
            outcome = loop.chat(
                messages=[{"role": "user", "content": "Run python_version"}],
                model="qwen2.5-coder-3b",
                prebuilt_messages=[
                    {"role": "system", "content": "system"},
                    {"role": "user", "content": "Run python_version"},
                ],
                tools=tools,
                request_id="rid-harness-loop",
                single_pass_native=True,
                inference=fake_inference,
            )
    assert state["calls"], "loop must call the injected inference, not the Cloud endpoint"
    assert all("model" in call and "messages" in call for call in state["calls"])
    trace = outcome.get("trace") or []
    assert trace, "governed loop must record the tool attempt"
    entry = next(item for item in trace if item.get("tool") == "mcp_desktop_run_bounded_command")
    assert entry["status"] == "authorization_required"
    assert "approval_required" in str(entry.get("error") or "")
    assert entry.get("arguments") == {"command_id": "python_version"}


def test_single_approval_store_gates_then_runs_command_once(shared_jail, approvals, monkeypatch):
    loop = build_governed_tool_loop(lambda: None)
    from modules import agent_tool_approval as ata
    pending: dict = {}
    lock = __import__("threading").RLock()
    trace = [{"tool": "mcp_desktop_run_bounded_command", "status": "authorization_required",
              "error": "Layer 8 policy denied this capability: approval_required",
              "arguments": {"command_id": "python_version"}, "workspace_id": "chat"}]
    with workspace_context("chat"):
        ata.register_pending_approvals(
            "rid-approval", trace, pending, lock,
            ctr.GOVERNED_COMMAND_METADATA, ctr.COMMAND_PERMISSION_ACTIONS,
            ttl_seconds=120, principal_context=AGENT, default_workspace_id="chat",
            )
        assert len(pending) == 1
        item = next(iter(pending.values()))
        approval_id = item["core_approval_id"]
        assert item["approval_tool_name"] == "desktop_run_bounded_command"
        assert trace[0]["approval_id"] == approval_id

        approval_authority.approve_approval(
            approval_id=approval_id,
            principal_id=AGENT["principal_id"],
            tool_name=item["approval_tool_name"],
            workspace_root=item["workspace_root"],
            action=item["action_binding"],
            approved_by="human.local_operator",
            approver_role="niblit.operator",
            channel="operator_ui",
        )
        with command_scope(workspace_id="chat", actor_id="agent.niblit",
                           request_id="rid-approval", principal_context=AGENT,
                           approval_id=approval_id):
            first = loop.invoke("mcp_desktop_run_bounded_command",
                                {"command_id": "python_version"})
        assert first["status"] == "success", first
        assert first["result"]["ok"] is True
        assert first["result"]["command_id"] == "python_version"
        assert first["result"]["exit_code"] == 0
        assert "Python" in first["result"]["stdout"]

        with command_scope(workspace_id="chat", actor_id="agent.niblit",
                           request_id="rid-approval", principal_context=AGENT,
                           approval_id=approval_id):
            replay = loop.invoke("mcp_desktop_run_bounded_command",
                                 {"command_id": "python_version"})
        assert replay["status"] == "authorization_required"
        assert "approval_replayed" in str(replay.get("error") or "")
    assert not (shared_jail / "ROADMAP.md").exists()


def test_loop_chat_surfaces_handler_issued_shared_edit_approval(shared_jail, approvals, monkeypatch):
    import threading
    from modules import agent_tool_approval as ata
    from modules import shared_workspace_edit as swe

    monkeypatch.setattr(swe, "_audit", lambda *a, **k: True)
    docs = shared_jail / "docs"
    docs.mkdir()
    target = docs / "guide.md"
    target.write_text("before\n", encoding="utf-8")
    loop = build_governed_tool_loop(lambda: None)
    calls = []

    def fake_inference(payload):
        calls.append(payload)
        if len(calls) == 1:
            return {"choices": [{"message": {
                "role": "assistant", "content": None,
                "tool_calls": [{"id": "call_edit", "type": "function", "function": {
                    "name": "shared_edit",
                    "arguments": json.dumps({
                        "path": "docs/guide.md", "old_text": "before",
                        "new_text": "after", "approval_id": "",
                    }),
                }}],
            }, "finish_reason": "tool_calls"}]}
        return {"choices": [{"message": {"role": "assistant",
                                         "content": "Waiting for approval."},
                             "finish_reason": "stop"}]}

    with workspace_context("chat"):
        with command_scope(workspace_id="chat", actor_id=AGENT["principal_id"],
                           request_id="rid-handler-approval", principal_context=AGENT):
            outcome = loop.chat(
                messages=[{"role": "user", "content": "Edit docs/guide.md"}],
                model="qwen2.5-coder-3b",
                prebuilt_messages=[
                    {"role": "system", "content": "system"},
                    {"role": "user", "content": "Edit docs/guide.md"},
                ],
                tools=[swe.SHARED_EDIT_SCHEMA],
                request_id="rid-handler-approval",
                single_pass_native=True,
                inference=fake_inference,
            )
    entry = next(item for item in outcome["trace"] if item["tool"] == "shared_edit")
    assert entry["status"] == "authorization_required"
    assert entry["approval_source"] == "handler"
    approval_id = entry["approval_id"]
    assert approval_id.startswith("niblit-apr-")
    assert target.read_text(encoding="utf-8") == "before\n"

    pending = {}
    ata.register_pending_approvals(
        "rid-handler-approval", [entry], pending, threading.RLock(),
        ctr.GOVERNED_COMMAND_METADATA, ctr.COMMAND_PERMISSION_ACTIONS,
        principal_context=AGENT, default_workspace_id="chat",
    )
    assert list(pending) == [approval_id]
    item = pending[approval_id]
    assert item["arguments"]["approval_id"] == approval_id
    assert approval_authority.pending_agent_tool_approvals(("niblit_shared_edit",))[0]["approval_id"] == approval_id
    approval_authority.approve_approval(
        approval_id=item["core_approval_id"],
        principal_id=item["principal_id"],
        tool_name=item["approval_tool_name"],
        workspace_root=item["workspace_root"],
        action=item["action_binding"],
        approved_by="human.local_operator", approver_role="niblit.operator",
        channel="operator_ui",
    )
    with workspace_context("chat"):
        with command_scope(workspace_id="chat", actor_id=AGENT["principal_id"],
                           request_id="rid-handler-approval", principal_context=AGENT,
                           approval_id=item["core_approval_id"]):
            applied = loop.invoke("shared_edit", item["arguments"])
    assert applied["status"] == "success", applied
    assert target.read_text(encoding="utf-8") == "after\n"


def test_local_inference_transport_adapts_layer_chat(monkeypatch):
    captured = {}

    class FakeLayer:
        async def chat(self, **kwargs):
            captured.update(kwargs)
            return {
                "id": "chatcmpl-1", "model": "qwen3:8b", "backend": "ollama",
                "finish_reason": "tool_calls",
                "message": {"role": "assistant", "content": "",
                            "tool_calls": [{"id": "c1", "type": "function",
                                            "function": {"name": "workspace_read",
                                                         "arguments": "{\"path\": \"ROADMAP.md\"}"}}]},
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            }

    import modules.local_inference as li
    monkeypatch.setattr(li, "get_layer", lambda: FakeLayer())
    transport = hrun.local_inference_transport(backend="ollama")
    result = transport({"model": "qwen3:8b", "messages": [{"role": "user", "content": "hi"}],
                        "tools": [{"type": "function", "function": {"name": "workspace_read"}}],
                        "max_tokens": 64})
    assert captured["body"]["backend"] == "ollama"
    assert captured["body"]["tools"][0]["function"]["name"] == "workspace_read"
    assert captured["body"]["stream"] is False
    choice = result["choices"][0]
    assert choice["message"]["tool_calls"][0]["function"]["name"] == "workspace_read"
    assert result["backend"] == "ollama" and result["model"] == "qwen3:8b"


# ── harness runtime end to end with a fake loop ─────────────────────────────

class FakeLoop:
    def __init__(self):
        self.received = None

    def allowed_tool_names(self):
        return hr.resolve_tool_surface("shared_agent_v1")

    def tool_schemas(self, names):
        return [{"type": "function", "function": {"name": name, "parameters": {
            "type": "object", "properties": {}}}} for name in names]

    def chat(self, **kwargs):
        self.received = kwargs
        return {"text": "Fake local model reply.", "trace": [], "receipts": []}


def test_run_task_wires_selected_harness_shared_prompt_and_tools(tmp_path, monkeypatch, shared_jail):
    monkeypatch.setenv("NIBLIT_HARNESS_SELECTION_FILE", str(tmp_path / "selection.json"))
    monkeypatch.setenv("NIBLIT_MEMORY_LAB_ENABLED", "0")
    monkeypatch.setenv("NIBLIT_CHAT_TOOL_TOP_K", "12")

    async def fake_probe(path=None):
        return _fake_probe()

    monkeypatch.setattr(hr, "probe_local_models", fake_probe)
    monkeypatch.setattr(hrun, "probe_local_models", fake_probe)
    fake = FakeLoop()
    monkeypatch.setattr(ctr, "get_governed_tool_loop", lambda core_getter=None: fake)
    asyncio.run(hr.select_harness("local", "qwen2.5-coder-3b"))

    result = hrun.run_task(task="Read the shared roadmap and summarise next steps.",
                           request_id="rid-run-1", principal_context=AGENT)
    assert result["contract"] == "niblit.harness-run/1"
    assert result["harness"] == "local" and result["model"] == "qwen2.5-coder-3b"
    assert result["reply"] == "Fake local model reply."
    assert result["workspace"]["workspace_id"] == "chat"
    assert result["workspace"]["workspace_root"] == str(shared_jail.resolve())
    assert result["shared"]["roadmap"]["path"] == str(shared_jail / "ROADMAP.md")
    assert result["tool_surface"]["tools"] == hr.resolve_tool_surface("shared_agent_v1")

    received = fake.received
    assert received is not None
    assert received["model"] == "qwen2.5-coder-3b"
    assert received["request_id"] == "rid-run-1"
    assert received["inference"] is None  # managed llama.cpp route uses the one Cloud endpoint
    offered = [t["function"]["name"] for t in received["tools"]]
    assert offered == result["tool_surface"]["tools"]
    system_text = "\n".join(str(m.get("content") or "") for m in received["prebuilt_messages"]
                            if m.get("role") == "system")
    assert any(m.get("role") == "system" for m in received["prebuilt_messages"])
    assert str(shared_jail.resolve()) in system_text
    assert "ROADMAP.md" in system_text
    assert "memory_map" in system_text and "agent-collab" in system_text


def test_run_task_rejects_external_harness_honestly(tmp_path, monkeypatch, shared_jail):
    monkeypatch.setenv("NIBLIT_HARNESS_SELECTION_FILE", str(tmp_path / "selection.json"))

    async def fake_probe(path=None):
        return _fake_probe()

    monkeypatch.setattr(hr, "probe_local_models", fake_probe)
    monkeypatch.setattr(hrun, "probe_local_models", fake_probe)
    from modules import freebuff_harness, antigravity_harness
    monkeypatch.setattr(freebuff_harness, "desktop_running", lambda: False)
    with pytest.raises(hrun.HarnessRunError) as exc:
        hrun.run_task(task="hello", harness_id="freebuff", principal_context=AGENT)
    assert exc.value.code == "freebuff_desktop_not_running"
    assert exc.value.status == 503
    monkeypatch.setattr(freebuff_harness, "desktop_running", lambda: True)
    monkeypatch.setattr(freebuff_harness, "find_freebuff_binary", lambda: None)
    with pytest.raises(hrun.HarnessRunError) as exc:
        hrun.run_task(task="hello", harness_id="freebuff", principal_context=AGENT)
    assert exc.value.code == "freebuff_cli_not_installed"
    assert exc.value.status == 503
    monkeypatch.setattr(antigravity_harness, "find_antigravity_binary", lambda: None)
    with pytest.raises(hrun.HarnessRunError) as exc:
        hrun.run_task(task="hello", harness_id="antigravity", principal_context=AGENT)
    assert exc.value.code == "antigravity_binary_not_found"
    assert exc.value.status == 503

    with pytest.raises(hrun.HarnessRunError) as exc:
        hrun.run_task(task="   ", harness_id="local", principal_context=AGENT)
    assert exc.value.code == "task_required"
