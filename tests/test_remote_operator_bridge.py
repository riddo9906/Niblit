from __future__ import annotations
import base64
from types import SimpleNamespace
import pytest
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec
from modules.remote_operator_auth import VerifiedOperatorIdentity,canonical_challenge_message
from modules.remote_operator_bridge import EnrolledAndroidKeyRegistry,EnrollmentError,RemoteOperatorApprovalBridge

class Request:
 def __init__(self,peer,headers):self.client=SimpleNamespace(host=peer);self.headers=headers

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
 signature=private.sign(canonical_challenge_message(challenge,"approve_once"),ec.ECDSA(hashes.SHA256()))
 result=bridge.submit_response(request=request,challenge_id=created["challenge_id"],decision="approve_once",signature_der_b64=base64.b64encode(signature).decode())
 assert result["ok"] and result["operator_confirmed"] and len(confirmed)==1
 assert confirmed[0]["issuer_channel"]=="core_operator_ui"
 assert confirmed[0]["operator_identity"]=="operator@example.com"
 replay=bridge.submit_response(request=request,challenge_id=created["challenge_id"],decision="approve_once",signature_der_b64=base64.b64encode(signature).decode())
 assert not replay["ok"] and replay["reason"]=="challenge_missing_or_consumed"
 assert len(confirmed)==1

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
