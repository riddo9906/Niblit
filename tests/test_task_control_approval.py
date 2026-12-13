from __future__ import annotations

import json

import pytest

from modules import approval_authority
from modules import governance_core_integration as integration


@pytest.fixture
def isolated_authority(tmp_path, monkeypatch):
    db_path = tmp_path / "core-approvals.sqlite3"
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(db_path))
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(integration, "get_configured_adapter", lambda: None)
    return db_path


def task_record():
    return {
        "id": "task-binding-test",
        "state": "AUTHORIZED",
        "steps": [{
            "idx": 2,
            "capability": "desktop_write_file",
            "arguments": {"path": r"D:\\NiblitAIOS\\tmp\\approval-test.txt", "content": "sample"},
            "workspace_id": "code",
            "governance": {"tool_name": "desktop_write_file"},
            "status": "pending",
            "approved": False,
        }],
    }


def digest(task, *, principal="core.operator.ui", action="approve"):
    binding = integration.build_task_control_binding(
        task, action=action,
        step_index=int(task["steps"][0]["idx"]) if action == "approve" else None,
    )
    return approval_authority.canonical_action_digest(
        principal_id=principal,
        tool_name="agent_task.control",
        workspace_root=r"D:\\NiblitAIOS",
        action=binding,
    )


def test_task_binding_is_secret_safe_and_binds_all_step_dimensions():
    task = task_record()
    binding = integration.build_task_control_binding(task, action="approve", step_index=2)
    encoded = json.dumps(binding, sort_keys=True)
    assert binding["task_id"] == task["id"]
    assert binding["step_index"] == 2
    assert binding["steps"][0]["capability"] == "desktop_write_file"
    assert binding["steps"][0]["tool_name"] == "desktop_write_file"
    assert binding["steps"][0]["workspace_id"] == "code"
    assert len(binding["steps"][0]["canonical_arguments_sha256"]) == 64
    assert "sample" not in encoded
    assert "approval-test.txt" not in encoded


@pytest.mark.parametrize("mutation", [
    lambda task: task.update(id="task-other"),
    lambda task: task["steps"][0].update(capability="desktop_edit_file"),
    lambda task: task["steps"][0].update(arguments={"path": "other", "content": "sample"}),
    lambda task: task["steps"][0].update(workspace_id="research"),
    lambda task: task["steps"][0].update(idx=3),
    lambda task: task["steps"][0]["governance"].update(tool_name="desktop_edit_file"),
])
def test_digest_changes_when_any_step_binding_dimension_changes(mutation):
    original = task_record()
    changed = task_record()
    mutation(changed)
    assert digest(original) != digest(changed)


def test_digest_binds_principal_and_workspace_root():
    task = task_record()
    binding = integration.build_task_control_binding(task, action="approve", step_index=2)
    baseline = approval_authority.canonical_action_digest(
        principal_id="core.operator.ui", tool_name="agent_task.control",
        workspace_root=r"D:\\NiblitAIOS", action=binding,
    )
    assert baseline != approval_authority.canonical_action_digest(
        principal_id="different.operator", tool_name="agent_task.control",
        workspace_root=r"D:\\NiblitAIOS", action=binding,
    )
    assert baseline != approval_authority.canonical_action_digest(
        principal_id="core.operator.ui", tool_name="agent_task.control",
        workspace_root=r"D:\\BountyForge", action=binding,
    )


def test_operator_task_receipt_is_consumed_once_and_raw_id_is_not_returned(isolated_authority):
    task = task_record()
    binding = integration.build_task_control_binding(task, action="approve", step_index=2)
    result = integration.authorize_operator_task_control(
        action="approve", task_id=task["id"], binding=binding,
        workspace_root=r"D:\\NiblitAIOS", operator_confirmed=True,
        approved_by="operator.test", channel="signed_operator",
    )
    assert result["ok"] is True
    assert result["consumed"] is True
    assert result["single_use"] is True
    assert result["durable_consumed"] is False
    assert len(result["action_digest"]) == 64
    assert "approval_id" not in result
    assert approval_authority.pending_approvals() == []


def test_unconfirmed_or_mismatched_task_control_cannot_issue_receipt(isolated_authority):
    task = task_record()
    binding = integration.build_task_control_binding(task, action="approve", step_index=2)
    refused = integration.authorize_operator_task_control(
        action="approve", task_id=task["id"], binding=binding,
        workspace_root=r"D:\\NiblitAIOS", operator_confirmed=False,
        approved_by="operator.test", channel="signed_operator",
    )
    mismatch = integration.authorize_operator_task_control(
        action="approve", task_id="different-task", binding=binding,
        workspace_root=r"D:\\NiblitAIOS", operator_confirmed=True,
        approved_by="operator.test", channel="signed_operator",
    )
    assert refused == {"ok": False, "reason": "operator_confirmation_required"}
    assert mismatch == {"ok": False, "reason": "task_control_binding_mismatch"}
    assert not isolated_authority.exists()


def test_task_binding_rejects_missing_workspace_and_protected_position():
    task = task_record()
    task["steps"][0]["workspace_id"] = ""
    with pytest.raises(ValueError, match="task_approval_step_binding_incomplete"):
        integration.build_task_control_binding(task, action="approve", step_index=2)

    task = task_record()
    task["steps"][0]["arguments"]["position_id"] = "622748453"
    with pytest.raises(ValueError, match="protected_position_excluded"):
        integration.build_task_control_binding(task, action="approve", step_index=2)
