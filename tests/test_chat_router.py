"""Tests for ``modules.chat_router`` — rules, schema and one-hop limit."""
from __future__ import annotations

import json

import pytest

from modules.chat_router import (
    DelegationBudget,
    DelegationError,
    ROUTE_SCHEMA,
    RouteSchemaError,
    decide,
    parse_route,
    response_format,
    route_schema,
)


def test_plain_question_routes_native():
    result = decide("what is the capital of France?")
    assert result["route"] == "native"
    assert result["confidence"] == 0.75
    assert result["contract"] == "niblit.route/1"


def test_code_markers_route_coder():
    result = decide("```python\nprint(1)\n```")
    assert result["route"] == "coder"
    assert result["confidence"] >= 0.55
    assert "code" in result["reason"]


def test_tool_intent_routes_tool_only_when_tools_exist():
    assert decide("search the web for the latest news")["route"] == "tool"
    without = decide("search the web for the latest news", has_tools=False)
    assert without["route"] == "native"
    assert "no tools" in without["reason"]


def test_attachments_route_tool():
    assert decide("here is the pdf", has_attachments=True)["route"] == "tool"


def test_reasoning_request_routes_expert_with_a_named_expert():
    result = decide("derive the proof step by step", experts=["gguf-reasoner-32b"])
    assert result["route"] == "expert"
    assert result["expert"] == "gguf-reasoner-32b"


def test_reasoning_request_stays_native_without_an_expert():
    assert decide("derive the proof step by step", experts=[])["route"] == "native"


def test_empty_message_is_low_confidence_native():
    result = decide("   ")
    assert result["route"] == "native"
    assert result["confidence"] == 0.30


def test_route_schema_is_fixed_and_response_format_wraps_it():
    schema = route_schema()
    assert schema == ROUTE_SCHEMA
    schema["required"].clear()  # a copy, not the module constant
    assert ROUTE_SCHEMA["required"] == ["route", "confidence", "reason", "expert"]

    payload = response_format()
    assert payload["type"] == "json_schema"
    assert payload["json_schema"]["name"] == "niblit_route"
    assert payload["json_schema"]["schema"]["properties"]["route"]["enum"] == [
        "native", "expert", "coder", "tool", "cloud",
    ]


def test_parse_route_accepts_valid_json_and_fences():
    raw = json.dumps({"route": "expert", "confidence": 0.9,
                      "reason": "hard", "expert": "x"})
    assert parse_route(raw)["route"] == "expert"
    assert parse_route(f"```json\n{raw}\n```")["confidence"] == 0.9
    assert parse_route({"route": "native", "confidence": 1,
                        "reason": "", "expert": None})["expert"] is None


@pytest.mark.parametrize("bad", [
    "not json",
    json.dumps({"route": "cloudy", "confidence": 0.5, "reason": "", "expert": None}),
    json.dumps({"route": "native", "confidence": 1.5, "reason": "", "expert": None}),
    json.dumps({"route": "native", "confidence": "high", "reason": "", "expert": None}),
    json.dumps({"route": "native", "confidence": 0.5, "reason": "x" * 201, "expert": None}),
    json.dumps({"route": "native", "confidence": 0.5, "reason": "", "expert": 3}),
])
def test_parse_route_rejects_invalid_output(bad):
    with pytest.raises(RouteSchemaError):
        parse_route(bad)


def test_delegation_budget_allows_exactly_one_hop():
    budget = DelegationBudget(max_hops=1)
    assert budget.allow() is True
    budget.consume("expert-a")
    assert budget.allow() is False
    with pytest.raises(DelegationError, match="delegation_limit"):
        budget.consume("expert-b")
