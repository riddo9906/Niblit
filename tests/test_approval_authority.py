"""Tests for Core-owned canonical, single-use operator approvals."""
from __future__ import annotations

import pytest

from modules import approval_authority as authority


@pytest.fixture()
def approval_db(tmp_path, monkeypatch):
    monkeypatch.setattr(authority, "_database_path",
                        lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(authority, "_record_core_audit", lambda *args, **kwargs: True)
    return tmp_path / "core-approvals.sqlite3"


def binding(action=None):
    return {
        "principal_id": "human.operator",
        "tool_name": "desktop_write_file",
        "workspace_root": r"D:\NiblitAIOS\repositories\Niblit",
        "action": action or {
            "target_path": r"D:\NiblitAIOS\repositories\Niblit\notes\approved.txt",
            "mode": "create",
            "content_sha256": "a" * 64,
        },
    }


def issue(*, approved=True):
    value = binding()
    entry = authority.issue_approval(
        principal_id=value["principal_id"],
        tool_name=value["tool_name"],
        workspace_root=value["workspace_root"],
        action=value["action"],
        ttl_seconds=120,
    )
    if approved:
        authority.approve_approval(
            approval_id=entry["approval_id"],
            principal_id=value["principal_id"],
            tool_name=value["tool_name"],
            workspace_root=value["workspace_root"],
            action=value["action"],
            approved_by="human.operator",
            approver_role="niblit.operator",
            channel="desktop",
        )
    return entry


def consume(approval_id, value=None, now=None):
    value = value or binding()
    return authority.consume_approval(
        approval_id=approval_id,
        principal_id=value["principal_id"],
        tool_name=value["tool_name"],
        workspace_root=value["workspace_root"],
        action=value["action"],
        now=now,
    )


def test_canonical_digest_is_order_independent():
    first = {"target": "a", "content": {"b": 2, "a": 1}}
    second = {"content": {"a": 1, "b": 2}, "target": "a"}
    assert authority.canonical_action_digest(
        principal_id="p", tool_name="t", workspace_root="r", action=first
    ) == authority.canonical_action_digest(
        principal_id="p", tool_name="t", workspace_root="r", action=second
    )


def test_denied_approval_is_terminal_and_audited(approval_db):
    entry = issue(approved=False)
    value = binding()
    denied = authority.deny_approval(
        approval_id=entry["approval_id"],
        principal_id=value["principal_id"], tool_name=value["tool_name"],
        workspace_root=value["workspace_root"], action=value["action"],
        denied_by="human.operator", denied_role="niblit.operator",
        channel="phone",
    )
    assert denied["denied"] is True
    assert denied["denied_by"] == "human.operator"
    with pytest.raises(authority.ApprovalAuthorityError) as refused:
        consume(entry["approval_id"])
    assert refused.value.code == "approval_denied"


def test_pending_approval_cannot_be_consumed_without_human_decision(approval_db):
    entry = issue(approved=False)
    with pytest.raises(authority.ApprovalAuthorityError) as pending:
        consume(entry["approval_id"])
    assert pending.value.code == "approval_not_approved"
    assert authority.pending_approvals()[0]["status"] == "pending"


def test_approval_binds_principal_tool_workspace_and_action(approval_db):
    entry = issue()
    receipt = consume(entry["approval_id"])
    assert receipt["consumed"] is True
    assert receipt["approved_by"] == "human.operator"
    assert receipt["channel"] == "desktop"
    with pytest.raises(authority.ApprovalAuthorityError) as replay:
        consume(entry["approval_id"])
    assert replay.value.code == "approval_replayed"


def test_digest_mismatch_does_not_consume_valid_approval(approval_db):
    entry = issue()
    altered = binding({"target_path": "different.txt", "mode": "create",
                       "content_sha256": "b" * 64})
    with pytest.raises(authority.ApprovalAuthorityError) as mismatch:
        consume(entry["approval_id"], altered)
    assert mismatch.value.code == "approval_digest_mismatch"
    assert consume(entry["approval_id"])["consumed"] is True


def test_principal_tool_and_workspace_mismatch_are_denied(approval_db):
    entry = issue()
    wrong_principal = binding()
    wrong_principal["principal_id"] = "gemini.collaborator"
    with pytest.raises(authority.ApprovalAuthorityError) as principal_error:
        consume(entry["approval_id"], wrong_principal)
    assert principal_error.value.code == "approval_principal_mismatch"

    entry2 = issue()
    wrong_tool = binding()
    wrong_tool["tool_name"] = "desktop_run_bounded_command"
    with pytest.raises(authority.ApprovalAuthorityError) as tool_error:
        consume(entry2["approval_id"], wrong_tool)
    assert tool_error.value.code == "approval_tool_mismatch"

    entry3 = issue()
    wrong_root = binding()
    wrong_root["workspace_root"] = r"D:\NiblitAIOS\repositories\niblit-cloud-server"
    with pytest.raises(authority.ApprovalAuthorityError) as root_error:
        consume(entry3["approval_id"], wrong_root)
    assert root_error.value.code == "approval_workspace_mismatch"


def test_expired_approval_is_marked_expired(approval_db):
    entry = issue()
    with pytest.raises(authority.ApprovalAuthorityError) as expired:
        consume(entry["approval_id"], now=entry["expires_at"] + 1)
    assert expired.value.code == "approval_expired"

def test_issue_and_decision_roll_back_when_audit_is_unavailable(approval_db, monkeypatch):
    value = binding()
    def fail_issued(action, outcome, *args, **kwargs):
        if outcome == "issued":
            raise OSError("audit store unavailable")
        return True
    monkeypatch.setattr(authority, "_record_core_audit", fail_issued)
    with pytest.raises(authority.ApprovalAuthorityError) as issued_error:
        authority.issue_approval(
            principal_id=value["principal_id"], tool_name=value["tool_name"],
            workspace_root=value["workspace_root"], action=value["action"], ttl_seconds=120,
        )
    assert issued_error.value.code == "audit_unavailable"
    assert authority.approval_history("desktop_write_file") == []

    monkeypatch.setattr(authority, "_record_core_audit", lambda *a, **k: True)
    entry = issue(approved=False)
    def fail_approved(action, outcome, *args, **kwargs):
        if outcome == "approved":
            raise OSError("audit store unavailable")
        return True
    monkeypatch.setattr(authority, "_record_core_audit", fail_approved)
    with pytest.raises(authority.ApprovalAuthorityError) as approve_error:
        authority.approve_approval(
            approval_id=entry["approval_id"], principal_id=value["principal_id"],
            tool_name=value["tool_name"], workspace_root=value["workspace_root"],
            action=value["action"], approved_by="human.operator",
            approver_role="niblit.operator", channel="desktop",
        )
    assert approve_error.value.code == "audit_unavailable"
    assert authority.pending_approvals()[0]["status"] == "pending"


def test_consume_rolls_back_when_audit_is_unavailable_and_can_retry(approval_db, monkeypatch):
    entry = issue()
    def fail_consumed(action, outcome, *args, **kwargs):
        if outcome == "consumed":
            raise OSError("audit store unavailable")
        return True
    monkeypatch.setattr(authority, "_record_core_audit", fail_consumed)
    with pytest.raises(authority.ApprovalAuthorityError) as consume_error:
        consume(entry["approval_id"])
    assert consume_error.value.code == "audit_unavailable"
    assert authority.approval_record(entry["approval_id"])["status"] == "approved"

    monkeypatch.setattr(authority, "_record_core_audit", lambda *a, **k: True)
    assert consume(entry["approval_id"])["consumed"] is True


def test_approval_lifecycle_writes_canonical_audit_rows(tmp_path, monkeypatch):
    import sqlite3
    from modules.capability_registry import get_capability_registry, reset_capability_registry

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(authority, "_database_path", lambda: tmp_path / "core-approvals.sqlite3")
    reset_capability_registry()
    try:
        entry = issue()
        consume(entry["approval_id"])
        connection = sqlite3.connect(str(tmp_path / "capability_registry.db"))
        try:
            rows = connection.execute(
                "SELECT subject, outcome FROM audit_events "
                "WHERE event='core.approval.lifecycle' ORDER BY id"
            ).fetchall()
        finally:
            connection.close()
        assert rows == [
            ("approval.issue", "admission"),
            ("approval.issue", "issued"),
            ("approval.decide", "admission"),
            ("approval.decide", "approved"),
            ("approval.consume", "admission"),
            ("approval.consume", "consumed"),
        ]
    finally:
        reset_capability_registry()


def test_pending_approval_queue_is_read_only_when_store_is_absent(tmp_path, monkeypatch):
    target = tmp_path / "not-created" / "approvals.sqlite3"
    monkeypatch.setattr(authority, "_database_path", lambda: target)
    assert authority.pending_approvals() == []
    assert not target.parent.exists()
