"""Contract tests for additive multi-executor governance schemas."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

ROOT = Path(__file__).resolve().parents[1] / "contracts" / "governance"


def load(name: str):
    return json.loads((ROOT / name).read_text(encoding="utf-8"))


def test_governance_schemas_are_valid_draft_2020_12():
    for name in (
        "multi-executor-handoff.v1.schema.json",
        "task-create-normalized.v1.schema.json",
        "task-create-core-native.v1.schema.json",
    ):
        Draft202012Validator.check_schema(load(name))


def test_all_track_handoffs_validate():
    validator = Draft202012Validator(load("multi-executor-handoff.v1.schema.json"))
    examples = sorted((ROOT / "examples").glob("*.json"))
    assert {p.stem for p in examples} == {
        "bountyforge", "niblit-arch", "niblit-mcp-gpt", "niblit-gguf-market"
    }
    for path in examples:
        validator.validate(json.loads(path.read_text(encoding="utf-8")))


def test_native_task_wire_contract_matches_current_core_step_shape():
    validator = Draft202012Validator(load("task-create-core-native.v1.schema.json"))
    validator.validate({
        "intent": "security-audit-target-discovery",
        "objective": "List registered audit targets.",
        "steps": [{"capability": "niblit_security_audit_list_targets", "arguments": {}}],
    })
    with pytest.raises(ValidationError):
        validator.validate({
            "intent": "security-audit-target-discovery",
            "steps": [{"capability": "niblit_security_audit_list_targets",
                       "arguments": {}, "read_only": True}],
        })


def test_normalized_handoff_step_accepts_metadata_but_not_governance_claims():
    validator = Draft202012Validator(load("task-create-normalized.v1.schema.json"))
    validator.validate({
        "intent": "security-audit-target-discovery",
        "objective": "List registered audit targets.",
        "steps": [{
            "capability_id": "niblit.security.audit.list_targets",
            "workspace_id": "code",
            "arguments": {},
            "metadata": {"track": "niblit-mcp-gpt", "executor": "gpt"},
        }],
    })
    with pytest.raises(ValidationError):
        validator.validate({
            "intent": "security-audit-target-discovery",
            "objective": "List registered audit targets.",
            "steps": [{
                "capability_id": "niblit.security.audit.list_targets",
                "arguments": {},
                "read_only": True,
            }],
        })


def test_desktop_policy_keeps_mutations_approval_gated_and_gemini_read_only():
    policy = load("desktop-tool-policy.v1.json")
    tools = policy["tools"]
    assert tools["desktop_list_dir"]["read_only"] is True
    assert tools["desktop_read_file"]["approval_required"] is False
    for name in ("desktop_write_file", "desktop_run_bounded_command"):
        assert tools[name]["read_only"] is False
        assert tools[name]["approval_required"] is True
        assert tools[name]["approval_actor"] == "human.operator"
    gemini = policy["role_rules"]["gemini.collaborator"]
    assert gemini["scopes"] == [
        "niblit.read",
        "niblit.tasks.write",
        "niblit.engineering",
        "niblit.research.write",
    ]
    assert gemini["deny"] == [
        "niblit.approve",
        "desktop_write_file",
        "desktop_run_bounded_command",
        "trading.live",
    ]
