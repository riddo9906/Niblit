"""Core-owned, bounded text inference over the existing CloudRuntime route.

This module is an inference-only capability. It does not expose model tools,
filesystem access, trading controls, or a second model/runtime authority.
"""
from __future__ import annotations

import os
import uuid
from typing import Any, Callable

CONTRACT = "niblit.core-cloud-inference/1"
MAX_STEPS_PER_CALL = 16
MAX_PROMPT_CHARS = 4_000
MAX_CONTEXT_CHARS = 2_000
MAX_OUTPUT_CHARS = 12_000
MAX_NEW_TOKENS = 512
DEFAULT_NEW_TOKENS = 256
DERIVATIVE_SCHEMA_VERSION = "1.3.0"
DERIVATIVE_PARAMETER_ROLE_COUNT = 6_855_168

TOOL_SCHEMA = {
    "type": "function",
    "function": {
        "name": "niblit_gguf_inference",
        "description": (
            "Run one bounded, inference-only request through Niblit Core's "
            "existing runtime router to CloudRuntime. No model tool execution, "
            "filesystem mutation, broker access or order dispatch."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "prompt": {"type": "string", "minLength": 1, "maxLength": MAX_PROMPT_CHARS},
                "context": {"type": "string", "maxLength": MAX_CONTEXT_CHARS, "default": ""},
                "max_tokens": {"type": "integer", "minimum": 1, "maximum": MAX_NEW_TOKENS, "default": DEFAULT_NEW_TOKENS},
            },
            "required": ["prompt"],
            "additionalProperties": False,
        },
    },
}


def run_gguf_inference(
    prompt: str,
    context: str = "",
    max_tokens: int = DEFAULT_NEW_TOKENS,
    *,
    router_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Execute one bounded response through Core -> CloudRuntime."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("prompt_required")
    if len(prompt) > MAX_PROMPT_CHARS:
        raise ValueError("prompt_too_large")
    if not isinstance(context, str) or len(context) > MAX_CONTEXT_CHARS:
        raise ValueError("context_too_large")
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
        raise ValueError("max_tokens_must_be_integer")
    if not 1 <= max_tokens <= MAX_NEW_TOKENS:
        raise ValueError("max_tokens_out_of_range")

    request_id = uuid.uuid4().hex
    if router_factory is None:
        from modules.runtime_router_v2 import NiblitUnifiedRuntimeRouterV2
        router_factory = NiblitUnifiedRuntimeRouterV2

    router = router_factory()
    result = router.generate(
        prompt=prompt.strip(),
        context=context,
        max_tokens=max_tokens,
        context_policy={"default_max_new_tokens": max_tokens},
        request_contract={"request_id": request_id, "trace_id": request_id},
    )
    if not isinstance(result, str) or not result.strip():
        raise RuntimeError("cloud_runtime_empty_response")
    route_metadata = getattr(router, "_last_route", {}) or {}
    if route_metadata.get("tool_calls"):
        raise RuntimeError("tool_calls_not_supported_by_inference_only_capability")

    # This is one inference request, not an agent tool loop. Cloud retains
    # ownership of GGUF validation, model lifecycle and derivative-memory logic.
    return {
        "contract": CONTRACT,
        "status": "ok",
        "request_id": request_id,
        "route": "niblit-core->cloud-runtime",
        "model_id": (os.environ.get("NIBLIT_NATIVE_LOCAL_MODEL") or "qwen2.5-coder-3b"),
        "steps_used": 1,
        "max_steps_per_call": MAX_STEPS_PER_CALL,
        "derivative_schema_compatibility": DERIVATIVE_SCHEMA_VERSION,
        "derivative_parameter_role_count": DERIVATIVE_PARAMETER_ROLE_COUNT,
        "gguf_validation_owner": "cloud-runtime",
        "agent_tools_enabled": False,
        "execution_dispatched": False,
        "text": result[:MAX_OUTPUT_CHARS],
    }


def register_gguf_inference(loop: Any) -> str:
    """Register the inference-only capability on Core's existing governed loop."""
    loop.register_capability("niblit_gguf_inference", run_gguf_inference, TOOL_SCHEMA)
    return "niblit_gguf_inference"


__all__ = [
    "CONTRACT",
    "DERIVATIVE_PARAMETER_ROLE_COUNT",
    "DERIVATIVE_SCHEMA_VERSION",
    "MAX_CONTEXT_CHARS",
    "MAX_NEW_TOKENS",
    "MAX_OUTPUT_CHARS",
    "MAX_PROMPT_CHARS",
    "MAX_STEPS_PER_CALL",
    "TOOL_SCHEMA",
    "register_gguf_inference",
    "run_gguf_inference",
]
