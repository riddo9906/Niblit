from __future__ import annotations
import base64
import hashlib
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import pytest
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec
from modules.remote_operator_auth import VerifiedOperatorIdentity,canonical_challenge_message
from modules.remote_operator_bridge import (
    DurableApprovalChallengeStore, EnrolledAndroidKeyRegistry, EnrollmentError,
    RemoteOperatorApprovalBridge,
)
from modules.remote_activation_workflow import build_endpoint_update_action

class Request:
 def __init__(self,peer,headers):self.client=SimpleNamespace(host=peer);self.headers=headers


def _signed(private, der, challenge, decision, signed_at):
 fingerprint=hashlib.sha256(der).hexdigest()
 signature=private.sign(canonical_challenge_message(challenge,decision,signed_at=signed_at,
  signer_public_key_fingerprint=fingerprint),ec.ECDSA(hashes.SHA256()))
 return base64.b64encode(signature).decode(),fingerprint

def test_registry_requires_explicit_enrollment_and_p256_key(tmp_path):
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","tailscale_localapi_whois")
 private=ec.generate_private_key(ec.SECP256R1())
 der=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 registry=EnrolledAndroidKeyRegistry(tmp_path/"keys.sqlite3")
 with pytest.raises(EnrollmentError,match="explicit_operator_enrollment_required"):
  registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["operator.command.execute"])
 with pytest.raises(EnrollmentError,match="android_key_must_be_ecdsa_p256"):
  registry.enroll(identity=ident,public_key_der=ec.generate_private_key(ec.SECP384R1()).public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo),allowed_scopes=["operator.command.execute"],operator_enrollment_confirmed=True)
 enrolled=registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["operator.command.execute"],operator_enrollment_confirmed=True)
 assert registry.get_record(ident.login,ident.node_id)["key_id"]==enrolled["key_id"]
 with pytest.raises(EnrollmentError,match="android_key_already_enrolled"):
  registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["operator.command.execute"],operator_enrollment_confirmed=True)

def test_registry_accepts_public_p256_jwk_and_rejects_private_material(tmp_path):
 import base64
 ident = VerifiedOperatorIdentity("operator@example.com", "node-jwk", "pixel", "tailscale_localapi_whois")
 private = ec.generate_private_key(ec.SECP256R1())
 numbers = private.public_key().public_numbers()
 def enc(value):
  return base64.urlsafe_b64encode(value.to_bytes(32, "big")).decode().rstrip("=")
 jwk = {"kty": "EC", "crv": "P-256", "x": enc(numbers.x), "y": enc(numbers.y)}
 registry = EnrolledAndroidKeyRegistry(tmp_path / "jwk-keys.sqlite3")
 enrolled = registry.enroll_jwk(identity=ident, jwk=jwk,
  allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)
 assert enrolled["ok"] and registry.get_record(ident.login, ident.node_id)
 with pytest.raises(EnrollmentError, match="private_jwk_material_forbidden"):
  registry.enroll_jwk(identity=ident, jwk={**jwk, "d": "private"},
   allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)


def test_bridge_is_opt_in_scope_limited_and_delivers_no_self_approval(tmp_path,monkeypatch):
 monkeypatch.delenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED",raising=False)
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","tailscale_localapi_whois")
 private=ec.generate_private_key(ec.SECP256R1())
 der=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 registry=EnrolledAndroidKeyRegistry(tmp_path/"keys.sqlite3")
 registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["operator.command.execute"],operator_enrollment_confirmed=True)
 delivered=[];confirmed=[]
 bridge=RemoteOperatorApprovalBridge(registry=registry,core_operator_ui_confirmation=lambda i,a:confirmed.append(dict(a)) or True,
  deliver_challenge=lambda i,c:delivered.append(dict(c)) or True,allowed_logins={"operator@example.com"},
  localapi_whois=lambda _ip:{"user_login":"operator@example.com","node_id":"node-1","node_name":"pixel"})
 request=Request("100.100.20.30",{"host":"niblit.ts.net","origin":"https://niblit.ts.net"})
 assert bridge.create_challenge(request=request,action={"cmd":"read"},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")["reason"]=="remote_operator_auth_disabled"
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED","1")
 bridge=RemoteOperatorApprovalBridge(registry=registry,core_operator_ui_confirmation=lambda i,a:confirmed.append(dict(a)) or True,
  deliver_challenge=lambda i,c:delivered.append(dict(c)) or True,allowed_logins={"operator@example.com"},
  localapi_whois=lambda _ip:{"user_login":"operator@example.com","node_id":"node-1","node_name":"pixel"})
 blocked=bridge.create_challenge(request=request,action={"cmd":"read"},scope="service.restart",workspace_root="D:/NiblitAIOS")
 assert blocked["reason"]=="scope_not_enrolled_for_android_authenticator"
 blocked=bridge.create_challenge(request=request,action={"tool":"niblit.approve"},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")
 assert blocked["reason"]=="scope_not_eligible_for_remote_operator_approval"
 created=bridge.create_challenge(request=request,action={"cmd":"read"},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")
 assert created["ok"] and len(delivered)==1
 challenge=delivered[0]
 signature,fingerprint=_signed(private,der,challenge,"approve",int(challenge["issued_at"]))
 result=bridge.submit_response(request=request,challenge_id=created["challenge_id"],decision="approve",signature_der_b64=signature,signed_at=int(challenge["issued_at"]),signer_public_key_fingerprint=fingerprint)
 assert result["ok"] and result["operator_confirmed"] and len(confirmed)==1
 assert confirmed[0]["issuer_channel"]=="core_operator_ui"
 assert confirmed[0]["operator_identity"]=="operator@example.com"
 assert confirmed[0]["signer_public_key_fingerprint"]==fingerprint
 assert confirmed[0]["dispatched"] is False and confirmed[0]["backend_default"]=="paper"
 replay=bridge.submit_response(request=request,challenge_id=created["challenge_id"],decision="approve",signature_der_b64=signature,signed_at=int(challenge["issued_at"]),signer_public_key_fingerprint=fingerprint)
 assert not replay["ok"] and replay["reason"]=="challenge_missing_or_consumed"
 assert len(confirmed)==1

def test_expired_challenge_is_rejected_and_audited(tmp_path, monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
 now = [1000.0]
 identity = VerifiedOperatorIdentity("operator@example.com", "node-exp", "pixel", "tailscale_localapi_whois")
 private = ec.generate_private_key(ec.SECP256R1())
 der = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
 registry = EnrolledAndroidKeyRegistry(tmp_path / "expired-keys.sqlite3")
 registry.enroll(identity=identity, public_key_der=der,
  allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)
 store = DurableApprovalChallengeStore(tmp_path / "expired-audit.sqlite3")
 delivered = []
 bridge = RemoteOperatorApprovalBridge(registry=registry,
  core_operator_ui_confirmation=lambda *_: True,
  deliver_challenge=lambda _identity, packet: delivered.append(dict(packet)) or True,
  allowed_logins={"operator@example.com"},
  localapi_whois=lambda _ip: {"user_login": identity.login, "node_id": identity.node_id, "node_name": identity.node_name},
  challenge_store=store, clock=lambda: now[0])
 request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
 created = bridge.create_challenge(request=request, action={"tool": "status"},
  scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
 now[0] = float(created["expires_at"] + 1)
 rejected = bridge.submit_response(request=request, challenge_id=created["challenge_id"],
  decision="approve", signature_der_b64="not-a-signature")
 assert not rejected["ok"] and rejected["reason"] == "challenge_expired"
 assert store.audit_events()[-1]["payload"]["result"] == "challenge_expired"


def test_wrong_tailscale_node_id_is_rejected_and_audited(tmp_path, monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
 identity = VerifiedOperatorIdentity("operator@example.com", "node-1", "pixel", "tailscale_localapi_whois")
 private = ec.generate_private_key(ec.SECP256R1())
 der = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
 registry = EnrolledAndroidKeyRegistry(tmp_path / "node-bound-keys.sqlite3")
 registry.enroll(identity=identity, public_key_der=der,
  allowed_scopes=["operator.command.execute"], operator_enrollment_confirmed=True)
 store = DurableApprovalChallengeStore(tmp_path / "node-bound-audit.sqlite3")
 delivered = []
 def whois(ip):
  node = "node-1" if ip == "100.100.20.30" else "node-2"
  return {"user_login": "operator@example.com", "node_id": node, "node_name": "pixel"}
 bridge = RemoteOperatorApprovalBridge(registry=registry,
  core_operator_ui_confirmation=lambda *_: True,
  deliver_challenge=lambda _identity, packet: delivered.append(dict(packet)) or True,
  allowed_logins={"operator@example.com"}, localapi_whois=whois, challenge_store=store)
 request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
 created = bridge.create_challenge(request=request, action={"tool": "status"},
  scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
 challenge = delivered[-1]
 signature, fingerprint = _signed(private, der, challenge, "approve", int(challenge["issued_at"]))
 wrong_node = Request("100.100.20.31", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
 rejected = bridge.submit_response(request=wrong_node, challenge_id=created["challenge_id"],
  decision="approve", signature_der_b64=signature, signed_at=int(challenge["issued_at"]),
  signer_public_key_fingerprint=fingerprint)
 assert not rejected["ok"] and rejected["reason"] == "tailscale_identity_mismatch"
 assert store.audit_events()[-1]["payload"]["result"] == "tailscale_identity_mismatch"


def test_localapi_unreachable_returns_unavailable_and_is_audited(tmp_path, monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
 store = DurableApprovalChallengeStore(tmp_path / "localapi-failure.sqlite3")
 bridge = RemoteOperatorApprovalBridge(
  registry=EnrolledAndroidKeyRegistry(tmp_path / "keys.sqlite3"),
  core_operator_ui_confirmation=lambda *_: True, deliver_challenge=lambda *_: True,
  allowed_logins={"operator@example.com"}, localapi_whois=lambda _ip: (_ for _ in ()).throw(TimeoutError()),
  challenge_store=store)
 request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
 result = bridge.create_challenge(request=request, action={"tool": "status"},
  scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
 assert not result["ok"] and result["reason"] == "tailscale_localapi_whois_unavailable"
 assert store.audit_events()[-1]["payload"]["result"] == "tailscale_localapi_whois_unavailable"


def test_missing_android_enrollment_is_audited_and_fails_closed(tmp_path, monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED", "1")
 store = DurableApprovalChallengeStore(tmp_path / "missing-enrollment.sqlite3")
 bridge = RemoteOperatorApprovalBridge(
  registry=EnrolledAndroidKeyRegistry(tmp_path / "empty-registry.sqlite3"),
  core_operator_ui_confirmation=lambda *_: True, deliver_challenge=lambda *_: True,
  allowed_logins={"operator@example.com"},
  localapi_whois=lambda _ip: {"user_login": "operator@example.com", "node_id": "node-1", "node_name": "pixel"},
  challenge_store=store)
 request = Request("100.100.20.30", {"host": "niblit.ts.net", "origin": "https://niblit.ts.net"})
 result = bridge.create_challenge(request=request, action={"tool": "status"},
  scope="operator.command.execute", workspace_root="D:/NiblitAIOS")
 assert not result["ok"] and result["reason"] == "android_authenticator_not_enrolled"
 assert store.audit_events()[-1]["payload"]["result"] == "android_authenticator_not_enrolled"


def test_bridge_rejects_untrusted_peer_and_failed_delivery(tmp_path,monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED","1")
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","tailscale_localapi_whois")
 private=ec.generate_private_key(ec.SECP256R1())
 der=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 registry=EnrolledAndroidKeyRegistry(tmp_path/"keys.sqlite3")
 registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["operator.command.execute"],operator_enrollment_confirmed=True)
 bridge=RemoteOperatorApprovalBridge(registry=registry,core_operator_ui_confirmation=lambda *_:True,
  deliver_challenge=lambda *_:False,allowed_logins={"operator@example.com"},
  localapi_whois=lambda _ip:{"user_login":"operator@example.com","node_id":"node-1","node_name":"pixel"})
 request=Request("192.0.2.4",{"host":"niblit.ts.net","origin":"https://niblit.ts.net"})
 result=bridge.create_challenge(request=request,action={"cmd":"read"},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")
 assert result["reason"]=="tailscale_operator_identity_unverified"
 request=Request("100.100.20.30",{"host":"niblit.ts.net","origin":"https://niblit.ts.net"})
 result=bridge.create_challenge(request=request,action={"cmd":"read"},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")

 assert result["reason"]=="android_challenge_delivery_failed"


def test_endpoint_challenge_binds_public_url_and_loopback_target_with_durable_single_use(tmp_path,monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED","1")
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","tailscale_localapi_whois")
 private=ec.generate_private_key(ec.SECP256R1())
 der=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 registry=EnrolledAndroidKeyRegistry(tmp_path/"keys.sqlite3")
 registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["mcp.endpoint.update"],operator_enrollment_confirmed=True)
 store=DurableApprovalChallengeStore(tmp_path/"approval-challenges.sqlite3")
 delivered=[];confirmed=[]
 whois=lambda _ip:{"user_login":"operator@example.com","node_id":"node-1","node_name":"pixel"}
 bridge=RemoteOperatorApprovalBridge(
  registry=registry,core_operator_ui_confirmation=lambda i,a:confirmed.append(dict(a)) or True,
  deliver_challenge=lambda i,c:delivered.append(dict(c)) or True,
  allowed_logins={"operator@example.com"},localapi_whois=whois,challenge_store=store)
 request=Request("100.100.20.30",{"host":"niblit.ts.net","origin":"https://niblit.ts.net"})
 action=build_endpoint_update_action("https://approved.trycloudflare.com")
 created=bridge.create_challenge(
  request=request,action=action,scope="mcp.endpoint.update",workspace_root=r"D:\NiblitAIOS",
  endpoint_url=action["endpoint_url"],tunnel_target=action["tunnel_target"],target_digest=action["target_digest"])
 assert created["ok"] and len(delivered)==1
 challenge=delivered[0]
 assert challenge["endpoint_url"]==action["endpoint_url"]
 assert challenge["tunnel_target"]=="http://127.0.0.1:8795"
 assert challenge["target_digest"]==action["target_digest"]
 assert challenge["operator_id"]==ident.login and challenge["device_id"]==ident.node_id
 signature,fingerprint=_signed(private,der,challenge,"approve",int(challenge["issued_at"]))

 mutated=dict(challenge);mutated["endpoint_url"]="https://attacker.trycloudflare.com"
 bad_signature=private.sign(canonical_challenge_message(
  mutated,"approve",signed_at=int(challenge["issued_at"]),
  signer_public_key_fingerprint=fingerprint),ec.ECDSA(hashes.SHA256()))
 bad=bridge.submit_response(request=request,challenge_id=created["challenge_id"],decision="approve",
  signature_der_b64=base64.b64encode(bad_signature).decode(),signed_at=int(challenge["issued_at"]),
  signer_public_key_fingerprint=fingerprint)
 assert not bad["ok"] and bad["reason"]=="authenticator_signature_invalid"

 bridge_after_restart=RemoteOperatorApprovalBridge(
  registry=registry,core_operator_ui_confirmation=lambda i,a:confirmed.append(dict(a)) or True,
  deliver_challenge=lambda *_:True,allowed_logins={"operator@example.com"},
  localapi_whois=whois,challenge_store=store)
 accepted=bridge_after_restart.submit_response(
  request=request,challenge_id=created["challenge_id"],decision="approve",
  signature_der_b64=signature,signed_at=int(challenge["issued_at"]),
  signer_public_key_fingerprint=fingerprint)
 assert accepted["ok"] and accepted["approved"]
 assert accepted["endpoint_url"]==action["endpoint_url"]
 assert accepted["target_digest"]==action["target_digest"]
 assert bridge_after_restart.consume_verified_assertion(accepted) is True
 assert bridge_after_restart.consume_verified_assertion(accepted) is False
 replay=bridge_after_restart.submit_response(
  request=request,challenge_id=created["challenge_id"],decision="approve",
  signature_der_b64=signature,signed_at=int(challenge["issued_at"]),
  signer_public_key_fingerprint=fingerprint)
 assert not replay["ok"] and replay["reason"]=="challenge_missing_or_consumed"


def test_durable_challenge_audit_is_hash_chained_and_immutable(tmp_path):
 store = DurableApprovalChallengeStore(tmp_path / "audit.sqlite3")
 store.record_audit("challenge-1", "response_rejected", "node_id_mismatch", 100)
 store.record_audit("challenge-1", "response_rejected", "replay", 101)
 events = store.audit_events()
 assert len(events) == 2
 assert events[0]["previous_hash"] == "0" * 64
 assert events[1]["previous_hash"] == events[0]["entry_hash"]
 import sqlite3
 with sqlite3.connect(store.path) as db:
  with pytest.raises(sqlite3.IntegrityError, match="immutable_approval_audit"):
   db.execute("UPDATE approval_challenge_audit SET result='tampered' WHERE audit_id=1")
  with pytest.raises(sqlite3.IntegrityError, match="immutable_approval_audit"):
   db.execute("DELETE FROM approval_challenge_audit WHERE audit_id=1")


def test_durable_challenge_nonce_consumption_is_atomic_under_race(tmp_path,monkeypatch):
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED","1")
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","tailscale_localapi_whois")
 private=ec.generate_private_key(ec.SECP256R1())
 der=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 registry=EnrolledAndroidKeyRegistry(tmp_path/"keys.sqlite3")
 registry.enroll(identity=ident,public_key_der=der,allowed_scopes=["operator.command.execute"],operator_enrollment_confirmed=True)
 store=DurableApprovalChallengeStore(tmp_path/"approval-challenges.sqlite3")
 delivered=[]
 whois=lambda _ip:{"user_login":"operator@example.com","node_id":"node-1","node_name":"pixel"}
 def make_bridge():
  return RemoteOperatorApprovalBridge(
   registry=registry,core_operator_ui_confirmation=lambda *_:True,
   deliver_challenge=lambda i,c:delivered.append(dict(c)) or True,
   allowed_logins={"operator@example.com"},localapi_whois=whois,challenge_store=store)
 bridge_a=make_bridge();bridge_b=make_bridge()
 request=Request("100.100.20.30",{"host":"niblit.ts.net","origin":"https://niblit.ts.net"})
 created=bridge_a.create_challenge(request=request,action={"tool":"status"},
  scope="operator.command.execute",workspace_root=r"D:\NiblitAIOS")
 challenge=delivered[0]
 signature,fingerprint=_signed(private,der,challenge,"approve",int(challenge["issued_at"]))
 args=dict(request=request,challenge_id=created["challenge_id"],decision="approve",
  signature_der_b64=signature,signed_at=int(challenge["issued_at"]),
  signer_public_key_fingerprint=fingerprint)
 with ThreadPoolExecutor(max_workers=2) as pool:
  results=list(pool.map(lambda b:b.submit_response(**args),(bridge_a,bridge_b)))
 assert sum(bool(result.get("ok") and result.get("approved")) for result in results)==1
 assert sum(result.get("reason")=="challenge_missing_or_consumed" for result in results)==1
