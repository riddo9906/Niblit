"""Automatic Retry Codex action for decided external Codex approvals."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from modules import codex_approval_retry as car

APPROVAL_ID = "niblit-apr-" + "r" * 43


def _pending_result():
    return {
        "chat_model_id": "codex/gpt-5.6-luna",
        "workspace": {"workspace_id": "chat"},
        "pending_approvals": [{
            "approval_id": APPROVAL_ID,
            "tool": "niblit_shared_edit",
            "arguments": {
                "path": "ROADMAP.md",
                "old_text": "old line",
                "new_text": "new line",
            },
        }],
        "tool_trace": [],
    }


def _context(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    stored = car.remember_pending_approvals(
        _pending_result(),
        task="Update the roadmap line.",
        model="codex/gpt-5.6-luna",
        workspace_id="research",
        request_id="req-1",
    )
    assert stored == [APPROVAL_ID]
    context = car.retry_context(APPROVAL_ID)
    assert context is not None
    return context


def _approval_record(status="approved", **overrides):
    record = {
        "approval_id": APPROVAL_ID,
        "principal_id": "chatgpt.user",
        "tool_name": "niblit_shared_edit",
        "workspace_root": r"D:\NiblitAIOS\workspace",
        "status": status,
        "expires_at": 9_999_999_999.0,
    }
    record.update(overrides)
    return record


def test_remember_context_and_build_same_call_retry_tasks(tmp_path, monkeypatch):
    context = _context(tmp_path, monkeypatch)
    assert context["tool"] == "niblit_shared_edit"
    assert context["arguments"]["old_text"] == "old line"
    assert context["workspace_id"] == "chat"
    assert context["model"] == "codex/gpt-5.6-luna"

    prompt, arguments = car.build_retry_task(
        context, approval_id=APPROVAL_ID, decision="approve_once",
        tool_name="niblit_shared_edit",
    )
    assert arguments == {
        "path": "ROADMAP.md",
        "old_text": "old line",
        "new_text": "new line",
        "approval_id": APPROVAL_ID,
    }
    assert APPROVAL_ID in prompt
    assert "approved once" in prompt
    assert "old line" in prompt
    assert "same argument values" in prompt
    assert "no other tool calls" in prompt

    context["arguments"]["approval_id"] = ""
    denied_prompt, denied_args = car.build_retry_task(
        context, approval_id=APPROVAL_ID, decision="deny",
        tool_name="niblit_shared_edit",
    )
    assert denied_args["approval_id"] == APPROVAL_ID
    assert denied_args["path"] == "ROADMAP.md"
    assert "denied" in denied_prompt
    assert "same call" in denied_prompt


def test_retry_context_skips_large_arguments_and_expires(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    huge = _pending_result()
    huge["pending_approvals"][0]["arguments"] = {
        "path": "ROADMAP.md", "old_text": "x" * 13_000, "new_text": "y",
    }
    assert car.remember_pending_approvals(huge, task="edit") == []
    assert car.retry_context(APPROVAL_ID) is None

    monkeypatch.setattr(car, "CONTEXT_TTL_SECONDS", 0)
    car.remember_pending_approvals(_pending_result(), task="edit")
    assert car.retry_context(APPROVAL_ID) is None


def test_retry_uses_codex_harness_with_decided_approval_id(tmp_path, monkeypatch):
    _context(tmp_path, monkeypatch)
    monkeypatch.setattr("modules.approval_authority.approval_record",
                        lambda approval_id: _approval_record("approved"))
    captured = {}

    def fake_run_task(**kwargs):
        captured.update(kwargs)
        return {
            "chat_model_id": "codex/gpt-5.6-luna",
            "reply": "The approved edit applied.",
            "request_id": "retry-request-1",
            "pending_approvals": [],
            "tool_trace": [{"tool": "niblit_shared_edit", "status": "success"}],
        }

    monkeypatch.setattr("modules.harness_runtime.run_task", fake_run_task)
    outcome = car.run_codex_approval_retry(APPROVAL_ID, request_id="retry-request-1")
    assert outcome["decision"] == "approve_once"
    assert outcome["approval_status"] == "approved"
    assert outcome["tool"] == "niblit_shared_edit"
    assert outcome["result"]["reply"] == "The approved edit applied."
    assert captured["harness_id"] == "codex"
    assert captured["model"] == "gpt-5.6-luna"
    assert captured["workspace_id"] == "chat"
    assert captured["request_id"] == "retry-request-1"
    assert APPROVAL_ID in captured["task"]
    assert '"approval_id": "' + APPROVAL_ID + '"' in captured["task"]
    assert '"old_text": "old line"' in captured["task"]


def test_retry_allows_denial_and_refuses_invalid_approval_states(tmp_path, monkeypatch):
    _context(tmp_path, monkeypatch)
    captured = {}

    def fake_run_task(**kwargs):
        captured.update(kwargs)
        return {"chat_model_id": "codex/gpt-5.6-luna", "reply": "Core refused the denied edit."}

    monkeypatch.setattr("modules.harness_runtime.run_task", fake_run_task)
    monkeypatch.setattr("modules.approval_authority.approval_record",
                        lambda approval_id: _approval_record("denied"))
    outcome = car.run_codex_approval_retry(APPROVAL_ID)
    assert outcome["decision"] == "deny"
    assert outcome["approval_status"] == "denied"
    assert "denied" in captured["task"]

    cases = [
        ("pending", _approval_record("pending"), "approval_not_decided"),
        ("consumed", _approval_record("consumed"), "approval_already_consumed"),
        ("expired", _approval_record("expired"), "approval_expired"),
        ("expired-approved", _approval_record("approved", expires_at=1.0), "approval_expired"),
    ]
    for label, record, code in cases:
        monkeypatch.setattr("modules.approval_authority.approval_record",
                            lambda approval_id, record=record: record)
        with pytest.raises(car.CodexRetryError) as exc:
            car.run_codex_approval_retry(APPROVAL_ID)
        assert exc.value.code == code, label


def test_retry_refuses_missing_context_tool_mismatch_and_bad_id(monkeypatch, tmp_path):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr("modules.approval_authority.approval_record",
                        lambda approval_id: _approval_record("approved"))
    with pytest.raises(car.CodexRetryError) as exc:
        car.run_codex_approval_retry(APPROVAL_ID)
    assert exc.value.code == "codex_retry_context_unavailable"
    assert exc.value.status == 409

    _context(tmp_path, monkeypatch)
    monkeypatch.setattr("modules.approval_authority.approval_record",
                        lambda approval_id: _approval_record("approved", tool_name="other_tool"))
    with pytest.raises(car.CodexRetryError) as exc:
        car.run_codex_approval_retry(APPROVAL_ID)
    assert exc.value.code == "codex_retry_tool_mismatch"

    for bad in ("", "niblit-apr-short", "not-an-approval"):
        with pytest.raises(car.CodexRetryError) as exc:
            car.run_codex_approval_retry(bad)
        assert exc.value.code == "approval_id_invalid"
        assert exc.value.status == 404


def test_operator_retry_route_requires_operator_and_returns_automatic_payload(monkeypatch):
    import server
    from fastapi import HTTPException

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: True)
    monkeypatch.setattr(server, "_local_operator_principal_context", lambda request: {
        "principal_id": "human.local_operator", "role": "niblit.operator",
    })
    monkeypatch.setattr(car, "run_codex_approval_retry", lambda approval_id: {
        "approval_id": approval_id,
        "decision": "approve_once",
        "approval_status": "approved",
        "tool": "niblit_shared_edit",
        "result": {
            "chat_model_id": "codex/gpt-5.6-luna",
            "reply": "The approved edit applied.",
            "request_id": "retry-1",
            "pending_approvals": [],
            "tool_trace": [{
                "tool": "niblit_shared_edit",
                "status": "success",
                "arguments": {"path": "ROADMAP.md", "approval_id": APPROVAL_ID},
            }],
        },
    })
    response = asyncio.run(server.operator_approval_retry(APPROVAL_ID, SimpleNamespace()))
    body = json.loads(response.body)
    assert response.status_code == 200
    assert body["approval_id"] == APPROVAL_ID
    assert body["decision"] == "approve_once"
    assert body["approval_status"] == "approved"
    assert body["approval_recorded"] is True
    assert body["retry"] == {
        "approval_id": APPROVAL_ID,
        "tool": "niblit_shared_edit",
        "decision": "approve_once",
        "automatic": True,
    }
    assert body["source"] == "codex_cli"
    assert body["text"] == "The approved edit applied."
    assert body["tool_trace"][0]["status"] == "success"

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: False)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(server.operator_approval_retry(APPROVAL_ID, SimpleNamespace()))
    assert exc.value.status_code == 403

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: True)
    monkeypatch.setattr(server, "_local_operator_principal_context", lambda request: {
        "principal_id": "not.operator", "role": "niblit.external_agent",
    })
    with pytest.raises(HTTPException) as exc:
        asyncio.run(server.operator_approval_retry(APPROVAL_ID, SimpleNamespace()))
    assert exc.value.status_code == 403


def test_operator_retry_route_surfaces_retry_refusals(monkeypatch):
    import server
    from fastapi import HTTPException

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: True)
    monkeypatch.setattr(server, "_local_operator_principal_context", lambda request: {
        "principal_id": "human.local_operator", "role": "niblit.operator",
    })

    def refuse(approval_id):
        raise car.CodexRetryError("approval_not_decided", "approve or deny first", 409)

    monkeypatch.setattr(car, "run_codex_approval_retry", refuse)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(server.operator_approval_retry(APPROVAL_ID, SimpleNamespace()))
    assert exc.value.status_code == 409
    assert "approval_not_decided" in str(exc.value.detail)
