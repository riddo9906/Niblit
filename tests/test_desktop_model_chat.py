from types import SimpleNamespace
from unittest.mock import Mock
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient


def test_configured_remote_model_is_advertised_exactly_without_claiming_connectivity(monkeypatch):
    import server
    import niblit_brain
    monkeypatch.setenv('OPENAI_API_KEY', 'test-key')
    monkeypatch.setenv('OPENAI_MODEL', 'gpt-4o-mini')
    cloud = SimpleNamespace(list_models=AsyncMock(return_value={'data':[{'id':'local-test'}]}))
    monkeypatch.setattr(niblit_brain, 'get_niblit_cloud_brain', lambda: cloud)
    result = TestClient(server.app).get('/v1/inference/models').json()
    assert result['data'][0]['id'] == 'local-test'
    remote = next(model for model in result['data'] if model['id'] == 'openai/gpt-4o-mini')
    assert remote['availability'] == 'configured_not_verified'
    assert 'test-key' not in str(result)


def test_greeting_uses_selected_model_but_core_commands_stay_local(monkeypatch):
    import server
    import niblit_brain
    from modules import llm_chat_memory

    core = SimpleNamespace(command_registry=SimpleNamespace(commands={}))
    runtime = Mock()
    runtime.dispatch_command.return_value = "actual Core status"
    cloud = Mock()
    cloud._request_json.return_value = {"model": "selected-local", "choices": [{"message": {"content": "Hello, how can I help?"}}]}
    cloud.chat_completion_sync.side_effect = lambda p: cloud._request_json("/v1/chat/completions", p)
    memory = Mock()
    memory.load_messages.return_value = []
    monkeypatch.setattr(server, "get_core", lambda: core)
    monkeypatch.setattr(server, "_get_unified_runtime", lambda: runtime)
    monkeypatch.setattr(niblit_brain, "get_niblit_cloud_brain", lambda: cloud)
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    client = TestClient(server.app)
    result = client.post('/chat', json={"text": "hi", "model": "selected-local", "use_model": True})
    assert result.status_code == 200
    assert result.json()["source"] == "cloud"
    assert cloud._request_json.call_args.args[1]["model"] == "selected-local"
    runtime.dispatch_command.assert_not_called()
    memory.add_exchange.assert_called_once_with(
        "hi", "Hello, how can I help?", model="selected-local", source="cloud")
    result = client.post('/chat', json={"text": "status", "model": "selected-local", "use_model": True})
    assert result.json()["reply"] == "actual Core status"
    runtime.dispatch_command.assert_called_once()
    assert cloud._request_json.call_count == 1


def test_model_failure_is_explicit_and_never_looks_like_a_knowledge_reply(monkeypatch):
    import server
    import niblit_brain
    from modules import llm_chat_memory

    memory = Mock()
    memory.load_messages.return_value = []
    cloud = Mock()
    cloud._request_json.side_effect = RuntimeError("private upstream detail")
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(command_registry=None))
    monkeypatch.setattr(niblit_brain, "get_niblit_cloud_brain", lambda: cloud)
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    result = TestClient(server.app).post('/chat', json={"text": "hi", "model": "local", "use_model": True})
    assert result.status_code == 502
    assert "private upstream detail" not in result.text
    memory.add_exchange.assert_not_called()

@pytest.mark.parametrize("model", ["niblit", "openai/gpt-4o-mini"])
@pytest.mark.parametrize("text", [
    "Create a spreadsheet template for a weekly training schedule in the designated workspace.",
    "create a spreadsheet template for a weekly traing schedule in the designated workpace",
    "Create a weekly trading schedule spreadsheet",
    "Create a weekly study schedule",
])
def test_artifact_intents_enter_governed_chat_route(monkeypatch, text, model):
    import server

    core = SimpleNamespace(command_registry=None)
    calls = []
    monkeypatch.setattr(server, "get_core", lambda: core)
    monkeypatch.setattr(
        server, "_run_governed_agent_chat",
        lambda selected_core, prompt, model, workspace_id=None, request_id=None,
               principal_context=None: (
            calls.append((selected_core, prompt, model, workspace_id, request_id))
            or {"reply": "governed", "tool_trace": []}
        ),
    )

    result = server._chat_sync(server.ChatBody(
        text=text, model=model, use_model=True, workspace_id="chat"
    ))

    assert result["reply"] == "governed"
    expected_model = None if model == "niblit" else model
    assert calls == [(core, text, expected_model, "chat", None)]


def test_governed_chat_registers_one_time_approval_for_artifact_mutation(monkeypatch):
    import server
    from modules import core_tool_runtime

    core = SimpleNamespace()
    fake = SimpleNamespace(chat=lambda **kwargs: {
        "text": "Waiting for operator approval.",
        "trace": [{
            "tool_call_id": "call-write",
            "tool": "workspace_write_spreadsheet",
            "arguments": {"path": "approval_test.xlsx", "headers": ["Day"], "rows": []},
            "status": "authorization_required",
            "error": "approval_required: workspace.write",
        }],
        "receipts": [],
        "niblit_model": {"executed_model": "qwen2.5-coder-3b"},
    })
    monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop", lambda getter: fake)

    result = server._run_governed_agent_chat(
        core, "Create a weekly training schedule spreadsheet", "openai/gpt-4o-mini",
        workspace_id="chat",
        principal_context={"principal_id": "human.local_operator",
                           "role": "niblit.operator", "client_id": "niblit.local.ui",
                           "scopes": ["workspace.write"], "workspaces": ["chat"],
                           "auth_method": "local_operator_origin"},
    )

    assert result["model"] == "qwen2.5-coder-3b"
    trace = result["tool_trace"][0]
    assert trace["status"] == "authorization_required"
    assert trace["approval_id"]
    pending = server._AGENT_TOOL_APPROVALS[trace["approval_id"]]
    assert pending["tool"] == "workspace_write_spreadsheet"
    assert pending["arguments"]["path"] == "approval_test.xlsx"
    assert pending["workspace_id"] == "chat"
    server._AGENT_TOOL_APPROVALS.pop(trace["approval_id"], None)
