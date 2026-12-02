from __future__ import annotations

from fastapi.testclient import TestClient

from modules import approval_authority, agent_task_engine, governance_core_integration
from modules.agent_task_engine import TaskEngine, _StoreGateway
from modules.control_api import READ_ONLY_ENV, TOKEN_ENV
import server


def _engine(tmp_path):
    return TaskEngine(gateway=_StoreGateway(tmp_path / "agent-tasks.sqlite3"))


def _headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Origin": "http://127.0.0.1:5173",
    }


def test_task_control_api_full_digest_approval_checkpoint_dry_run(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "core-approvals.sqlite3"))
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(governance_core_integration, "get_configured_adapter", lambda: None)

    engine = _engine(tmp_path)
    task = engine.create(
        "one bounded dry-run write",
        [{
            "capability": "desktop_write_file",
            "workspace_id": "code",
            "arguments": {
                "path": r"D:\\NiblitAIOS\\tmp\\acceptance-dry-run.txt",
                "content": "test payload only",
                "dry_run": True,
            },
        }],
    )
    monkeypatch.setattr(agent_task_engine, "get_task_engine", lambda: engine)
    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: True)

    dispatched = []

    def dry_run_dispatch(capability, arguments, context):
        dispatched.append((capability, dict(arguments), dict(context)))
        return {
            "status": "success",
            "result": {"dry_run": True, "mutated": False, "receipt": "simulated-only"},
        }

    monkeypatch.setattr(server, "_governed_invoke", lambda request_id: dry_run_dispatch)
    client = TestClient(server.app)
    headers = _headers(token)

    authorized = client.post(
        f"/api/tasks/{task['id']}/control",
        json={"action": "authorize", "confirmed": True},
        headers=headers,
    )
    assert authorized.status_code == 200
    assert authorized.json()["state"] == "AUTHORIZED"

    approved = client.post(
        f"/api/tasks/{task['id']}/control",
        json={"action": "approve", "step": 0, "confirmed": True},
        headers=headers,
    )
    assert approved.status_code == 200
    assert approved.json()["steps"][0]["approved"] is True
    assert approved.json()["steps"][0]["approval_consumed"] is False

    ran = client.post(
        f"/api/tasks/{task['id']}/control",
        json={"action": "run", "confirmed": True},
        headers=headers,
    )
    assert ran.status_code == 200
    assert ran.json()["state"] == "COMPLETED"
    assert ran.json()["steps"][0]["approved"] is True
    assert ran.json()["steps"][0]["approval_consumed"] is True
    assert len(dispatched) == 1
    assert dispatched[0][1]["dry_run"] is True

    events = engine.events(task["id"])
    receipts = [event for event in events if event["kind"] == "operator.approval.consumed"]
    assert [event["payload"]["action"] for event in receipts] == ["authorize", "approve", "run"]
    assert len({event["payload"]["action_digest"] for event in receipts}) == 3
    assert all(len(event["payload"]["action_digest"]) == 64 for event in receipts)
    assert any(event["kind"] == "step.approval.consumed" for event in events)
    assert any(event["kind"] == "step.completed" for event in events)
    assert "approval_id" not in repr(receipts)
    assert approval_authority.pending_approvals() == []


def test_task_control_api_rejects_confirmation_outside_trusted_operator_ui(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "core-approvals.sqlite3"))
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)

    engine = _engine(tmp_path)
    task = engine.create(
        "must remain planned",
        [{
            "capability": "desktop_write_file",
            "workspace_id": "code",
            "arguments": {"path": "D:/NiblitAIOS/tmp/never-written.txt"},
        }],
    )
    monkeypatch.setattr(agent_task_engine, "get_task_engine", lambda: engine)
    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: False)

    response = TestClient(server.app).post(
        f"/api/tasks/{task['id']}/control",
        json={"action": "authorize", "confirmed": True},
        headers=_headers(token),
    )
    assert response.status_code == 403
    assert engine.get(task["id"])["state"] == "PLANNED"
    assert not (tmp_path / "core-approvals.sqlite3").exists()
