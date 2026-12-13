"""Tests for modules/agentic_sft_dataset.py."""
import json

import pytest

import modules.agentic_sft_dataset as dataset
from modules.agentic_sft_dataset import (
    build_agentic_sft_examples,
    export_agentic_sft_datasets,
    to_legacy_prompt_completion,
    trace_to_sft_record,
    validate_agentic_sft_examples,
)


def test_build_agentic_sft_examples_covers_tools_skills_and_abstention():
    examples = build_agentic_sft_examples(max_skills=5)
    categories = {ex["category"] for ex in examples}
    assert {"tool_runtime", "governance_approval", "trading_safety", "abstention_secrets"} <= categories
    for ex in examples:
        assert ex["tools"]
        assert ex["messages"][0]["role"] == "system"
        assert ex["messages"][-1]["role"] == "assistant"
        assert ex["synthetic"] is True
        assert ex["provenance"] == "fixture"
    # The builder already validated; this remains an independent assertion.
    validate_agentic_sft_examples(examples)


def test_trace_to_sft_record_and_legacy_conversion():
    rec = trace_to_sft_record(
        "Check status",
        [{"tool": "runtime_status", "arguments": {}, "status": "success", "observation": {"status": "ok"}}],
        "Status is ok.",
    )
    assert rec["messages"][2]["role"] == "assistant"
    assert rec["messages"][2]["tool_calls"][0]["function"]["name"] == "runtime_status"
    assert rec["synthetic"] is False
    assert rec["provenance"] == "live_trace"
    legacy = to_legacy_prompt_completion(rec)
    assert legacy["prompt"] == "Check status"
    assert "runtime_status" in legacy["completion"]
    assert legacy["synthetic"] is False
    assert legacy["provenance"] == "live_trace"


def test_export_agentic_sft_datasets_writes_valid_jsonl(tmp_path):
    msg_out = tmp_path / "messages.jsonl"
    leg_out = tmp_path / "legacy.jsonl"
    summary = export_agentic_sft_datasets(messages_out=msg_out, legacy_out=leg_out)
    assert summary["count"] >= 6
    msg_rows = [json.loads(line) for line in msg_out.read_text(encoding="utf-8").splitlines() if line.strip()]
    leg_rows = [json.loads(line) for line in leg_out.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(msg_rows) == summary["count"] == len(leg_rows)
    assert all("synthetic" in row and "provenance" in row for row in msg_rows)


def _invalid_example() -> dict:
    return {
        "category": "invalid_fixture",
        "tools": dataset._core_tool_catalog(),
        "messages": [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "do the thing"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [{
                    "id": "call_bad",
                    "type": "function",
                    "function": {
                        "name": "runtime_status",
                        "arguments": json.dumps({"bogus": 1}),
                    },
                }],
            },
            {"role": "assistant", "content": "done"},
        ],
        "synthetic": True,
        "provenance": "fixture",
    }


def test_builder_rejects_invalid_tool_arguments(monkeypatch):
    monkeypatch.setattr(dataset, "_make_trajectory", lambda *args, **kwargs: _invalid_example())
    with pytest.raises(ValueError, match="invalid arguments"):
        build_agentic_sft_examples(max_skills=0)


def test_export_keeps_a_final_invalid_example_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(
        dataset,
        "build_agentic_sft_examples",
        lambda: [_invalid_example()],
    )
    with pytest.raises(ValueError, match="invalid arguments"):
        export_agentic_sft_datasets(
            messages_out=tmp_path / "messages.jsonl",
            legacy_out=tmp_path / "legacy.jsonl",
        )


def test_invalid_tool_arguments_fail_closed_before_export():
    examples = build_agentic_sft_examples(max_skills=1)
    call = examples[0]["messages"][2]["tool_calls"][0]
    call["function"]["arguments"] = json.dumps({"bogus": 1})

    with pytest.raises(ValueError, match="invalid arguments"):
        validate_agentic_sft_examples(examples)
