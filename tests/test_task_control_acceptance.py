from __future__ import annotations

import base64
import hashlib

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient

from modules import approval_authority, agent_task_engine, governance_core_integration
from modules.agent_task_engine import TaskEngine, _StoreGateway
from modules.control_api import READ_ONLY_ENV, TOKEN_ENV
from modules.remote_operator_auth import VerifiedOperatorIdentity, canonical_challenge_message
from modules.remote_operator_bridge import DurableApprovalChallengeStore, EnrolledAndroidKeyRegistry
import server


def _engine(tmp_path):
    return TaskEngine(gateway=_StoreGateway(tmp_path / "agent-tasks.sqlite3"))


def _headers(token):
    return {
        "Authorization": f"Bearer {token}",
        "Origin": "https://niblit.ts.net",
    }


def _signed_operator_client(tmp_path, monkeypatch, token):
    monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    registry = EnrolledAndroidKeyRegistry(tmp_path / "android-keys.sqlite3")
    registry.enroll(
        identity=VerifiedOperatorIdentity(
            "operator@example.com", "android-node-01", "niblit-android", "tailscale_localapi_whois",
        ),
        public_key_der=public_der,
        allowed_scopes=[
            "agent_task.control.authorize",
            "agent_task.control.approve",
            "agent_task.control.run",
        ],
        operator_enrollment_confirmed=True,
    )
    delivered = []
    challenge_store = DurableApprovalChallengeStore(tmp_path / "approval-challenges.sqlite3")
    server.build_task_remote_operator_bridge(
        registry=registry,
        challenge_store=challenge_store,
        deliver_challenge=lambda identity, challenge: delivered.append(dict(challenge)) or True,
        allowed_logins={"operator@example.com"},
        localapi_whois=lambda _ip: {
            "user_login": "operator@example.com",
            "node_id": "android-node-01",
            "node_name": "niblit-android",
        },
    )
    client = TestClient(
        server.app, base_url="https://niblit.ts.net",
        client=("100.100.20.30", 43120), headers=_headers(token),
    )
    fingerprint = hashlib.sha256(public_der).hexdigest()
    return client, private_key, delivered, fingerprint


def _signed_control(client, private_key, delivered, fingerprint, task_id, action, step=None):
    payload = {"action": action}
    if step is not None:
        payload["step"] = step
    challenge_response = client.post(f"/api/tasks/{task_id}/control", json=payload)
    assert challenge_response.status_code == 202, challenge_response.text
    challenge_id = challenge_response.json()["challenge_id"]
    challenge = delivered[-1]
    signed_at = int(challenge["issued_at"])
    signature = private_key.sign(
        canonical_challenge_message(challenge, "approve_once", signed_at=signed_at,
                                    signer_public_key_fingerprint=fingerprint),
        ec.ECDSA(hashes.SHA256()),
    )
    response_payload = {
        **payload,
        "challenge_id": challenge_id,
        "decision": "approve_once",
        "signature_der_b64": base64.b64encode(signature).decode("ascii"),
        "signer_public_key_fingerprint": fingerprint,
        "signed_at": signed_at,
    }
    return client.post(f"/api/tasks/{task_id}/control", json=response_payload)


def test_task_control_api_signed_operator_digest_checkpoint_dry_run(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "core-approvals.sqlite3"))
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(governance_core_integration, "get_configured_adapter", lambda: None)
    monkeypatch.setattr(server, "_TASK_REMOTE_OPERATOR_BRIDGE", None)
    monkeypatch.setattr(server, "_TASK_REMOTE_OPERATOR_PENDING", {})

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
    dispatched = []

    def dry_run_dispatch(capability, arguments, context):
        dispatched.append((capability, dict(arguments), dict(context)))
        return {"status": "success", "result": {"dry_run": True, "mutated": False, "receipt": "simulated-only"}}

    monkeypatch.setattr(server, "_governed_invoke", lambda request_id: dry_run_dispatch)
    client, private_key, delivered, fingerprint = _signed_operator_client(tmp_path, monkeypatch, token)

    authorized = _signed_control(client, private_key, delivered, fingerprint, task["id"], "authorize")
    assert authorized.status_code == 200, authorized.text
    assert authorized.json()["state"] == "AUTHORIZED"

    approved = _signed_control(client, private_key, delivered, fingerprint, task["id"], "approve", 0)
    assert approved.status_code == 200, approved.text
    assert approved.json()["steps"][0]["approved"] is True
    assert approved.json()["steps"][0]["approval_consumed"] is False

    ran = _signed_control(client, private_key, delivered, fingerprint, task["id"], "run")
    assert ran.status_code == 200, ran.text
    assert ran.json()["state"] == "COMPLETED"
    assert ran.json()["steps"][0]["approved"] is True
    assert ran.json()["steps"][0]["approval_consumed"] is True
    assert len(dispatched) == 1 and dispatched[0][1]["dry_run"] is True

    events = engine.events(task["id"])
    receipts = [event for event in events if event["kind"] == "operator.approval.consumed"]
    assert [event["payload"]["action"] for event in receipts] == ["authorize", "approve", "run"]
    assert len({event["payload"]["action_digest"] for event in receipts}) == 3
    assert all(len(event["payload"]["action_digest"]) == 64 for event in receipts)
    assert any(event["kind"] == "step.approval.consumed" for event in events)
    assert any(event["kind"] == "step.completed" for event in events)
    assert "approval_id" not in repr(receipts)
    assert approval_authority.pending_approvals() == []


def test_task_control_api_rejects_forged_confirmed_boolean_without_signed_bridge(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    monkeypatch.setattr(server, "_TASK_REMOTE_OPERATOR_BRIDGE", None)
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "core-approvals.sqlite3"))
    engine = _engine(tmp_path)
    task = engine.create("must remain planned", [{
        "capability": "desktop_write_file", "workspace_id": "code",
        "arguments": {"path": "D:/NiblitAIOS/tmp/never-written.txt"},
    }])
    monkeypatch.setattr(agent_task_engine, "get_task_engine", lambda: engine)
    response = TestClient(server.app).post(
        f"/api/tasks/{task['id']}/control",
        json={"action": "authorize", "confirmed": True},
        headers=_headers(token),
    )
    assert response.status_code == 503
    assert engine.get(task["id"])["state"] == "PLANNED"
    assert not (tmp_path / "core-approvals.sqlite3").exists()


def test_task_control_signed_challenge_rejects_action_swap_and_replay(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "core-approvals.sqlite3"))
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(governance_core_integration, "get_configured_adapter", lambda: None)
    monkeypatch.setattr(server, "_TASK_REMOTE_OPERATOR_BRIDGE", None)
    monkeypatch.setattr(server, "_TASK_REMOTE_OPERATOR_PENDING", {})
    engine = _engine(tmp_path)
    task = engine.create("challenge binding must not be transferable", [{
        "capability": "desktop_write_file", "workspace_id": "code",
        "arguments": {"path": "D:/NiblitAIOS/tmp/binding-test.txt", "dry_run": True},
    }])
    monkeypatch.setattr(agent_task_engine, "get_task_engine", lambda: engine)
    client, private_key, delivered, fingerprint = _signed_operator_client(tmp_path, monkeypatch, token)

    created = client.post(f"/api/tasks/{task['id']}/control", json={"action": "authorize"})
    assert created.status_code == 202
    assert engine.get(task["id"])["state"] == "PLANNED"
    challenge_id = created.json()["challenge_id"]
    challenge = delivered[-1]
    signed_at = int(challenge["issued_at"])
    signature = private_key.sign(
        canonical_challenge_message(challenge, "approve_once", signed_at=signed_at,
                                    signer_public_key_fingerprint=fingerprint), ec.ECDSA(hashes.SHA256()),
    )
    signed = base64.b64encode(signature).decode("ascii")

    swapped = client.post(f"/api/tasks/{task['id']}/control", json={
        "action": "run", "challenge_id": challenge_id,
        "decision": "approve_once", "signature_der_b64": signed,
        "signer_public_key_fingerprint": fingerprint, "signed_at": signed_at,
    })
    assert swapped.status_code == 409
    assert engine.get(task["id"])["state"] == "PLANNED"

    accepted = client.post(f"/api/tasks/{task['id']}/control", json={
        "action": "authorize", "challenge_id": challenge_id,
        "decision": "approve_once", "signature_der_b64": signed,
        "signer_public_key_fingerprint": fingerprint, "signed_at": signed_at,
    })
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["state"] == "AUTHORIZED"

    replay = client.post(f"/api/tasks/{task['id']}/control", json={
        "action": "authorize", "challenge_id": challenge_id,
        "decision": "approve_once", "signature_der_b64": signed,
        "signer_public_key_fingerprint": fingerprint, "signed_at": signed_at,
    })
    assert replay.status_code == 409
    receipts = [event for event in engine.events(task["id"])
                if event["kind"] == "operator.approval.consumed"]
    assert len(receipts) == 1
    audit = server._TASK_REMOTE_OPERATOR_BRIDGE.challenge_store.audit_events()
    audit_results = [event["payload"]["result"] for event in audit]
    assert "task_action_binding_mismatch" in audit_results
    assert "challenge_missing_or_consumed" in audit_results


def test_mcp_task_approval_queue_exposes_binding_metadata_not_bearer_ids(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    engine = _engine(tmp_path)
    task = engine.create(
        "proposal waiting for operator step receipt",
        [{
            "capability": "desktop_write_file",
            "workspace_id": "code",
            "arguments": {"path": "D:/NiblitAIOS/tmp/approval-queue-dry-run.txt"},
        }],
    )
    engine.authorize(task["id"])

    def no_approval_dispatch(capability, arguments, context):
        return {"status": "authorization_required", "error": "operator_step_approval_required"}

    waiting = engine.run(task["id"], no_approval_dispatch)
    assert waiting["state"] == "WAITING_FOR_APPROVAL"

    monkeypatch.setattr(agent_task_engine, "get_task_engine", lambda: engine)
    response = TestClient(server.app).get(
        "/control/mcp/task-approvals",
        headers=_headers(token),
    )
    assert response.status_code == 200
    item = next(item for item in response.json()["items"] if item["task_id"] == task["id"])
    assert item["approval_id"] is None
    assert item["approval_binding"] == (
        "core_sha256_principal_task_action_step_capability_tool_workspace_arguments_single_use"
    )
    assert "approval_id" not in repr(item) or item["approval_id"] is None


def test_stale_planned_task_can_be_expired_or_cancelled_without_signed_bridge(tmp_path, monkeypatch):
    token = "test-only-control-token"
    monkeypatch.setenv(TOKEN_ENV, token)
    monkeypatch.delenv(READ_ONLY_ENV, raising=False)
    monkeypatch.setattr(server, "_TASK_REMOTE_OPERATOR_BRIDGE", None)
    monkeypatch.setenv("NIBLIT_CORE_APPROVAL_DB", str(tmp_path / "core-approvals.sqlite3"))
    engine = _engine(tmp_path)
    task = engine.create("stale planned task", [{
        "capability": "desktop_write_file", "workspace_id": "code",
        "arguments": {"path": "D:/NiblitAIOS/tmp/stale.txt", "dry_run": True},
    }])
    with engine.gateway.db() as db:
        db.execute("UPDATE agent_tasks SET created=?, updated=? WHERE id=?",
                   (1796148060.1, 1796148060.3, task["id"]))
    other = engine.create("another planned task", [{
        "capability": "desktop_write_file", "workspace_id": "code",
        "arguments": {"path": "D:/NiblitAIOS/tmp/other.txt", "dry_run": True},
    }])
    monkeypatch.setattr(agent_task_engine, "get_task_engine", lambda: engine)
    client = TestClient(server.app)

    expired = client.post(
        f"/api/tasks/{task['id']}/control", json={"action": "expire"},
        headers=_headers(token),
    )
    assert expired.status_code == 200, expired.text
    assert expired.json()["state"] == "CANCELLED"
    assert "expired" in (expired.json()["error"] or "")
    assert any(event["kind"] == "task.expired" for event in engine.events(task["id"]))

    cancelled = client.post(
        f"/api/tasks/{other['id']}/control", json={"action": "cancel"},
        headers=_headers(token),
    )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["state"] == "CANCELLED"

    missing = client.post(
        f"/api/tasks/task-missing/control", json={"action": "expire"},
        headers=_headers(token),
    )
    assert missing.status_code == 404
