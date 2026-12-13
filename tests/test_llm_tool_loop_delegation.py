"""``consult_expert`` on the live tool loop: offered, capped, traced.

The loop is driven through a scripted transport, so the offer surface, the
one-hop cap and the delegation record are all exercised without a server.
"""
from __future__ import annotations

import json

import pytest

from modules.expert_tools import (
    ExpertDelegation,
    ExpertUnavailable,
    build_schema,
    register_expert_tools,
)
from modules.llm_tool_loop import LlmToolLoop, ToolCallError


class _Executor:
    def niblit_status(self):  # pragma: no cover - not selected in these turns
        return {"status": "Core: Ready"}


class _Gateway:
    def __init__(self, text="expert answer", *, fail=False):
        self.text = text
        self.fail = fail
        self.calls: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if self.fail:
            raise RuntimeError("model_not_active")
        return {"text": self.text,
                "correlation_id": kwargs.get("correlation_id") or "cid",
                "model_id": kwargs.get("expected_model_id") or ""}


def _tc(name, args, tc_id):
    return {"id": tc_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)}}


def _plan_tool(name):
    return {"choices": [{"message": {"content": json.dumps({
        "action": "tool", "tool_name": name,
        "reason": "the request needs the expert", "final_answer": None,
    })}}]}


def _plan_final():
    return {"choices": [{"message": {"content": json.dumps({
        "action": "final", "tool_name": None,
        "reason": "the observation is enough", "final_answer": None,
    })}}]}


def _tool_call(question="prove it"):
    return {"choices": [{"message": {"content": "", "tool_calls": [
        _tc("consult_expert", {"expert": "e1", "question": question}, "call_expert"),
    ]}}]}


def _answer(text="Grounded answer."):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


class _Loop(LlmToolLoop):
    """Scripted transport; every request is retained for inspection."""

    def __init__(self, script):
        super().__init__(executor=_Executor())
        self._script = list(script)
        self.requests: list[dict] = []

    def _cloud_chat(self, messages, model, tools=None, tool_choice=None,
                    response_format=None, max_tokens=512):
        self.requests.append({"messages": list(messages), "tools": tools,
                              "tool_choice": tool_choice,
                              "response_format": response_format})
        entry = self._script.pop(0)
        if isinstance(entry, Exception):
            raise entry
        return entry


def _register(loop, gateway, experts=("e1",)):
    loop.register_delegation_tool(
        "consult_expert",
        lambda: ExpertDelegation(gateway_factory=lambda: gateway, experts=list(experts)),
        build_schema(experts),
        {"provider": "native_llm", "scope": "native_runtime",
         "category": "expert consultation"},
    )


def _planner_instruction(request):
    for message in request["messages"]:
        if str(message.get("content") or "").startswith(
                "You are Niblit's tool-selection stage"):
            return str(message["content"])
    return ""


def test_consult_expert_is_offered_and_the_hop_is_recorded():
    gateway = _Gateway(text="derived answer")
    loop = _Loop([_plan_tool("consult_expert"), _tool_call(), _plan_final(), _answer()])
    _register(loop, gateway)

    out = loop.chat([{"role": "user", "content": "prove the identity"}])

    assert "consult_expert" in _planner_instruction(loop.requests[0])
    assert len(gateway.calls) == 1
    assert gateway.calls[0]["expected_model_id"] == "e1"
    assert gateway.calls[0]["messages"] == [{"role": "user", "content": "prove it"}]

    assert len(out["delegations"]) == 1
    delegation = out["delegations"][0]
    assert delegation["contract"] == "niblit.expert/1"
    assert delegation["expert"] == "e1"
    assert delegation["status"] == "success"
    assert delegation["tool_call_id"] == "call_expert"
    assert delegation["question_chars"] == len("prove it")
    assert delegation["answer_excerpt"] == "derived answer"
    assert delegation["correlation_id"] == "cid"

    trace = out["trace"][0]
    assert trace["tool"] == "consult_expert" and trace["status"] == "success"
    # The capped expert answer re-enters context; it is not echoed again as a
    # receipt block in the user-facing answer.
    assert out["receipts"] == []
    assert "Verified tool receipts" not in out["text"]


def test_second_hop_is_not_offered_in_the_same_turn():
    gateway = _Gateway()
    loop = _Loop([_plan_tool("consult_expert"), _tool_call(), _plan_tool("consult_expert")])
    _register(loop, gateway)

    with pytest.raises(ToolCallError, match="unregistered capability"):
        loop.chat([{"role": "user", "content": "prove it twice"}])

    assert len(gateway.calls) == 1
    # The second planner turn no longer lists consult_expert at all.
    assert "consult_expert" not in _planner_instruction(loop.requests[-1])


def test_refused_expert_is_recorded_and_the_hop_still_spends():
    gateway = _Gateway(fail=True)
    loop = _Loop([_plan_tool("consult_expert"), _tool_call("prove it"), _plan_final(), _answer()])
    _register(loop, gateway)

    out = loop.chat([{"role": "user", "content": "prove it"}])

    assert len(gateway.calls) == 1
    assert len(out["delegations"]) == 1
    delegation = out["delegations"][0]
    assert delegation["status"] == "error"
    assert "model_not_active" in delegation["error"]
    assert delegation["expert"] == "e1"


def test_no_available_expert_means_no_tool_is_offered():
    loop = LlmToolLoop(executor=_Executor())

    assert register_expert_tools(loop, experts=[]) == []
    assert "consult_expert" not in loop.allowed_tool_names()
    assert "consult_expert" not in (getattr(loop, "_delegation_factories", {}) or {})


def test_delegation_callable_takes_validated_tool_keywords():
    gateway = _Gateway(text="ok")
    delegation = ExpertDelegation(gateway_factory=lambda: gateway, experts=["e1"])

    assert delegation(expert="e1", question="q", want="critique")["want"] == "critique"
    with pytest.raises(ExpertUnavailable):
        delegation(expert="e1", question="")
