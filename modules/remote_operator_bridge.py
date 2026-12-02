"""Opt-in Tailscale/Android bridge with D:-resident public-key enrollment.

This module deliberately provides no HTTP route, push credential, or MCP tool.
The Core owner supplies trusted identity resolution, challenge delivery and the
Core operator-UI confirmation callback. Disabled unless explicitly enabled.
"""
from __future__ import annotations
import hashlib,ipaddress,json,os,sqlite3,threading,time,uuid
from pathlib import Path
from typing import Any,Callable,Mapping
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from modules.remote_operator_auth import (
    AndroidApprovalChallengeService,VerifiedOperatorIdentity,
    resolve_verified_tailscale_identity,PROTECTED_POSITION_ID,
)

DEFAULT_REGISTRY=Path(r"D:\NiblitAIOS\data\remote-operator\android-public-keys.sqlite3")
ENABLE_ENV="NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED"


class EnrollmentError(ValueError):pass


class EnrolledAndroidKeyRegistry:
    """SQLite registry stores public key material only; enrollment is insert-only."""
    def __init__(self,path:Path=DEFAULT_REGISTRY,*,clock:Callable[[],float]=time.time):
        self.path=Path(path)
        if self.path.drive.lower()!="d:":raise EnrollmentError("registry_must_be_on_d_drive")
        self.clock=clock
        self.path.parent.mkdir(parents=True,exist_ok=True)
        with self._connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS android_operator_keys(
                operator_login TEXT NOT NULL,node_id TEXT NOT NULL,key_id TEXT NOT NULL,
                public_key_der BLOB NOT NULL,allowed_scopes_json TEXT NOT NULL,
                enrolled_at INTEGER NOT NULL,active INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY(operator_login,node_id,key_id))""")
            db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_android_operator_active ON android_operator_keys(operator_login,node_id) WHERE active=1""")

    def _connect(self):
        db=sqlite3.connect(self.path,timeout=5)
        db.execute("PRAGMA busy_timeout=5000")
        return db

    @staticmethod
    def _validate_public_key(public_key_der:bytes)->str:
        try:key=serialization.load_der_public_key(bytes(public_key_der))
        except Exception as exc:raise EnrollmentError("invalid_public_key_der") from exc
        if not isinstance(key,ec.EllipticCurvePublicKey) or not isinstance(key.curve,ec.SECP256R1):
            raise EnrollmentError("android_key_must_be_ecdsa_p256")
        return hashlib.sha256(bytes(public_key_der)).hexdigest()

    def enroll(self,*,identity:VerifiedOperatorIdentity,public_key_der:bytes,
        allowed_scopes:tuple[str,...]|list[str],operator_enrollment_confirmed:bool=False)->dict[str,Any]:
        if operator_enrollment_confirmed is not True:raise EnrollmentError("explicit_operator_enrollment_required")
        login=identity.login.strip().casefold()
        node=identity.node_id.strip()
        if not login or not node:raise EnrollmentError("verified_operator_identity_required")
        scopes=tuple(sorted({str(s).strip().casefold() for s in allowed_scopes if str(s).strip()}))
        forbidden={"niblit.approve","trading.demo.dispatch","trading.live.dispatch"}
        if not scopes or any(s in forbidden for s in scopes):raise EnrollmentError("scope_not_eligible_for_android_enrollment")
        der=bytes(public_key_der);key_id=self._validate_public_key(der)
        try:
            with self._connect() as db:
                db.execute("INSERT INTO android_operator_keys(operator_login,node_id,key_id,public_key_der,allowed_scopes_json,enrolled_at,active) VALUES(?,?,?,?,?,?,1)",
                    (login,node,key_id,der,json.dumps(scopes,separators=(",",":")),int(self.clock())))
        except sqlite3.IntegrityError as exc:raise EnrollmentError("android_key_already_enrolled") from exc
        return {"ok":True,"key_id":key_id,"operator_login":login,"node_id":node,"allowed_scopes":list(scopes)}

    def get_record(self,login:str,node_id:str)->dict[str,Any]|None:
        with self._connect() as db:
            row=db.execute("SELECT key_id,public_key_der,allowed_scopes_json,enrolled_at FROM android_operator_keys WHERE operator_login=? AND node_id=? AND active=1 ORDER BY enrolled_at DESC",
                (str(login).strip().casefold(),str(node_id).strip())).fetchall()
        if len(row)!=1:return None
        key_id,der,scopes,enrolled=row[0]
        return {"key_id":key_id,"public_key_der":bytes(der),"allowed_scopes":tuple(json.loads(scopes)),"enrolled_at":int(enrolled)}

    def revoke(self,*,login:str,node_id:str,key_id:str,operator_enrollment_confirmed:bool=False)->bool:
        if operator_enrollment_confirmed is not True:raise EnrollmentError("explicit_operator_enrollment_required")
        with self._connect() as db:
            cur=db.execute("UPDATE android_operator_keys SET active=0 WHERE operator_login=? AND node_id=? AND key_id=? AND active=1",
                (str(login).strip().casefold(),str(node_id).strip(),str(key_id)))
            return cur.rowcount==1


class RemoteOperatorApprovalBridge:
    """Trusted Core-side orchestration; delivery and Core callback are injected."""
    def __init__(self,*,registry:EnrolledAndroidKeyRegistry,
        core_operator_ui_confirmation:Callable[[VerifiedOperatorIdentity,Mapping[str,Any]],bool],
        deliver_challenge:Callable[[VerifiedOperatorIdentity,Mapping[str,Any]],bool],
        allowed_logins:set[str]|frozenset[str],
        localapi_whois:Callable[[str],Mapping[str,Any]]|None=None,
        serve_proxy_configured:bool=False,enabled:bool|None=None,clock:Callable[[],float]=time.time):
        configured=os.environ.get(ENABLE_ENV,"").strip().lower() in {"1","true","yes","on"}
        self.enabled=configured if enabled is None else (enabled is True and configured)
        self.registry=registry;self.core_sink=core_operator_ui_confirmation
        self.deliver=deliver_challenge;self.allowed_logins=frozenset(allowed_logins)
        self.localapi_whois=localapi_whois;self.serve_proxy_configured=serve_proxy_configured
        self.clock=clock
        self.service=AndroidApprovalChallengeService(
            public_key_resolver=self._resolve_public_key,
            confirmation_sink=self._confirm_core,
            clock=clock)

    def _identity(self,request:Any)->VerifiedOperatorIdentity|None:
        return resolve_verified_tailscale_identity(request,localapi_whois=self.localapi_whois,
            serve_proxy_configured=self.serve_proxy_configured,allowed_logins=self.allowed_logins)

    def _resolve_public_key(self,login:str,node_id:str)->bytes:
        record=self.registry.get_record(login,node_id)
        if record is None:raise EnrollmentError("android_authenticator_not_enrolled")
        return record["public_key_der"]

    def _confirm_core(self,identity:VerifiedOperatorIdentity,assertion:Mapping[str,Any])->bool:
        record=self.registry.get_record(identity.login,identity.node_id)
        if record is None or str(assertion.get("scope") or "") not in record["allowed_scopes"]:
            return False
        if assertion.get("issuer_channel")!="core_operator_ui" or assertion.get("operator_confirmed") is not True:
            return False
        if assertion.get("dispatched") is True or assertion.get("backend_default","paper")!="paper":
            return False
        return self.core_sink(identity,dict(assertion))

    def create_challenge(self,*,request:Any,action:Mapping[str,Any],scope:str,workspace_root:str,challenge_registered:Callable[[Mapping[str,Any]],bool]|None=None)->dict[str,Any]:
        if not self.enabled:return {"ok":False,"reason":"remote_operator_auth_disabled","backend_default":"paper","dispatched":False}
        identity=self._identity(request)
        if identity is None:return {"ok":False,"reason":"tailscale_operator_identity_unverified","backend_default":"paper","dispatched":False}
        record=self.registry.get_record(identity.login,identity.node_id)
        if record is None:return {"ok":False,"reason":"android_authenticator_not_enrolled","backend_default":"paper","dispatched":False}
        scope=str(scope or "").strip().casefold()
        if scope not in record["allowed_scopes"]:return {"ok":False,"reason":"scope_not_enrolled_for_android_authenticator","backend_default":"paper","dispatched":False}
        created=self.service.create_challenge(identity=identity,action=action,scope=scope,workspace_root=workspace_root)
        if not created.get("ok"):return created
        if challenge_registered is not None:
            try:
                if challenge_registered(dict(created["challenge"])) is not True:
                    return {"ok":False,"reason":"core_pending_command_binding_failed","backend_default":"paper","dispatched":False}
            except Exception:
                return {"ok":False,"reason":"core_pending_command_binding_failed","backend_default":"paper","dispatched":False}
        if not self.deliver(identity,created["challenge"]|{"prompt":created["prompt"]}):
            return {"ok":False,"reason":"android_challenge_delivery_failed","backend_default":"paper","dispatched":False}
        return {"ok":True,"challenge_id":created["challenge"]["challenge_id"],"expires_at":created["challenge"]["expires_at"],"delivered":True,"backend_default":"paper","dispatched":False}

    def submit_response(self,*,request:Any,challenge_id:str,decision:str,signature_der_b64:str)->dict[str,Any]:
        if not self.enabled:return {"ok":False,"reason":"remote_operator_auth_disabled","operator_confirmed":False,"dispatched":False}
        identity=self._identity(request)
        if identity is None:return {"ok":False,"reason":"tailscale_operator_identity_unverified","operator_confirmed":False,"dispatched":False}
        result=self.service.verify_response(identity=identity,challenge_id=challenge_id,decision=decision,signature_der_b64=signature_der_b64)
        if result.get("ok") and result.get("approved") and result.get("issuer_channel")!="core_operator_ui":
            return {"ok":False,"reason":"core_confirmation_channel_invalid","operator_confirmed":False,"dispatched":False}
        return result


def remote_operator_auth_enabled()->bool:
    return os.environ.get(ENABLE_ENV,"").strip().lower() in {"1","true","yes","on"}


def build_localapi_whois_resolver(
    whois_query:Callable[[str],Mapping[str,Any]],
)->Callable[[str],Mapping[str,Any]]:
    """Normalize Tailscale LocalAPI WhoIs responses for direct CGNAT peers."""
    def _resolve(peer_ip:str)->Mapping[str,Any]:
        ip_obj=ipaddress.ip_address(str(peer_ip).strip().strip("[]"))
        if ip_obj not in ipaddress.ip_network("100.64.0.0/10"):
            raise ValueError("peer_not_in_tailscale_cgnat")
        raw=whois_query(str(ip_obj))
        if not isinstance(raw,Mapping):
            raise ValueError("invalid_whois_payload")
        user_profile=raw.get("UserProfile") if isinstance(raw.get("UserProfile"),Mapping) else {}
        node_info=raw.get("Node") if isinstance(raw.get("Node"),Mapping) else {}
        login=str(raw.get("user_login") or user_profile.get("LoginName") or "").strip().casefold()
        node_id=str(raw.get("node_id") or node_info.get("ID") or node_info.get("StableID") or "").strip()
        node_name=str(raw.get("node_name") or node_info.get("ComputedName") or node_info.get("Name") or "").strip()
        if not login or not node_id or not node_name:
            raise ValueError("incomplete_whois_identity")
        return {"user_login":login,"node_id":node_id,"node_name":node_name}
    return _resolve


class PrivateTailscaleChallengeTransport:
    """Private Tailscale-only challenge dispatch/response hook (no public HTTP route)."""
    def __init__(self,*,bridge:RemoteOperatorApprovalBridge,allowed_peer_ips:set[str]|frozenset[str]|None=None,
        dispatch_hook:Callable[[VerifiedOperatorIdentity,dict[str,Any]],bool]|None=None):
        self._bridge=bridge
        self._allowed_peers=frozenset(str(x).strip() for x in (allowed_peer_ips or ())) if allowed_peer_ips else None
        self._dispatch_hook=dispatch_hook
        self._lock=threading.RLock()
        self._inflight:dict[str,dict[str,Any]]={}

    def _peer_allowed(self,request:Any)->bool:
        client=getattr(request,"client",None)
        host=str(getattr(client,"host","") or "").strip().strip("[]")
        try:ip=ipaddress.ip_address(host)
        except ValueError:return False
        if not (ip in ipaddress.ip_network("100.64.0.0/10") or ip.is_loopback):
            return False
        if self._allowed_peers is not None and str(ip) not in self._allowed_peers:
            return False
        return True

    def send_challenge(self,*,request:Any,action:Mapping[str,Any],scope:str,workspace_root:str)->dict[str,Any]:
        if not self._peer_allowed(request):
            return {"ok":False,"reason":"private_tailscale_peer_rejected","backend_default":"paper","dispatched":False}
        res=self._bridge.create_challenge(request=request,action=action,scope=scope,workspace_root=workspace_root)
        if not res.get("ok"):
            return res
        cid=res["challenge_id"]
        packet={"challenge_id":cid,"expires_at":res["expires_at"],"scope":scope,"workspace_root":str(workspace_root)}
        if self._dispatch_hook is not None:
            ident=self._bridge._identity(request)
            if ident is None or not bool(self._dispatch_hook(ident,packet)):
                return {"ok":False,"reason":"private_transport_dispatch_failed","backend_default":"paper","dispatched":False}
        with self._lock:
            self._inflight[cid]=packet
        return {"ok":True,"challenge_id":cid,"expires_at":res["expires_at"],"delivered":True,"backend_default":"paper","dispatched":False}

    def receive_signed_response(self,*,request:Any,challenge_id:str,decision:str,signature_der_b64:str)->dict[str,Any]:
        if not self._peer_allowed(request):
            return {"ok":False,"reason":"private_tailscale_peer_rejected","operator_confirmed":False,"dispatched":False}
        out=self._bridge.submit_response(request=request,challenge_id=challenge_id,decision=decision,signature_der_b64=signature_der_b64)
        if out.get("ok"):
            with self._lock:
                self._inflight.pop(challenge_id,None)
        return out


class CorePendingCommandBinding:
    """Core-owned pending command store binding Android assertions strictly to Core records."""
    def __init__(self,*,bridge:RemoteOperatorApprovalBridge,clock:Callable[[],float]=time.time,ttl_seconds:int=120):
        self._bridge=bridge
        self._clock=clock
        self._ttl=max(15,min(int(ttl_seconds),300))
        self._lock=threading.RLock()
        self._pending:dict[str,dict[str,Any]]={}

    def register_pending_command(self,*,command:str,invocation:str,action_payload:Mapping[str,Any],
        scope:str,workspace_root:str,risk_class:str="OPERATOR")->dict[str,Any]:
        raw_text=json.dumps(dict(action_payload),ensure_ascii=False)+str(invocation or "")
        if PROTECTED_POSITION_ID in raw_text:
            return {"ok":False,"reason":"protected_position_excluded","backend_default":"paper","dispatched":False}
        if str(scope).strip().casefold()=="niblit.approve" or str(risk_class).strip().upper()=="TRADING":
            return {"ok":False,"reason":"scope_or_risk_not_eligible","backend_default":"paper","dispatched":False}
        canonical=json.dumps(dict(action_payload),sort_keys=True,separators=(",",":"),ensure_ascii=False).encode("utf-8")
        digest=hashlib.sha256(canonical).hexdigest()
        now=int(self._clock())
        pending_id="pcmd-"+uuid.uuid4().hex
        rec={"pending_id":pending_id,"command":str(command)[:160],"invocation":str(invocation),
             "action_payload":dict(action_payload),"action_digest":digest,"scope":str(scope),
             "workspace_root":str(workspace_root),"risk_class":str(risk_class),
             "created_at":now,"expires_at":now+self._ttl,"state":"pending"}
        with self._lock:
            self._pending[pending_id]=rec
        return {"ok":True,"pending_id":pending_id,"action_digest":digest,"expires_at":rec["expires_at"],
                "backend_default":"paper","dispatched":False}

    def start_approval_challenge(self,*,request:Any,pending_id:str,
        transport:PrivateTailscaleChallengeTransport|None=None)->dict[str,Any]:
        with self._lock:
            rec=self._pending.get(pending_id)
            if rec is None:
                return {"ok":False,"reason":"pending_command_not_found","backend_default":"paper","dispatched":False}
            if rec["state"]!="pending":
                return {"ok":False,"reason":"pending_command_not_pending","backend_default":"paper","dispatched":False}
            if self._clock()>=rec["expires_at"]:
                rec["state"]="expired"
                return {"ok":False,"reason":"pending_command_expired","backend_default":"paper","dispatched":False}
            snap=dict(rec)
        if transport is not None:
            return transport.send_challenge(request=request,action=snap["action_payload"],
                scope=snap["scope"],workspace_root=snap["workspace_root"])
        return self._bridge.create_challenge(request=request,action=snap["action_payload"],
            scope=snap["scope"],workspace_root=snap["workspace_root"])

    def complete_bound_approval(self,*,request:Any,pending_id:str,challenge_id:str,decision:str,
        signature_der_b64:str,authorize_fn:Callable[...,dict[str,Any]],adapter:Any,
        transport:PrivateTailscaleChallengeTransport|None=None)->dict[str,Any]:
        with self._lock:
            rec=self._pending.get(pending_id)
            if rec is None:
                return {"ok":False,"reason":"pending_command_not_found","backend_default":"paper","dispatched":False}
            if rec["state"]!="pending":
                return {"ok":False,"reason":"pending_command_already_resolved","backend_default":"paper","dispatched":False}
            if self._clock()>=rec["expires_at"]:
                rec["state"]="expired"
                return {"ok":False,"reason":"pending_command_expired","backend_default":"paper","dispatched":False}
            snap=dict(rec)

        verified=(transport.receive_signed_response(request=request,challenge_id=challenge_id,
            decision=decision,signature_der_b64=signature_der_b64)
            if transport is not None else self._bridge.submit_response(request=request,
            challenge_id=challenge_id,decision=decision,signature_der_b64=signature_der_b64))
        if not verified.get("ok") or not verified.get("approved"):
            return {"ok":False,"reason":verified.get("reason","android_approval_rejected"),
                    "operator_confirmed":False,"backend_default":"paper","dispatched":False}
        if str(verified.get("action_digest") or "")!=snap["action_digest"]:
            return {"ok":False,"reason":"bound_action_digest_mismatch","operator_confirmed":False,
                    "backend_default":"paper","dispatched":False}
        if str(verified.get("scope") or "")!=snap["scope"] or str(verified.get("workspace_root") or "")!=snap["workspace_root"]:
            return {"ok":False,"reason":"bound_scope_or_workspace_mismatch","operator_confirmed":False,
                    "backend_default":"paper","dispatched":False}

        with self._lock:
            live_rec=self._pending.get(pending_id)
            if live_rec is None or live_rec["state"]!="pending":
                return {"ok":False,"reason":"pending_command_race_rejected","operator_confirmed":False,
                        "backend_default":"paper","dispatched":False}
            live_rec["state"]="consumed"

        auth_res=authorize_fn(adapter,command=snap["command"],invocation=snap["invocation"],
            workspace_root=snap["workspace_root"],operator_confirmed=True,risk_class=snap["risk_class"])
        return {"ok":bool(auth_res.get("ok")),"pending_id":pending_id,"challenge_id":challenge_id,
                "operator_confirmed":bool(auth_res.get("ok")),"backend_default":"paper","dispatched":False,
                "authorization":dict(auth_res)}


__all__=[
    "CorePendingCommandBinding",
    "EnrolledAndroidKeyRegistry",
    "EnrollmentError",
    "PrivateTailscaleChallengeTransport",
    "RemoteOperatorApprovalBridge",
    "build_localapi_whois_resolver",
    "remote_operator_auth_enabled",
]


