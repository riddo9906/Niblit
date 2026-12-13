"""Contract tests for shared tool-call validation, formatting and parsing."""

from __future__ import annotations

import json

import pytest

from modules.llm_tool_contract import (
    ToolSchemaError,
    check_schema,
    format_tool_call,
    parse_tool_call,
    validate_arguments,
)
from modules.llm_tool_loop import LlmToolLoop, ToolCallError

SCHEMA = {
    "type": "object",
    "properties": {
        "query": {"type": "string", "minLength": 1},
        "max_results": {"type": "integer", "minimum": 1, "maximum": 10},
        "threshold": {"type": "number", "minimum": 0, "maximum": 1},
        "strict": {"type": "boolean"},
        "mode": {"type": "string", "enum": ["fast", "deep"]},
        "tag": {"type": "string", "pattern": "^[a-z]+$"},
        "options": {
            "type": "object",
            "properties": {"limit": {"type": "integer"}},
            "required": ["limit"],
            "additionalProperties": False,
        },
        "items": {"type": "array", "items": {"type": "integer"}},
    },
    "required": ["query"],
    "additionalProperties": False,
}


@pytest.mark.parametrize(
    ("raw", "key", "expected"),
    [
        ({"query": "x", "max_results": "2"}, "max_results", 2),
        ({"query": "x", "max_results": 2.0}, "max_results", 2),
        ({"query": "x", "threshold": "0.5"}, "threshold", 0.5),
        ({"query": "x", "strict": "true"}, "strict", True),
        ({"query": "x", "strict": "false"}, "strict", False),
        ({"query": "x", "options": {"limit": "3"}}, "options", {"limit": 3}),
        ({"query": "x", "items": ["1", 2]}, "items", [1, 2]),
    ],
)
def test_validate_arguments_coerces_only_unambiguous_scalars(raw, key, expected):
    assert validate_arguments(SCHEMA, raw)[key] == expected


@pytest.mark.parametrize(
    "raw",
    [
        {"query": "x", "max_results": "two"},
        {"query": "x", "max_results": 1.5},
        {"query": "x", "max_results": True},
        {"query": "x", "max_results": 11},
        {"query": "x", "threshold": "half"},
        {"query": "x", "strict": "yes"},
        {"query": "x", "mode": "slow"},
        {"query": "x", "tag": "NOPE"},
        {"query": "", },
        {"max_results": 2},
        {"query": "x", "bogus": 1},
        {"query": "x", "options": {"limit": "three"}},
        {"query": "x", "options": {"other": 1}},
        {"query": "x", "items": ["one"]},
    ],
)
def test_validate_arguments_rejects_invalid_values(raw):
    with pytest.raises(ToolSchemaError):
        validate_arguments(SCHEMA, raw)


def test_validate_arguments_rejects_a_non_object():
    with pytest.raises(ToolSchemaError, match="arguments must be an object"):
        validate_arguments(SCHEMA, ["not", "an", "object"])


def test_check_schema_rejects_a_malformed_schema():
    with pytest.raises(ToolSchemaError, match="invalid parameter schema"):
        check_schema({"type": "not-a-json-type"})


def test_format_tool_call_is_deterministic_openai_shape():
    call = format_tool_call("search", {"b": 2, "a": 1}, call_id="call_9")
    assert call["id"] == "call_9"
    assert call["type"] == "function"
    assert call["function"]["name"] == "search"
    assert call["function"]["arguments"] == '{"a": 1, "b": 2}'


@pytest.mark.parametrize(
    "content",
    [
        '{"name": "search", "arguments": {"q": "x"}}',
        '```json\n{"tool_name": "search", "arguments": "{\\"q\\": \\"x\\"}"}\n```',
        '```\n{"tool": "search", "parameters": {"q": "x"}}\n```',
    ],
)
def test_parse_tool_call_accepts_strict_json_and_fences(content):
    call = parse_tool_call({"content": content}, selected_name="search")
    assert call is not None
    assert json.loads(call["function"]["arguments"]) == {"q": "x"}


@pytest.mark.parametrize(
    "content",
    [
        "I would call search now.",
        '{"name": "other", "arguments": {}}',
        '{"name": "search", "arguments": "x"}',
        '{"name": "search", "arguments": [1, 2]}',
        '{"name": "search", "arguments": ',
    ],
)
def test_parse_tool_call_rejects_prose_wrong_name_and_scalars(content):
    assert parse_tool_call({"content": content}, selected_name="search") is None


def test_parse_tool_call_honours_an_allowed_set():
    content = '{"name": "search", "arguments": {"q": "x"}}'
    assert parse_tool_call({"content": content}, allowed={}) is None
    assert parse_tool_call({"content": content}, allowed={"search": SCHEMA}) is not None


class _Executor:
    def niblit_status(self, **kwargs):
        return {"status": "ok"}


def test_tool_loop_uses_the_shared_contract_for_types_and_coercion():
    loop = LlmToolLoop(executor=_Executor())
    allowed = {"search": {"type": "function", "function": {"name": "search", "parameters": SCHEMA}}}
    call = {
        "function": {
            "name": "search",
            "arguments": json.dumps({"query": "x", "max_results": "2"}),
        }
    }
    name, args = loop._validate_call(call, allowed)
    assert name == "search"
    assert args["max_results"] == 2

    bad = {
        "function": {
            "name": "search",
            "arguments": json.dumps({"query": "x", "max_results": "many"}),
        }
    }
    with pytest.raises(ToolCallError, match="invalid arguments for search"):
        loop._validate_call(bad, allowed)


def test_tool_loop_keeps_unknown_key_and_missing_key_messages():
    loop = LlmToolLoop(executor=_Executor())
    allowed = {"search": {"type": "function", "function": {"name": "search", "parameters": SCHEMA}}}
    with pytest.raises(ToolCallError, match="unknown keys"):
        loop._validate_call(
            {"function": {"name": "search", "arguments": json.dumps({"query": "x", "bogus": 1})}},
            allowed,
        )
    with pytest.raises(ToolCallError, match="missing"):
        loop._validate_call(
            {"function": {"name": "search", "arguments": "{}"}},
            allowed,
        )
