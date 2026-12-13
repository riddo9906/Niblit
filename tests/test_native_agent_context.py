"""Tests for the native prompt/tool context assembler."""

from __future__ import annotations

from pathlib import Path

import pytest

from modules.agent_skill_registry import SkillRegistry
from modules.llm_tool_contract import ToolSchemaError
from modules.native_llm.agent_context import build_agent_context

SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": "search",
        "description": "Search the workspace.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}


def test_context_includes_bounded_skill_guidance_and_validated_tools(tmp_path):
    skill = tmp_path / "docker-workflows"
    skill.mkdir()
    (skill / "SKILL.md").write_text(
        "---\nname: docker-workflows\ndescription: Manage Docker Compose safely.\n---\n"
        "# Docker\nNever mutate without approval.\n",
        encoding="utf-8",
    )

    result = build_agent_context(
        "check docker compose",
        registry=SkillRegistry(roots=[tmp_path]),
        tools=[SEARCH_TOOL],
        max_chars=800,
    )

    assert result["contract"] == "niblit.native-agent-context/1"
    assert result["execution_authority"] == "none"
    assert result["tool_names"] == ["search"]
    assert result["messages"][0]["role"] == "system"
    assert result["messages"][-1] == {"role": "user", "content": "check docker compose"}
    assert result["skill_context"]["permissions"] == "none"
    assert "Manage Docker Compose" in result["messages"][1]["content"]
    assert len(result["skill_context"]["text"]) <= 800


def test_context_requires_user_text():
    with pytest.raises(ValueError, match="user_text_required"):
        build_agent_context("  ")


def test_context_rejects_a_malformed_tool_schema():
    bad = {"type": "function", "function": {"name": "bad", "parameters": {"type": "nope"}}}
    with pytest.raises(ToolSchemaError):
        build_agent_context("hello", tools=[bad])


def test_context_module_has_no_dispatcher_dependency():
    source = (Path(__file__).resolve().parents[1] / "modules" / "native_llm" / "agent_context.py").read_text(encoding="utf-8")
    assert "from modules.llm_tool_loop" not in source
    assert "import modules.llm_tool_loop" not in source
    assert "from core.tool_router" not in source
    assert "import core.tool_router" not in source
    assert "execution_authority" in source
