from __future__ import annotations
import base64
import hashlib
import sqlite3
from types import SimpleNamespace
from pathlib import Path
from cryptography.hazmat.primitives import hashes,serialization
from cryptography.hazmat.primitives.asymmetric import ec
from modules.remote_operator_auth import AndroidApprovalChallengeService,VerifiedOperatorIdentity,canonical_challenge_message,resolve_verified_tailscale_identity
from modules.remote_activation_preflight import _entry_hash,_ledger_health,build_remote_activation_preflight

class Request:
 def __init__(self,peer,headers):self.client=SimpleNamespace(host=peer);self.headers=headers


def _signed(private, public_der, challenge, decision, signed_at):
 fingerprint = hashlib.sha256(public_der).hexdigest()
 signature = private.sign(
  canonical_challenge_message(challenge, decision, signed_at=signed_at,
                              signer_public_key_fingerprint=fingerprint),
  ec.ECDSA(hashes.SHA256()),
 )
 return base64.b64encode(signature).decode(), fingerprint

def test_tailscale_identity_requires_infrastructure_assertion_and_allowlist():
 h={"host":"niblit.example.ts.net","origin":"https://niblit.example.ts.net"}
 req=Request("100.100.20.30",h)
 assert resolve_verified_tailscale_identity(req,allowed_logins={"operator@example.com"}) is None
 result=resolve_verified_tailscale_identity(req,localapi_whois=lambda _ip:{"user_login":"operator@example.com","node_id":"node-1","node_name":"pixel"},allowed_logins={"operator@example.com"})
 assert result and result.source=="tailscale_localapi_whois"
 assert resolve_verified_tailscale_identity(req,localapi_whois=lambda _ip:{"user_login":"intruder@example.com","node_id":"node-1","node_name":"pixel"},allowed_logins={"operator@example.com"}) is None

def test_serve_headers_never_prove_android_device_node_or_operator():
 h={"host":"niblit.example.ts.net","origin":"https://niblit.example.ts.net","tailscale-user-login":"operator@example.com","tailscale-user-name":"Operator"}
 assert resolve_verified_tailscale_identity(Request("127.0.0.1",h),serve_proxy_configured=False,allowed_logins={"operator@example.com"}) is None
 assert resolve_verified_tailscale_identity(Request("127.0.0.1",h),serve_proxy_configured=True,allowed_logins={"operator@example.com"}) is None
 h["x-forwarded-for"]="100.100.20.30"
 assert resolve_verified_tailscale_identity(Request("127.0.0.1",h),serve_proxy_configured=True,allowed_logins={"operator@example.com"}) is None

def test_android_approval_ecdsa_single_use_deny_expiry_tamper_identity():
 private=ec.generate_private_key(ec.SECP256R1())
 public=private.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 now=[1000.0];identity=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","tailscale_localapi_whois");delivered=[]
 svc=AndroidApprovalChallengeService(public_key_resolver=lambda *_:public,confirmation_sink=lambda _i,a:delivered.append(dict(a)) or True,clock=lambda:now[0])
 created=svc.create_challenge(identity=identity,action={"command":"restart"},scope="service.restart",workspace_root=r"D:\NiblitAIOS")
 challenge=created["challenge"];sig,fingerprint=_signed(private,public,challenge,"approve",1000)
 response=svc.verify_response(identity=identity,challenge_id=challenge["challenge_id"],decision="approve",signature_der_b64=sig,signed_at=1000,signer_public_key_fingerprint=fingerprint)
 assert response["ok"] and response["operator_confirmed"] and len(delivered)==1
 assert not svc.verify_response(identity=identity,challenge_id=challenge["challenge_id"],decision="approve",signature_der_b64=sig,signed_at=1000,signer_public_key_fingerprint=fingerprint)["ok"]
 created=svc.create_challenge(identity=identity,action={"command":"status"},scope="operator.command.execute",workspace_root=r"D:\NiblitAIOS")
 ch=created["challenge"]
 bad=svc.verify_response(identity=identity,challenge_id=ch["challenge_id"],decision="approve",signature_der_b64=base64.b64encode(b"tampered").decode(),signed_at=1000,signer_public_key_fingerprint=fingerprint)
 assert bad["reason"]=="authenticator_signature_invalid"
 now[0]=2000
 expired=svc.verify_response(identity=identity,challenge_id=ch["challenge_id"],decision="approve",signature_der_b64=base64.b64encode(b"unused").decode(),signed_at=1000,signer_public_key_fingerprint=fingerprint)
 assert expired["reason"]=="challenge_expired"
 created=svc.create_challenge(identity=identity,action={"command":"status"},scope="operator.command.execute",workspace_root=r"D:\NiblitAIOS")
 ch=created["challenge"];sig,fingerprint=_signed(private,public,ch,"reject",2000)
 denied=svc.verify_response(identity=identity,challenge_id=ch["challenge_id"],decision="reject",signature_der_b64=sig,signed_at=2000,signer_public_key_fingerprint=fingerprint)
 assert denied["ok"] and denied["decision"]=="reject" and not denied["operator_confirmed"] and len(delivered)==1

def test_android_approval_blocks_protected_position_and_niblit_approve():
 pub=ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","localapi")
 svc=AndroidApprovalChallengeService(public_key_resolver=lambda *_:pub,confirmation_sink=lambda *_:True,clock=lambda:100)
 assert svc.create_challenge(identity=ident,action={"position_id":"622748453"},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")["reason"]=="protected_position_excluded"
 assert svc.create_challenge(identity=ident,action={"tool":"approve"},scope="niblit.approve",workspace_root="D:/NiblitAIOS")["reason"]=="scope_not_eligible_for_remote_operator_approval"

def test_ledger_read_only_integrity_and_hash_chain(tmp_path):
 path=tmp_path/"ledger.sqlite3";db=sqlite3.connect(path);db.executescript("CREATE TABLE approvals(approval_id TEXT); CREATE TABLE audit(seq INTEGER,payload TEXT,prev_hash TEXT,entry_hash TEXT);");db.execute("PRAGMA journal_mode=WAL")
 payload={"actor":"test","result":"ok"};raw=__import__("json").dumps(payload,sort_keys=True,separators=(",",":"),ensure_ascii=False)
 prev="0"*64;digest=_entry_hash(prev,payload);db.execute("INSERT INTO audit VALUES(1,?,?,?)",(raw,prev,digest));db.commit();db.close()
 result=_ledger_health(Path(path));assert result["ok"] and result["journal_mode"]=="wal" and result["hash_chain_valid"]

def test_preflight_defaults_are_non_mutating_and_paper(monkeypatch):
 monkeypatch.setattr("modules.remote_activation_preflight._listener_snapshot",lambda:{"ok":True,"port_8799_unused":True})
 monkeypatch.setattr("modules.remote_activation_preflight._ledger_health",lambda:{"ok":True})
 monkeypatch.delenv("NIBLIT_EXTERNAL_TOKEN",raising=False)
 report=build_remote_activation_preflight()
 assert report["execution_authorized"] is False and report["restart_allowed"] is False
 assert report["backend_default"]=="paper" and report["dispatched"] is False and report["dispatch_authorized"] is False
 assert report["excluded_position_id"]=="622748453" and report["external_token_present"] is False

def test_nested_protected_position_and_self_approval_are_rejected():
 pub=ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)
 ident=VerifiedOperatorIdentity("operator@example.com","node-1","pixel","localapi")
 svc=AndroidApprovalChallengeService(public_key_resolver=lambda *_:pub,confirmation_sink=lambda *_:True,clock=lambda:100)
 protected=svc.create_challenge(identity=ident,action={"order":{"position_id":"622748453"}},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")
 assert protected["reason"]=="protected_position_excluded"
 self_approval=svc.create_challenge(identity=ident,action={"nested":{"tool":"niblit.approve"}},scope="operator.command.execute",workspace_root="D:/NiblitAIOS")
 assert self_approval["reason"]=="scope_not_eligible_for_remote_operator_approval"




def test_tailscale_origin_requires_exact_effective_port_and_origin_shape():
    identity = {"user_login": "operator@example.com", "node_id": "node-1", "node_name": "pixel"}
    base = {
        "peer_ip": "100.100.20.30",
        "scope": "operator.command.execute",
        "allowed_logins": {"operator@example.com"},
        "whois_fetcher": lambda _: identity,
    }
    assert resolve_verified_tailscale_identity(
        Request("100.100.20.30", {"origin": "https://niblit.example.ts.net", "host": "niblit.example.ts.net:444"}),
        localapi_whois=lambda _: identity, allowed_logins={"operator@example.com"},
    ) is None
    assert resolve_verified_tailscale_identity(
        Request("100.100.20.30", {"origin": "https://niblit.example.ts.net:443", "host": "niblit.example.ts.net"}),
        localapi_whois=lambda _: identity, allowed_logins={"operator@example.com"},
    ) is not None
    assert resolve_verified_tailscale_identity(
        Request("100.100.20.30", {"origin": "https://niblit.example.ts.net/path", "host": "niblit.example.ts.net"}),
        localapi_whois=lambda _: identity, allowed_logins={"operator@example.com"},
    ) is None
