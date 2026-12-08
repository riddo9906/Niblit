"""Tests for ``modules.expert_tools`` — consult_expert caps and one-hop rule."""
from __future__ import annotations

import json

import pytest

from modules.chat_router import DelegationError
from modules.expert_tools import ExpertDelegation, ExpertUnavailable, build_schema


class _Gateway:
    def __init__(self, text="expert answer", *, fail=False):
        self.text = text
        self.fail = fail
        self.calls: list[dict] = []

    def chat(self, messages, **kwargs):
        self.calls.append({"messages": messages, **kwargs})
        if self.fail:
            raise RuntimeError("model_not_active")
        return {"text": self.text, "correlation_id": kwargs.get("correlation_id") or "cid",
                "model_id": kwargs.get("expected_model_id") or ""}


def test_schema_lists_only_known_experts():
    schema = build_schema(["a", "b"])["function"]
    assert schema["name"] == "consult_expert"
    assert schema["parameters"]["properties"]["expert"]["enum"] == ["a", "b"]
    assert schema["parameters"]["required"] == ["expert", "question"]


def test_consult_caps_output_and_names_the_expert():
    gateway = _Gateway(text="x" * 5000)
    delegation = ExpertDelegation(gateway_factory=lambda: gateway,
                                  experts=["gguf-reasoner-32b"], max_chars=300)
    result = delegation.consult("gguf-reasoner-32b", "prove it", correlation_id="cid-1")

    assert result["truncated"] is True
    assert result["chars"] == 300
    assert result["expert"] == "gguf-reasoner-32b"
    assert gateway.calls[0]["expected_model_id"] == "gguf-reasoner-32b"
    assert gateway.calls[0]["messages"] == [{"role": "user", "content": "prove it"}]


def test_consult_sends_only_the_question_not_a_session():
    gateway = _Gateway()
    delegation = ExpertDelegation(gateway_factory=lambda: gateway, experts=["e"])
    delegation.consult("e", "standalone question")
    payload = gateway.calls[0]["messages"]
    assert len(payload) == 1
    assert payload[0]["content"] == "standalone question"


def test_second_hop_is_refused():
    gateway = _Gateway()
    delegation = ExpertDelegation(gateway_factory=lambda: gateway, experts=["e"])
    delegation.consult("e", "first")
    with pytest.raises(DelegationError):
        delegation.consult("e", "second")


def test_gateway_refusal_becomes_expert_unavailable():
    delegation = ExpertDelegation(gateway_factory=lambda: _Gateway(fail=True), experts=["e"])
    with pytest.raises(ExpertUnavailable, match="model_not_active"):
        delegation.consult("e", "question")


def test_unknown_expert_and_empty_question_are_refused():
    delegation = ExpertDelegation(gateway_factory=lambda: _Gateway(), experts=["e"])
    with pytest.raises(ExpertUnavailable):
        delegation.consult("other", "question")
    with pytest.raises(ExpertUnavailable):
        delegation.consult("e", "   ")


def test_handle_tool_call_parses_json_arguments():
    gateway = _Gateway(text="ok")
    delegation = ExpertDelegation(gateway_factory=lambda: gateway, experts=["e"])
    result = delegation.handle_tool_call({
        "function": {"name": "consult_expert",
                     "arguments": json.dumps({"expert": "e", "question": "q", "want": "critique"})},
    })
    assert result["want"] == "critique"
    assert gateway.calls[0]["messages"][0]["content"] == "critique: q"
