"""Tests for ``modules.context_assembler`` — budgets, ordering, persona safety."""
from __future__ import annotations

import pytest

from modules.context_assembler import (
    AssemblerBudgetError,
    assemble,
    available_personas,
    estimate_tokens,
    load_persona,
)


def _history(turns):
    messages = []
    for index in range(turns):
        role = "user" if index % 2 == 0 else "assistant"
        messages.append({"role": role, "content": f"turn {index}: " + "word " * 20})
    return messages


def test_persona_is_shipped_and_versioned():
    assert "v1" in available_personas()
    persona = load_persona()
    assert persona["version"] == "v1"
    assert "Niblit" in persona["text"]


def test_assemble_orders_segments_and_reports_budget():
    result = assemble(
        "what changed?",
        history=_history(4),
        summary="earlier we discussed the gateway.",
        memory_items=[{"kind": "verified_fact", "provenance": "abc123",
                       "text": "The gateway is the single inference authority."}],
    )
    messages = result["messages"]
    assert messages[0]["role"] == "system"
    assert messages[0]["content"].startswith("# Niblit persona")
    assert "verified_fact abc123" in messages[1]["content"]
    assert messages[2]["content"].startswith("Summary of earlier conversation:")
    assert messages[-1] == {"role": "user", "content": "what changed?"}

    report = result["budget_report"]
    assert report["persona"]["truncated"] is False
    assert report["history"]["turns_included"] == 4
    assert report["memory"]["items_included"] == 1
    assert report["used_tokens"] <= report["available_tokens"]
    assert result["persona_version"] == "v1"


def test_persona_is_never_truncated_even_when_history_is_dropped():
    history = _history(200)
    result = assemble("recent question", history=history, max_context_tokens=900,
                      reserve_output_tokens=100)
    persona_text = load_persona()["text"]
    assert result["messages"][0]["content"] == persona_text
    report = result["budget_report"]
    assert report["history"]["turns_dropped"] > 0
    assert report["persona"]["truncated"] is False
    assert result["messages"][-1]["content"] == "recent question"


def test_budget_too_small_for_persona_raises_instead_of_cutting_it():
    with pytest.raises(AssemblerBudgetError, match="persona"):
        assemble("hello", max_context_tokens=200, reserve_output_tokens=150)


def test_eighty_turn_session_keeps_recent_turns_and_oldest_are_dropped():
    history = _history(80)
    result = assemble("and now?", history=history, max_context_tokens=1200,
                      reserve_output_tokens=200)
    report = result["budget_report"]
    assert report["history"]["turns_included"] > 0
    assert report["history"]["turns_dropped"] == 80 - report["history"]["turns_included"]
    assert result["messages"][-2]["content"].startswith("turn 79:")
    contents = "\n".join(m["content"] for m in result["messages"])
    assert "turn 0:" not in contents


def test_summary_is_dropped_whole_not_cut_mid_sentence():
    result = assemble("q", summary="word " * 2000, max_context_tokens=800,
                      reserve_output_tokens=200)
    assert result["budget_report"]["summary"]["dropped"] is True
    assert all("Summary of earlier" not in m["content"] for m in result["messages"])


def test_assembly_is_deterministic():
    kwargs = dict(history=_history(6), summary="s", max_context_tokens=1000,
                  reserve_output_tokens=200)
    assert assemble("same", **kwargs) == assemble("same", **kwargs)


def test_estimate_tokens_counts_cjk_per_character():
    assert estimate_tokens("漢字かな") >= 4
    assert estimate_tokens("") == 0


def test_empty_user_message_is_refused():
    with pytest.raises(AssemblerBudgetError):
        assemble("   ")
