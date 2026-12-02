from __future__ import annotations

import pytest

from modules.governed_gguf_inference import (
    CONTRACT,
    MAX_STEPS_PER_CALL,
    TOOL_SCHEMA,
    register_gguf_inference,
    run_gguf_inference,
)


class FakeRouter:
    def __init__(self):
        self.calls = []

    def generate(self, **kwargs):
        self.calls.append(kwargs)
        return "local GGUF response"


class FakeLoop:
    def __init__(self):
        self.registered = {}

    def register_capability(self, name, handler, schema):
        self.registered[name] = (handler, schema)


def test_bounded_inference_uses_core_runtime_router_contract():
    router = FakeRouter()
    result = run_gguf_inference(
        "Explain the runtime boundary",
        context="architecture notes",
        max_tokens=128,
        router_factory=lambda: router,
    )
    assert result["contract"] == CONTRACT
    assert result["status"] == "ok"
    assert result["route"] == "niblit-core->cloud-runtime"
    assert result["steps_used"] == 1
    assert result["max_steps_per_call"] == MAX_STEPS_PER_CALL == 16
    assert result["agent_tools_enabled"] is False
    assert result["execution_dispatched"] is False
    assert result["text"] == "local GGUF response"
    assert router.calls[0]["max_tokens"] == 128
    assert router.calls[0]["request_contract"]["request_id"]


@pytest.mark.parametrize(
    ("prompt", "context", "max_tokens", "reason"),
    [
        ("", "", 128, "prompt_required"),
        ("x" * 4001, "", 128, "prompt_too_large"),
        ("valid", "x" * 2001, 128, "context_too_large"),
        ("valid", "", True, "max_tokens_must_be_integer"),
        ("valid", "", 0, "max_tokens_out_of_range"),
        ("valid", "", 513, "max_tokens_out_of_range"),
    ],
)
def test_invalid_inference_inputs_fail_closed(prompt, context, max_tokens, reason):
    with pytest.raises(ValueError, match=reason):
        run_gguf_inference(prompt, context, max_tokens, router_factory=FakeRouter)


def test_registers_one_inference_only_tool_with_closed_schema():
    loop = FakeLoop()
    assert register_gguf_inference(loop) == "niblit_gguf_inference"
    handler, schema = loop.registered["niblit_gguf_inference"]
    assert handler is run_gguf_inference
    assert schema["function"]["parameters"]["additionalProperties"] is False
    assert schema["function"]["parameters"]["required"] == ["prompt"]


def test_rejects_any_model_tool_calls_from_inference_only_route():
    class ToolCallingRouter(FakeRouter):
        _last_route = {"tool_calls": [{"name": "desktop_write_file"}]}

    with pytest.raises(RuntimeError, match="tool_calls_not_supported"):
        run_gguf_inference("do not execute tools", router_factory=ToolCallingRouter)


def test_core_local_brain_default_port_targets_cloud_8791():
    from pathlib import Path
    source = (Path(__file__).parents[1] / "modules" / "local_brain.py").read_text(encoding="utf-8")
    assert 'getenv_int("NIBLIT_CLOUD_SERVER_PRIMARY_PORT", 8791)' in source
