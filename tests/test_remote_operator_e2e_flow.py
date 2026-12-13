"""End-to-end bridge test. Run via a fresh child pytest process, never the live Core."""
import base64

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from modules.core_pending_command_binding import CorePendingCommandRegistry
from modules.remote_operator_auth import canonical_challenge_message
from modules.remote_operator_bridge import EnrolledAndroidKeyRegistry, RemoteOperatorApprovalBridge
from modules.tailscale_whois_transport import TailscalePrivateChallengeTransport, RemoteOperatorApprovalTransport


class Request:
    def __init__(self, peer, headers):
        from types import SimpleNamespace
        self.client = SimpleNamespace(host=peer)
        self.headers = headers


def test_signed_android_approval_binds_to_core_pending_command(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
    monkeypatch.setenv("NIBLIT_DURABLE_GOVERNANCE_ENABLED", "1")
    identity = {"user_login": "operator@example.com", "node_id": "node-1", "node_name": "Pixel"}
    request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    registry = EnrolledAndroidKeyRegistry(tmp_path / "android-keys.sqlite3")
    from modules.remote_operator_auth import VerifiedOperatorIdentity
    verified = VerifiedOperatorIdentity("operator@example.com", "node-1", "Pixel", "tailscale_localapi_whois")
    registry.enroll(identity=verified, public_key_der=public_der,
                    allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)

    core = CorePendingCommandRegistry()
    created = core.register_pending_command(
        command="workspace create", invocation="workspace create alpha",
        action_payload={"operation": "workspace.create", "name": "alpha"},
        scope="operator.command.execute", workspace_root="D:/NiblitAIOS",
        operator_identity="operator@example.com", operator_node_id="node-1")
    assert created["ok"]
    stored = core.get_pending(created["pending_id"])
    executed, durable, delivered = [], [], []
    private_transport = TailscalePrivateChallengeTransport(
        allowed_logins={"operator@example.com"},
        whois_fetcher=lambda _ip: identity,
        deliver_private=lambda _identity, packet: delivered.append(dict(packet)) or True,
    )
    transport_bridge = RemoteOperatorApprovalTransport(transport=private_transport, bridge=None)

    def core_confirmation(_identity, assertion):
        return core.bind_and_consume_verified_assertion(
            pending_id=created["pending_id"], assertion=assertion,
            durable_consumer=lambda row: durable.append(row) or {"ok": True},
            executor=lambda row: executed.append(row) or {"ok": True},
        )["ok"]

    bridge = RemoteOperatorApprovalBridge(
        registry=registry, core_operator_ui_confirmation=core_confirmation,
        deliver_challenge=transport_bridge.send_to_verified_identity,
        allowed_logins={"operator@example.com"},
        localapi_whois=lambda _ip: identity, enabled=True)
    transport_bridge.bridge = bridge
    issued = bridge.create_challenge(
        request=request, action=stored["action_binding"],
        scope=stored["scope"], workspace_root=stored["workspace_root"],
        challenge_registered=lambda challenge: core.bind_challenge(
            pending_id=created["pending_id"], challenge_id=challenge["challenge_id"])["ok"])
    assert issued["ok"] and len(delivered) == 1
    import hashlib
    challenge = delivered[0]["challenge"]
    fingerprint = hashlib.sha256(bytes(public_der)).hexdigest()
    signed_at = int(challenge["issued_at"])
    signature = private_key.sign(
        canonical_challenge_message(challenge, "approve_once", signed_at=signed_at, signer_public_key_fingerprint=fingerprint),
        ec.ECDSA(hashes.SHA256()))
    response = transport_bridge.receive_signed_response(
        request=request, challenge_id=issued["challenge_id"], decision="approve_once",
        signature_der_b64=base64.b64encode(signature).decode("ascii"),
        signed_at=signed_at, signer_public_key_fingerprint=fingerprint)
    assert response["ok"] and response["approved"]
    assert len(durable) == len(executed) == 1
    assert executed[0]["action_payload"] == stored["action_payload"]
    assert executed[0]["command"] == stored["command"]
    assert executed[0]["dispatched"] is False
    assert core.get_pending(created["pending_id"])["status"] == "consumed"
    replay = transport_bridge.receive_signed_response(
        request=request, challenge_id=issued["challenge_id"], decision="approve_once",
        signature_der_b64=base64.b64encode(signature).decode("ascii"),
        signed_at=signed_at, signer_public_key_fingerprint=fingerprint)
    assert not replay["ok"] and len(executed) == 1


def test_deny_tamper_and_expiry_are_fail_closed(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
    now = [1000.0]
    identity_data = {"user_login": "operator@example.com", "node_id": "node-1", "node_name": "Pixel"}
    request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    registry = EnrolledAndroidKeyRegistry(tmp_path / "android-keys.sqlite3", clock=lambda: now[0])
    from modules.remote_operator_auth import VerifiedOperatorIdentity
    verified = VerifiedOperatorIdentity("operator@example.com", "node-1", "Pixel", "tailscale_localapi_whois")
    registry.enroll(identity=verified, public_key_der=public_der,
                    allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)
    delivered = []
    bridge = RemoteOperatorApprovalBridge(
        registry=registry, core_operator_ui_confirmation=lambda *_: True,
        deliver_challenge=lambda _identity, challenge: delivered.append(dict(challenge)) or True,
        allowed_logins={"operator@example.com"}, localapi_whois=lambda _: identity_data,
        enabled=True, clock=lambda: now[0])

    import hashlib
    fingerprint = hashlib.sha256(bytes(public_der)).hexdigest()
    issued = bridge.create_challenge(request=request, action={"operation": "read"},
                                     scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
    challenge = delivered[-1]
    tampered = dict(challenge)
    tampered["action_digest"] = "f" * 64
    signed_at = int(challenge["issued_at"])
    bad_signature = private_key.sign(
        canonical_challenge_message(tampered, "approve_once", signed_at=signed_at, signer_public_key_fingerprint=fingerprint),
        ec.ECDSA(hashes.SHA256()))
    rejected = bridge.submit_response(
        request=request, challenge_id=issued["challenge_id"], decision="approve_once",
        signature_der_b64=base64.b64encode(bad_signature).decode("ascii"),
        signed_at=signed_at, signer_public_key_fingerprint=fingerprint)
    assert rejected["reason"] == "authenticator_signature_invalid"

    denied_issue = bridge.create_challenge(request=request, action={"operation": "read"},
                                            scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
    denied_challenge = delivered[-1]
    deny_signed_at = int(denied_challenge["issued_at"])
    deny_signature = private_key.sign(
        canonical_challenge_message(denied_challenge, "deny", signed_at=deny_signed_at, signer_public_key_fingerprint=fingerprint),
        ec.ECDSA(hashes.SHA256()))
    denied = bridge.submit_response(
        request=request, challenge_id=denied_issue["challenge_id"], decision="deny",
        signature_der_b64=base64.b64encode(deny_signature).decode("ascii"),
        signed_at=deny_signed_at, signer_public_key_fingerprint=fingerprint)
    assert denied["ok"] and denied["decision"] == "deny" and not denied["operator_confirmed"]

    expired_issue = bridge.create_challenge(request=request, action={"operation": "read"},
                                             scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
    expired_challenge = delivered[-1]
    exp_signed_at = int(expired_challenge["issued_at"])
    expired_signature = private_key.sign(
        canonical_challenge_message(expired_challenge, "approve_once", signed_at=exp_signed_at, signer_public_key_fingerprint=fingerprint),
        ec.ECDSA(hashes.SHA256()))
    now[0] = float(expired_challenge["expires_at"] + 1)
    expired = bridge.submit_response(
        request=request, challenge_id=expired_issue["challenge_id"], decision="approve_once",
        signature_der_b64=base64.b64encode(expired_signature).decode("ascii"),
        signed_at=exp_signed_at, signer_public_key_fingerprint=fingerprint)
    assert expired["reason"] == "challenge_expired"


def test_remote_android_flow_uses_real_core_and_durable_approval_authorities(tmp_path, monkeypatch):
    import sqlite3
    from types import SimpleNamespace
    from modules import approval_authority, core_tool_runtime
    from modules.command_registry import CanonicalRuntimeCapabilityRegistry
    from modules.governance_core_integration import authorize_operator_command
    from modules.governance_durable_adapter import CoreDurableGovernanceAdapter
    from modules.operator_commands import execute_operator_command
    from modules.permission_manager import PermissionManager

    monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
    monkeypatch.setenv("NIBLIT_DURABLE_GOVERNANCE_ENABLED", "1")
    core_db = tmp_path / "core-approvals.sqlite3"
    monkeypatch.setattr(approval_authority, "_database_path", lambda: core_db)
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(PermissionManager, "check", lambda self, action: True)
    monkeypatch.setattr(core_tool_runtime, "_emit_command_event", lambda *args: None)
    adapter = CoreDurableGovernanceAdapter(
        enabled=True, ledger_path=tmp_path / "durable" / "ledger.sqlite3",
        core_approval_authority=approval_authority)
    import modules.governance_core_integration as integration
    monkeypatch.setattr(integration, "get_configured_adapter", lambda: adapter)

    calls = []
    command_registry = CanonicalRuntimeCapabilityRegistry()
    command_registry.register("example", lambda text: calls.append(text) or "mutated")
    core = SimpleNamespace(command_registry=command_registry, calls=calls)

    identity_data = {"user_login": "operator@example.com", "node_id": "node-1", "node_name": "Pixel"}
    request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_der = private_key.public_key().public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    enrolled = EnrolledAndroidKeyRegistry(tmp_path / "android-keys.sqlite3")
    from modules.remote_operator_auth import VerifiedOperatorIdentity
    verified = VerifiedOperatorIdentity("operator@example.com", "node-1", "Pixel", "tailscale_localapi_whois")
    enrolled.enroll(identity=verified, public_key_der=public_der,
                    allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)


    pending_registry = CorePendingCommandRegistry()
    pending = pending_registry.register_pending_command(
        command="example", invocation="example alpha",
        action_payload={"text": "alpha"}, scope="operator.command.execute",
        workspace_root=str(tmp_path), operator_identity="operator@example.com",
        operator_node_id="node-1")
    stored = pending_registry.get_pending(pending["pending_id"])
    delivered = []
    private_transport = TailscalePrivateChallengeTransport(
        allowed_logins={"operator@example.com"},
        whois_fetcher=lambda _ip: identity_data,
        deliver_private=lambda _identity, packet: delivered.append(dict(packet)) or True,
    )
    transport_bridge = RemoteOperatorApprovalTransport(transport=private_transport, bridge=None)

    def durable_consumer(row):
        result = authorize_operator_command(
            adapter, command=row["command"], invocation=row["invocation"],
            workspace_root=row["workspace_root"], operator_confirmed=True,
            risk_class="INTERNAL", approved_by="operator@example.com",
            channel="signed_operator")
        return {"ok": result.get("ok") is True}

    def executor(row):
        outcome = execute_operator_command(
            core, row["command"], {"text": "alpha"}, confirmed=True, root=tmp_path)
        return {"ok": outcome["status"] == "success", "status": outcome["status"]}

    def core_confirmation(_identity, assertion):
        return pending_registry.bind_and_consume_verified_assertion(
            pending_id=pending["pending_id"], assertion=assertion,
            durable_consumer=durable_consumer, executor=executor)["ok"]

    bridge = RemoteOperatorApprovalBridge(
        registry=enrolled, core_operator_ui_confirmation=core_confirmation,
        deliver_challenge=transport_bridge.send_to_verified_identity,
        allowed_logins={"operator@example.com"},
        localapi_whois=lambda _: identity_data, enabled=True)
    transport_bridge.bridge = bridge
    issued = bridge.create_challenge(
        request=request, action=stored["action_binding"], scope=stored["scope"],
        workspace_root=stored["workspace_root"],
        challenge_registered=lambda challenge: pending_registry.bind_challenge(
            pending_id=pending["pending_id"], challenge_id=challenge["challenge_id"])["ok"])
    import hashlib
    challenge = delivered[-1]["challenge"]
    fingerprint = hashlib.sha256(bytes(public_der)).hexdigest()
    signed_at = int(challenge["issued_at"])
    signature = private_key.sign(
        canonical_challenge_message(challenge, "approve_once", signed_at=signed_at, signer_public_key_fingerprint=fingerprint),
        ec.ECDSA(hashes.SHA256()))
    response = transport_bridge.receive_signed_response(
        request=request, challenge_id=issued["challenge_id"], decision="approve_once",
        signature_der_b64=base64.b64encode(signature).decode("ascii"),
        signed_at=signed_at, signer_public_key_fingerprint=fingerprint)
    assert response["ok"] and calls == ["alpha"]
    assert pending_registry.get_pending(pending["pending_id"])["status"] == "consumed"
    assert adapter.verify_audit_chain()["valid"] is True
    with sqlite3.connect(core_db) as db:
        assert db.execute("SELECT COUNT(*) FROM operator_approvals WHERE status='consumed'").fetchone()[0] == 2
    adapter.close()
