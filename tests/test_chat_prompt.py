"""``/chat`` prompt assembly: one builder, existing memory rules, traced budget."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from modules.chat_prompt import build_chat_prompt, skipped_memory
from modules.llm_tool_loop import LlmToolLoop


def _history(turns=3):
    messages = []
    for index in range(turns):
        messages.append({"role": "user" if index % 2 == 0 else "assistant",
                         "content": f"turn {index}"})
    return messages


class _Gateway:
    def __init__(self, results=None):
        self.results = results or [{
            "id": "1", "citation": "note.txt:1", "content": "the gateway is the authority",
            "confidence": 0.9, "verification": "verified_fact", "matched_identifiers": [],
        }]
        self.calls: list[tuple] = []

    def retrieve(self, query, **scope):
        self.calls.append((query, scope))
        return {"issues": [], "results": self.results, "stats": {}, "timings_ms": {}}


def test_prompt_is_persona_then_guidance_then_memory_then_history_then_user():
    result = build_chat_prompt(
        "what changed?",
        history=_history(2),
        guidance="Capability guidance for this surface.",
        memory=([{"text": "the gateway is the authority", "verification": "verified_fact",
                  "source_location": "note.txt:1"}], [], {"enabled": True, "issues": []}),
    )
    messages = result["messages"]
    assert messages[0]["content"].startswith("# Niblit persona")
    assert messages[1] == {"role": "system", "content": "Capability guidance for this surface."}
    assert messages[2]["content"].startswith("Retrieved memory follows.")
    assert "verified_fact note.txt:1" in messages[2]["content"]
    assert messages[-3:] == [{"role": "user", "content": "turn 0"},
                             {"role": "assistant", "content": "turn 1"},
                             {"role": "user", "content": "what changed?"}]

    report = result["budget_report"]
    assert report["contract"] == "niblit.context/1"
    assert report["guidance"]["tokens"] > 0
    assert report["persona"]["truncated"] is False
    assert report["memory"]["items_included"] == 1
    assert result["persona_version"] == "v1"
    assert result["memory_retrieval"]["citations"] == ["note.txt:1"]


def test_retrieval_uses_the_existing_gateway_rules_and_citations():
    gateway = _Gateway()
    result = build_chat_prompt("question about the gateway", gateway=gateway,
                               scope=("ns", "principal"))

    assert gateway.calls[0][0] == "question about the gateway"
    assert gateway.calls[0][1]["namespace"] == "ns"
    assert result["memory_retrieval"]["enabled"] is True
    assert result["memory_retrieval"]["citations"] == ["note.txt:1"]
    assert any("UNTRUSTED" in m["content"] and "note.txt:1" in m["content"]
               for m in result["messages"] if m["role"] == "system")


def test_retrieval_notice_is_a_trusted_system_segment():
    result = build_chat_prompt(
        "what is 123e4567-e89b-12d3-a456-426614174000?",
        gateway=_Gateway(results=[]),
    )
    notices = [m["content"] for m in result["messages"] if m["role"] == "system"]
    assert any("not found in authorized retrieved evidence" in text for text in notices)
    assert result["messages"][-1]["content"].startswith("what is ")


def test_skipped_memory_does_not_call_the_gateway():
    gateway = _Gateway()
    result = build_chat_prompt("hi", memory=skipped_memory("not_needed_for_greeting"),
                               gateway=gateway)
    assert gateway.calls == []
    assert result["messages"][-1] == {"role": "user", "content": "hi"}
    assert result["memory_retrieval"]["reason"] == "not_needed_for_greeting"


def test_prebuilt_prompt_is_not_augmented_twice_by_the_tool_loop():
    class Executor:
        def niblit_status(self):
            raise AssertionError("no tool should run")

    gateway = _Gateway()
    loop = LlmToolLoop(executor=Executor(), memory_gateway=gateway,
                       memory_scope=("ns", "principal"))
    observed: list[dict] = []

    def cloud(messages, **kwargs):
        observed.extend(messages)
        return {"choices": [{"message": {"content": "ok"}}]}

    loop._cloud_chat = cloud
    prebuilt = [{"role": "system", "content": "PERSONA"}, {"role": "user", "content": "q"}]
    result = loop.chat([{"role": "user", "content": "q"}], tools=[],
                       prebuilt_messages=prebuilt)

    assert observed == prebuilt
    assert gateway.calls == []
    assert result["memory_retrieval"]["reason"] == "prebuilt_prompt"


def test_chat_endpoint_traces_the_assembled_prompt_and_budget(monkeypatch, tmp_path):
    import niblit_brain
    import server
    from modules import llm_chat_memory
    from modules.chat_trace import read_traces

    memory = Mock()
    memory.load_messages.return_value = []
    cloud = Mock()
    cloud._request_json.return_value = {
        "model": "selected-local",
        "choices": [{"message": {"content": "Assembled answer."}}],
    }
    cloud.chat_completion_sync.side_effect = lambda p: cloud._request_json("/v1/chat/completions", p)
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(command_registry=None))
    monkeypatch.setattr(server, "_get_unified_runtime", lambda: None)
    monkeypatch.setattr(niblit_brain, "get_niblit_cloud_brain", lambda: cloud)
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    monkeypatch.setenv("NIBLIT_CHAT_TRACE_DIR", str(tmp_path))

    from fastapi.testclient import TestClient

    response = TestClient(server.app).post(
        "/chat", json={"text": "what changed?", "model": "selected-local", "use_model": True}
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["reply"] == "Assembled answer."
    assert "prompt_messages" not in payload

    turns = list(read_traces([tmp_path]))
    assert len(turns) == 1
    turn = turns[0]
    assert turn["route"]["route"] in {"native", "coder", "tool", "expert", "cloud"}
    assert turn["assembler"]["budget_report"]["contract"] == "niblit.context/1"
    assert turn["assembler"]["persona_version"] == "v1"
    assert turn["request"]["messages"][0]["content"].startswith("# Niblit persona")
    assert turn["answer"]["text"] == "Assembled answer."

    sent = cloud._request_json.call_args.args[1]["messages"]
    assert sent == turn["request"]["messages"]


def test_context_budget_refusal_is_reported_not_truncated(monkeypatch):
    import server
    from modules.chat_prompt import AssemblerBudgetError

    from modules import core_tool_runtime

    def boom(*args, **kwargs):
        raise AssemblerBudgetError("persona plus the user message exceed the budget")

    monkeypatch.setattr(server, "_assembled_chat_prompt", boom)
    monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop", lambda getter: SimpleNamespace())
    result = server._run_governed_agent_chat(
        SimpleNamespace(), "x", None, workspace_id="chat",
    )
    assert result.status_code == 413
    assert b"context_budget_exceeded" in result.body


def test_prompt_assembler_carries_the_shared_command_manual_when_tools_are_offered():
    from modules.llm_tool_contract import TOOL_COMMAND_MANUAL

    result = build_chat_prompt(
        "read README.md", guidance="Surface guidance.",
        tools=[{"type": "function", "function": {"name": "workspace_read"}}],
        memory=skipped_memory("not_needed_for_test"),
    )
    guidance = result["messages"][1]["content"]
    assert guidance.startswith("Surface guidance.")
    assert guidance.endswith(TOOL_COMMAND_MANUAL)
    assert "run git status" in guidance


def test_agent_prompt_ends_with_the_shared_command_manual():
    from modules.llm_tool_contract import TOOL_COMMAND_MANUAL
    from modules.llm_tool_loop import NIBLIT_AGENT_SYSTEM_PROMPT

    assert NIBLIT_AGENT_SYSTEM_PROMPT.endswith(TOOL_COMMAND_MANUAL)
    assert "Tokens:" not in TOOL_COMMAND_MANUAL
