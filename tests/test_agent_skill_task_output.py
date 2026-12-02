from __future__ import annotations

import json

import pytest

from modules.agent_skill_task_output import build_skill_task_output


def test_skill_task_output_has_stable_paper_only_contract():
    result = build_skill_task_output(
        task_id="task-abc",
        skill_name="niblit-native-gguf-engine-ops",
        doctor_status="pass",
        gguf_valid=True,
        cognition_summary={"route": "core-to-cloud", "confidence": 0.91},
        findings=["GGUF metadata validated", "Runtime reference 123456789 is redacted"],
        source_provenance=["cloud validator"],
    )

    assert result["schema"] == "niblit.skill-task-output/1"
    assert result["doctor_status"] == "PASS"
    assert result["gguf_status"] == "valid"
    assert result["authority"] == "niblit-core"
    assert result["trading"]["backend_default"] == "paper"
    assert result["trading"]["execution_authorized"] is False
    assert result["trading"]["demo_live_approval_required"] is True
    assert result["trading"]["broker_position_projection"] == "unavailable_protected_position_boundary"
    assert "123456789" not in json.dumps(result)


def test_skill_task_output_redacts_secret_fields_and_long_references():
    result = build_skill_task_output(
        task_id="task-xyz",
        skill_name="doctor",
        cognition_summary={
            "token": "never-return-this",
            "nested": {"api_key": "also-secret", "summary": "reference 9988776655"},
        },
        findings=["credential 112233445566"],
    )

    encoded = json.dumps(result)
    assert "never-return-this" not in encoded
    assert "also-secret" not in encoded
    assert "9988776655" not in encoded
    assert "112233445566" not in encoded
    assert "[redacted]" in encoded


@pytest.mark.parametrize("status", ["ready", "unknown-status", ""])
def test_skill_task_output_rejects_invalid_doctor_status(status):
    with pytest.raises(ValueError):
        build_skill_task_output("task", "skill", doctor_status=status)


def test_skill_task_output_requires_typed_inputs():
    with pytest.raises(ValueError):
        build_skill_task_output("", "skill")
    with pytest.raises(TypeError):
        build_skill_task_output("task", "skill", gguf_valid="yes")
