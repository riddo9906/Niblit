"""The governed training approval must fail closed. F9 regression tests.

Before this file, `_request_approval` returned True when the approval authority
was missing, when the decision was never awaited, and on any exception. These
tests exist so that behaviour cannot come back.
"""

from __future__ import annotations

import pytest

from modules.governed_training_pipeline import (
    APPROVAL_TOOL_NAME,
    GovernedTrainingPipeline,
    approval_decision,
)

PAYLOAD = {"topic": "memory provenance", "candidate_count": 4, "mean_score": 0.71, "trace_id": "t-1"}
BINDING = {"principal": "ale.pipeline", "tool_name": APPROVAL_TOOL_NAME, "workspace_root": "D:/x"}


def test_no_approval_id_refuses():
    allowed, reason = approval_decision(PAYLOAD, approval_id="", **BINDING)
    assert allowed is False
    assert reason == "approval_required"


def test_authority_error_refuses_and_names_the_code():
    class Error(Exception):
        code = "approval_expired"

    def consume(**kwargs):
        raise Error("expired")

    allowed, reason = approval_decision(PAYLOAD, approval_id="abc", consume=consume, **BINDING)
    assert allowed is False
    assert reason == "approval_refused:approval_expired"


def test_non_consumed_status_refuses():
    allowed, reason = approval_decision(
        PAYLOAD, approval_id="abc", consume=lambda **k: {"status": "pending"}, **BINDING
    )
    assert allowed is False
    assert reason == "approval_not_consumed:pending"


def test_receipt_without_consumption_refuses():
    allowed, reason = approval_decision(
        PAYLOAD, approval_id="abc", consume=lambda **k: {"audit_recorded": True}, **BINDING
    )
    assert allowed is False
    assert reason == "approval_not_consumed:receipt_without_consumption"


def test_missing_receipt_refuses():
    allowed, reason = approval_decision(
        PAYLOAD, approval_id="abc", consume=lambda **k: None, **BINDING
    )
    assert allowed is False
    assert reason == "approval_receipt_missing"


def test_consumed_approval_allows():
    seen = {}

    def consume(**kwargs):
        seen.update(kwargs)
        return {"consumed": True, "audit_recorded": True}

    allowed, reason = approval_decision(PAYLOAD, approval_id="abc", consume=consume, **BINDING)
    assert allowed is True and reason == "approval_consumed"
    assert seen["action"] == PAYLOAD
    assert seen["tool_name"] == APPROVAL_TOOL_NAME
    assert seen["approval_id"] == "abc"


def test_pipeline_refuses_when_the_authority_is_absent(monkeypatch):
    """The old fail-open path: flag on, no RuntimeManager, no approval."""
    monkeypatch.setenv("NIBLIT_ALE_GOVERNED_APPROVAL_REQUIRED", "1")
    monkeypatch.delenv("NIBLIT_ALE_APPROVAL_ID", raising=False)
    pipeline = GovernedTrainingPipeline(runtime_manager=None)
    assert pipeline._request_approval("topic", 3, 0.8, "trace-9") is False


def test_real_approval_from_core_is_consumed_and_allowed(monkeypatch, tmp_path):
    """The bug Gordon found: Core returns {"consumed": True}, not a status."""
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "approvals.sqlite3"))
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    from modules import approval_authority as aa

    action = dict(PAYLOAD)
    issued = aa.issue_approval(
        principal_id=BINDING["principal"],
        tool_name=APPROVAL_TOOL_NAME,
        workspace_root=BINDING["workspace_root"],
        action=action,
    )
    approval_id = issued["approval_id"]
    aa.approve_approval(
        approval_id=approval_id,
        principal_id=BINDING["principal"],
        tool_name=APPROVAL_TOOL_NAME,
        workspace_root=BINDING["workspace_root"],
        action=action,
        approved_by="riyaad",
        approver_role="niblit.operator",
        channel="operator_ui",
    )

    allowed, reason = approval_decision(
        action,
        approval_id=approval_id,
        principal=BINDING["principal"],
        tool_name=APPROVAL_TOOL_NAME,
        workspace_root=BINDING["workspace_root"],
    )
    assert allowed is True, reason
    assert reason == "approval_consumed"

    again, why = approval_decision(
        action,
        approval_id=approval_id,
        principal=BINDING["principal"],
        tool_name=APPROVAL_TOOL_NAME,
        workspace_root=BINDING["workspace_root"],
    )
    assert again is False
    assert why == "approval_refused:approval_replayed"


def test_pipeline_still_allows_when_the_gate_is_off(monkeypatch):
    monkeypatch.setenv("NIBLIT_ALE_GOVERNED_APPROVAL_REQUIRED", "0")
    pipeline = GovernedTrainingPipeline()
    assert pipeline._request_approval("topic", 3, 0.8, "trace-9") is True


def test_pipeline_consumes_a_supplied_approval(monkeypatch):
    monkeypatch.setenv("NIBLIT_ALE_GOVERNED_APPROVAL_REQUIRED", "1")
    pipeline = GovernedTrainingPipeline()
    pipeline.approval_id = "approval-1"
    calls = {}

    def fake_consume(approval_id, principal_id, tool_name, workspace_root, action):
        calls.update(
            {
                "approval_id": approval_id,
                "tool_name": tool_name,
                "action": action,
            }
        )
        return {"consumed": True, "audit_recorded": True}

    monkeypatch.setattr("modules.approval_authority.consume_approval", fake_consume)
    assert pipeline._request_approval("memory provenance", 4, 0.71, "t-1") is True
    assert calls["approval_id"] == "approval-1"
    assert calls["tool_name"] == APPROVAL_TOOL_NAME
    assert calls["action"]["trace_id"] == "t-1"
    assert calls["action"]["candidate_count"] == 4


def test_pipeline_refuses_when_consume_raises(monkeypatch):
    monkeypatch.setenv("NIBLIT_ALE_GOVERNED_APPROVAL_REQUIRED", "1")
    pipeline = GovernedTrainingPipeline()
    pipeline.approval_id = "approval-2"

    def broken(**kwargs):
        raise RuntimeError("authority down")

    monkeypatch.setattr("modules.approval_authority.consume_approval", broken)
    assert pipeline._request_approval("topic", 1, 0.5, "t-2") is False
