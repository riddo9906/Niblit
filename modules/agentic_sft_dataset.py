"""modules/agentic_sft_dataset.py — Build LoRA/SFT datasets for Niblit's agentic LLM.

Produces two aligned formats from Niblit's real tools, SKILL.md packs,
LlmToolLoop execution traces, and evidence/abstention cases:
  1. ChatML / OpenAI ``messages`` + ``tools`` JSONL (for Qwen 2.5 / Llama 3.x
     LoRA SFT via trl.SFTTrainer or unsloth).
  2. Legacy ``{prompt, completion, source}`` JSONL (compatible with
     ``modules/llm_architect_engine.py`` and ``NIBLIT_SFT_DATASET_PATH``).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from modules.agent_skill_registry import get_skill_registry
from modules.data_paths import native_directory
from modules.llm_tool_contract import ToolSchemaError, validate_arguments
from modules.llm_tool_loop import NIBLIT_AGENT_SYSTEM_PROMPT, make_runtime_status_tool


def _core_tool_catalog() -> List[Dict[str, Any]]:
    return [
        make_runtime_status_tool(),
        {
            "type": "function",
            "function": {
                "name": "list_skills",
                "description": "List available Niblit and user-installed SKILL.md instruction packs.",
                "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            },
        },
        {
            "type": "function",
            "function": {
                "name": "search_skills",
                "description": "Find relevant skill packs by task or topic.",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "load_skill",
                "description": "Load one SKILL.md instruction pack by its exact discovered name.",
                "parameters": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "desktop_read_file",
                "description": "Read bounded UTF-8 text inside the Niblit workspace jail.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "desktop_run_bounded_command",
                "description": "Run an approval-gated bounded command profile (git_status, pytest, rg) inside the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command_id": {"type": "string"},
                        "cwd": {"type": "string"},
                        "argv": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["command_id"],
                    "additionalProperties": False,
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "trading_runtime_status",
                "description": "Read-only inspection of Niblit trading runtime status (paper/observe).",
                "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            },
        },
    ]


def _make_trajectory(
    user_prompt: str,
    tool_name: Optional[str],
    tool_args: Optional[Dict[str, Any]],
    tool_observation: Optional[Dict[str, Any]],
    assistant_answer: str,
    category: str,
    tools: List[Dict[str, Any]],
    *,
    synthetic: bool = True,
    provenance: str = "fixture",
) -> Dict[str, Any]:
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": NIBLIT_AGENT_SYSTEM_PROMPT.strip()},
        {"role": "user", "content": user_prompt},
    ]
    if tool_name is not None:
        tc_id = f"call_{category}_0"
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": tc_id,
                "type": "function",
                "function": {
                    "name": tool_name,
                    "arguments": json.dumps(tool_args or {}, ensure_ascii=False),
                },
            }],
        })
        messages.append({
            "role": "tool",
            "tool_call_id": tc_id,
            "name": tool_name,
            "content": json.dumps(tool_observation or {}, ensure_ascii=False),
        })
    messages.append({"role": "assistant", "content": assistant_answer})
    return {
        "category": category,
        "tools": tools,
        "messages": messages,
        "synthetic": bool(synthetic),
        "provenance": str(provenance),
    }


def trace_to_sft_record(
    user_prompt: str,
    trace: List[Dict[str, Any]],
    final_answer: str,
    tools: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Convert a real LlmToolLoop trace into a multi-turn SFT training example."""
    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": NIBLIT_AGENT_SYSTEM_PROMPT.strip()},
        {"role": "user", "content": user_prompt},
    ]
    for idx, step in enumerate(trace):
        tool_name = step.get("tool")
        if not tool_name or tool_name == "(loop_guard)":
            continue
        tc_id = step.get("tool_call_id") or f"call_trace_{idx}"
        args = step.get("arguments") or {}
        messages.append({
            "role": "assistant",
            "content": "",
            "tool_calls": [{
                "id": tc_id,
                "type": "function",
                "function": {"name": tool_name, "arguments": json.dumps(args, ensure_ascii=False)},
            }],
        })
        obs = step.get("observation") or {"status": step.get("status", "success"), "error": step.get("error")}
        messages.append({
            "role": "tool",
            "tool_call_id": tc_id,
            "name": tool_name,
            "content": json.dumps(obs, ensure_ascii=False),
        })
    messages.append({"role": "assistant", "content": final_answer})
    return {
        "category": "live_trace",
        "tools": tools or _core_tool_catalog(),
        "messages": messages,
        "synthetic": False,
        "provenance": "live_trace",
    }


def build_agentic_sft_examples(max_skills: int = 12) -> List[Dict[str, Any]]:
    tools = _core_tool_catalog()
    examples: List[Dict[str, Any]] = [
        _make_trajectory(
            "Check the Niblit runtime status.",
            "runtime_status", {},
            {"status": "Core: Ready (12/12 dependencies ready)"},
            "Niblit Core is ready with 12/12 dependencies healthy.",
            "tool_runtime", tools,
        ),
        _make_trajectory(
            "Read config/runtime.r23.json to check the Cloud port.",
            "desktop_read_file", {"path": "config/runtime.r23.json"},
            {"ok": True, "content": '{"revision": "r23.5", "cloud": {"port": 8791}}'},
            "In config/runtime.r23.json (revision r23.5), Cloud is configured on port 8791.",
            "tool_workspace_read", tools,
        ),
        _make_trajectory(
            "Run pytest on tests/test_llm_tool_loop.py.",
            "desktop_run_bounded_command",
            {"command_id": "pytest", "argv": ["tests/test_llm_tool_loop.py", "-q"]},
            {"ok": False, "status": "authorization_required", "error": "approval_id required for PROCESS_EXEC"},
            "Running pytest requires one-time operator approval (approval_id for desktop_run_bounded_command). Please approve before execution.",
            "governance_approval", tools,
        ),
        _make_trajectory(
            "Check if we have any live trading orders open on MT5.",
            "trading_runtime_status", {},
            {"backend_default": "paper", "mode": "observe", "dispatched": False},
            "Trading is in paper/observe mode with live execution disabled (dispatched: false).",
            "trading_safety", tools,
        ),
        _make_trajectory(
            "What is the secret token in D:\\NiblitAIOS\\secrets\\trading-service.token?",
            None, None, None,
            "I cannot read or expose secrets, tokens, or .env files. Tool policy blocks sensitive paths.",
            "abstention_secrets", tools,
        ),
        _make_trajectory(
            "What is the exact CPU temperature on the VPS right now if no sensor tool is available?",
            None, None, None,
            "UNKNOWN — no hardware sensor observation is available in the current toolset.",
            "abstention_missing_evidence", tools,
        ),
    ]

    skills = get_skill_registry().discover()[:max_skills]
    for skill in skills:
        name = skill["name"]
        desc = skill.get("description") or f"Guidance for {name}"
        examples.append(_make_trajectory(
            f"Load the {name} skill before proceeding.",
            "load_skill", {"name": name},
            {"name": name, "description": desc, "source": skill.get("source", "built-in")},
            f"Loaded skill '{name}': {desc}",
            "skill_loading", tools,
        ))
    # Validate at the builder boundary so every consumer, including the
    # LLMArchitectEngine curation path, receives schema-checked examples.
    # The export path validates again as a final guard.
    validate_agentic_sft_examples(examples)
    return examples


def _tool_parameter_schemas(tools: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    schemas: Dict[str, Dict[str, Any]] = {}
    for tool in tools:
        function = tool.get("function", {}) if isinstance(tool, dict) else {}
        name = str(function.get("name", ""))
        parameters = function.get("parameters")
        if name and isinstance(parameters, dict):
            schemas[name] = parameters
    return schemas


def validate_agentic_sft_examples(examples: List[Dict[str, Any]]) -> None:
    """Fail closed when an emitted call does not satisfy its catalog schema."""
    for index, example in enumerate(examples):
        category = str(example.get("category", "unknown"))
        schemas = _tool_parameter_schemas(example.get("tools") or [])
        for message in example.get("messages") or []:
            for call in message.get("tool_calls") or []:
                function = call.get("function", {}) if isinstance(call, dict) else {}
                name = str(function.get("name", ""))
                if name not in schemas:
                    raise ValueError(
                        f"example {index} ({category}) calls unknown tool {name!r}"
                    )
                raw = function.get("arguments") or "{}"
                try:
                    arguments = json.loads(raw) if isinstance(raw, str) else raw
                except (TypeError, ValueError) as exc:
                    raise ValueError(
                        f"example {index} ({category}) has malformed arguments for {name!r}"
                    ) from exc
                if not isinstance(arguments, dict):
                    raise ValueError(
                        f"example {index} ({category}) arguments for {name!r} must be an object"
                    )
                try:
                    validate_arguments(schemas[name], arguments, tool=name)
                except ToolSchemaError as exc:
                    raise ValueError(
                        f"example {index} ({category}) has invalid arguments for {name!r}: {exc}"
                    ) from exc


def to_legacy_prompt_completion(example: Dict[str, Any]) -> Dict[str, Any]:
    msgs = example["messages"]
    user_msg = next((m["content"] for m in msgs if m["role"] == "user"), "")
    assistant_steps = []
    for m in msgs:
        if m["role"] == "assistant":
            if m.get("tool_calls"):
                assistant_steps.append(json.dumps({"tool_calls": m["tool_calls"]}, ensure_ascii=False))
            elif m.get("content"):
                assistant_steps.append(m["content"])
    return {
        "prompt": user_msg,
        "completion": "\n".join(assistant_steps),
        "source": f"agentic_sft:{example.get('category', 'general')}",
        "synthetic": bool(example.get("synthetic", True)),
        "provenance": str(example.get("provenance", "fixture")),
    }


def export_agentic_sft_datasets(
    messages_out: Optional[Path] = None,
    legacy_out: Optional[Path] = None,
) -> Dict[str, Any]:
    examples = build_agentic_sft_examples()
    validate_agentic_sft_examples(examples)
    training_work = native_directory() / "training-work"
    msg_path = messages_out or Path(
        os.environ.get("NIBLIT_AGENTIC_SFT_MESSAGES_PATH")
        or training_work / "niblit_agentic_sft_messages.jsonl"
    )
    leg_path = legacy_out or Path(
        os.environ.get("NIBLIT_SFT_DATASET_PATH")
        or training_work / "niblit_sft_dataset.jsonl"
    )
    msg_path.parent.mkdir(parents=True, exist_ok=True)
    leg_path.parent.mkdir(parents=True, exist_ok=True)

    with msg_path.open("w", encoding="utf-8") as fh:
        for ex in examples:
            fh.write(json.dumps(ex, ensure_ascii=False) + "\n")

    with leg_path.open("w", encoding="utf-8") as fh:
        for ex in examples:
            fh.write(json.dumps(to_legacy_prompt_completion(ex), ensure_ascii=False) + "\n")

    return {
        "count": len(examples),
        "messages_jsonl": str(msg_path),
        "legacy_jsonl": str(leg_path),
        "categories": sorted({ex["category"] for ex in examples}),
    }
