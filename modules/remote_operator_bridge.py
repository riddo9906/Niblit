"""Opt-in Tailscale/Android bridge with D:-resident public-key enrollment.

This module deliberately provides no HTTP route, push credential, or MCP tool.
The Core owner supplies trusted identity resolution, challenge delivery and the
Core operator-UI confirmation callback. Disabled unless explicitly enabled.
"""
from __future__ import annotations
import hashlib,ipaddress,json,os,secrets,sqlite3,threading,time,uuid
from contextlib import closing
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


class EnrollmentError(ValueError):
    pass


DEFAULT_CHALLENGE_STATE = Path(r"D:\NiblitAIOS\data\remote-operator\approval-challenges.sqlite3")


class DurableApprovalChallengeStore:
    """D:-resident WAL store; BEGIN IMMEDIATE makes nonce consumption atomic."""

    def __init__(self, path: Path = DEFAULT_CHALLENGE_STATE):
        self.path = Path(path)
        if self.path.drive.lower() != "d:":
            raise ValueError("challenge_state_must_be_on_d_drive")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS approval_challenges (
                    challenge_id TEXT PRIMARY KEY,
                    challenge_json TEXT NOT NULL,
                    nonce_sha256 TEXT NOT NULL,
                    issued_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    state TEXT NOT NULL CHECK(state IN ('pending','consumed','expired')),
                    created_at INTEGER NOT NULL,
                    consumed_at INTEGER,
                    decision TEXT,
                    signer_fingerprint TEXT
                )"""
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_approval_challenges_state ON approval_challenges(state, expires_at)")
            db.execute("""CREATE TABLE IF NOT EXISTS approval_challenge_audit (
                audit_id INTEGER PRIMARY KEY AUTOINCREMENT, challenge_id TEXT,
                event_type TEXT NOT NULL, result TEXT NOT NULL, event_at INTEGER NOT NULL,
                previous_hash TEXT NOT NULL, entry_hash TEXT NOT NULL UNIQUE,
                payload_json TEXT NOT NULL)""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS approval_challenge_audit_no_update
                BEFORE UPDATE ON approval_challenge_audit BEGIN
                SELECT RAISE(ABORT, 'immutable_approval_audit'); END""")
            db.execute("""CREATE TRIGGER IF NOT EXISTS approval_challenge_audit_no_delete
                BEFORE DELETE ON approval_challenge_audit BEGIN
                SELECT RAISE(ABORT, 'immutable_approval_audit'); END""")

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        db.execute("PRAGMA busy_timeout=10000")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        return db

    def create(self, challenge: Mapping[str, Any]) -> None:
        payload = json.dumps(dict(challenge), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        nonce_hash = hashlib.sha256(str(challenge["nonce"]).encode("utf-8")).hexdigest()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """INSERT INTO approval_challenges
                       (challenge_id,challenge_json,nonce_sha256,issued_at,expires_at,state,created_at)
                       VALUES(?,?,?,?,?,'pending',?)""",
                    (str(challenge["challenge_id"]), payload, nonce_hash,
                     int(challenge["issued_at"]), int(challenge["expires_at"]), int(time.time())),
                )
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def get(self, challenge_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT challenge_json,state FROM approval_challenges WHERE challenge_id=?",
                (str(challenge_id),),
            ).fetchone()
        if row is None:
            return None
        return {"challenge": json.loads(row[0]), "state": str(row[1])}

    def record_audit(self, challenge_id: str | None, event_type: str, result: str, now: int) -> None:
        payload = {"challenge_id": challenge_id, "event_type": str(event_type),
                   "result": str(result), "event_at": int(now)}
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute("SELECT entry_hash FROM approval_challenge_audit ORDER BY audit_id DESC LIMIT 1").fetchone()
                previous = str(row[0]) if row else "0" * 64
                entry_hash = hashlib.sha256((previous + "\\n" + payload_json).encode("utf-8")).hexdigest()
                db.execute("INSERT INTO approval_challenge_audit(challenge_id,event_type,result,event_at,previous_hash,entry_hash,payload_json) VALUES(?,?,?,?,?,?,?)",
                           (challenge_id, str(event_type), str(result), int(now), previous, entry_hash, payload_json))
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise

    def audit_events(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT audit_id,payload_json,previous_hash,entry_hash FROM approval_challenge_audit ORDER BY audit_id").fetchall()
        return [{"audit_id": int(row[0]), "payload": json.loads(row[1]),
                 "previous_hash": str(row[2]), "entry_hash": str(row[3])} for row in rows]

    def expire(self, challenge_id: str, now: int) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    """UPDATE approval_challenges SET state='expired'
                       WHERE challenge_id=? AND state='pending' AND expires_at<=?""",
                    (str(challenge_id), int(now)),
                )
                db.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                db.execute("ROLLBACK")
                raise

    def cancel(self, challenge_id: str, now: int) -> bool:
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                cur = db.execute(
                    "UPDATE approval_challenges SET state='expired' WHERE challenge_id=? AND state='pending'",
                    (str(challenge_id),),
                )
                db.execute("COMMIT")
                return cur.rowcount == 1
            except Exception:
                db.execute("ROLLBACK")
                raise

    def consume(self, challenge_id: str, *, nonce: str, now: int,
                decision: str, signer_fingerprint: str) -> str:
        nonce_hash = hashlib.sha256(str(nonce).encode("utf-8")).hexdigest()
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                row = db.execute(
                    """SELECT nonce_sha256,expires_at,state FROM approval_challenges
                       WHERE challenge_id=?""",
                    (str(challenge_id),),
                ).fetchone()
                if row is None:
                    db.execute("COMMIT")
                    return "missing"
                if row[2] != "pending":
                    db.execute("COMMIT")
                    return "replayed"
                if int(now) >= int(row[1]):
                    db.execute(
                        "UPDATE approval_challenges SET state='expired' WHERE challenge_id=? AND state='pending'",
                        (str(challenge_id),),
                    )
                    db.execute("COMMIT")
                    return "expired"
                if not secrets.compare_digest(str(row[0]), nonce_hash):
                    db.execute("COMMIT")
                    return "nonce_mismatch"
                cur = db.execute(
                    """UPDATE approval_challenges SET state='consumed',consumed_at=?,
                       decision=?,signer_fingerprint=?
                       WHERE challenge_id=? AND state='pending'""",
                    (int(now), str(decision), str(signer_fingerprint), str(challenge_id)),
                )
                db.execute("COMMIT")
                return "consumed" if cur.rowcount == 1 else "replayed"
            except Exception:
                db.execute("ROLLBACK")
                raise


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

    def enroll_jwk(self, *, identity: VerifiedOperatorIdentity, jwk: Mapping[str, Any],
        allowed_scopes: tuple[str, ...] | list[str], operator_enrollment_confirmed: bool = False) -> dict[str, Any]:
        """Enroll a public-only P-256 JWK; private `d` material is never accepted."""
        import base64
        if not isinstance(jwk, Mapping) or jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
            raise EnrollmentError("android_jwk_must_be_ec_p256")
        if "d" in jwk:
            raise EnrollmentError("private_jwk_material_forbidden")
        try:
            def decode_coordinate(value: Any) -> int:
                raw = str(value or "")
                if not raw or any(ch not in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_" for ch in raw):
                    raise ValueError
                padded = raw + "=" * ((4 - len(raw) % 4) % 4)
                return int.from_bytes(base64.urlsafe_b64decode(padded.encode("ascii")), "big")
            numbers = ec.EllipticCurvePublicNumbers(decode_coordinate(jwk.get("x")),
                                                     decode_coordinate(jwk.get("y")), ec.SECP256R1())
            public_key = numbers.public_key()
            public_der = public_key.public_bytes(serialization.Encoding.DER,
                                                 serialization.PublicFormat.SubjectPublicKeyInfo)
        except Exception as exc:
            raise EnrollmentError("invalid_android_p256_jwk") from exc
        return self.enroll(identity=identity, public_key_der=public_der,
                           allowed_scopes=allowed_scopes,
                           operator_enrollment_confirmed=operator_enrollment_confirmed)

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
        serve_proxy_configured:bool=False,enabled:bool|None=None,clock:Callable[[],float]=time.time,
        challenge_store:DurableApprovalChallengeStore|None=None):
        configured=os.environ.get(ENABLE_ENV,"").strip().lower() in {"1","true","yes","on"}
        self.enabled=configured if enabled is None else (enabled is True and configured)
        self.registry=registry;self.core_sink=core_operator_ui_confirmation
        self.deliver=deliver_challenge;self.allowed_logins=frozenset(allowed_logins)
        self.localapi_whois=localapi_whois;self.serve_proxy_configured=False
        self.challenge_store=challenge_store
        self.clock=clock
        self._verified_assertions: dict[str, str] = {}
        self._verified_assertions_lock = threading.RLock()
        self.service=AndroidApprovalChallengeService(
            public_key_resolver=self._resolve_public_key,
            confirmation_sink=self._confirm_core,
            clock=clock, challenge_store=challenge_store)

    def record_security_event(self, challenge_id: str | None, event_type: str, result: str) -> None:
        if self.challenge_store is not None:
            self.challenge_store.record_audit(challenge_id, event_type, result, int(self.clock()))

    def _identity(self,request:Any)->VerifiedOperatorIdentity|None:
        return resolve_verified_tailscale_identity(request,localapi_whois=self.localapi_whois,
            serve_proxy_configured=False,allowed_logins=self.allowed_logins,
            raise_localapi_errors=True)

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

    def create_challenge(self,*,request:Any,action:Mapping[str,Any],scope:str,workspace_root:str,
        challenge_registered:Callable[[Mapping[str,Any]],bool]|None=None,endpoint_url:str|None=None,
        tunnel_target:str|None=None,target_digest:str|None=None)->dict[str,Any]:
        if not self.enabled:return {"ok":False,"reason":"remote_operator_auth_disabled","backend_default":"paper","dispatched":False}
        if self.localapi_whois is None:
            self.record_security_event(None, "challenge_rejected", "tailscale_localapi_whois_unconfigured")
            return {"ok":False,"reason":"tailscale_localapi_whois_unconfigured","backend_default":"paper","dispatched":False}
        try:
            identity=self._identity(request)
        except RuntimeError:
            self.record_security_event(None, "challenge_rejected", "tailscale_localapi_whois_unavailable")
            return {"ok":False,"reason":"tailscale_localapi_whois_unavailable","backend_default":"paper","dispatched":False}
        if identity is None:
            self.record_security_event(None, "challenge_rejected", "tailscale_operator_identity_unverified")
            return {"ok":False,"reason":"tailscale_operator_identity_unverified","backend_default":"paper","dispatched":False}
        record=self.registry.get_record(identity.login,identity.node_id)
        if record is None:
            self.record_security_event(None, "challenge_rejected", "android_authenticator_not_enrolled")
            return {"ok":False,"reason":"android_authenticator_not_enrolled","backend_default":"paper","dispatched":False}
        scope=str(scope or "").strip().casefold()
        if scope not in record["allowed_scopes"]:
            self.record_security_event(None, "challenge_rejected", "scope_not_enrolled_for_android_authenticator")
            return {"ok":False,"reason":"scope_not_enrolled_for_android_authenticator","backend_default":"paper","dispatched":False}
        created=self.service.create_challenge(identity=identity,action=action,scope=scope,workspace_root=workspace_root,
            endpoint_url=endpoint_url,tunnel_target=tunnel_target,target_digest=target_digest)
        if not created.get("ok"):return created
        if challenge_registered is not None:
            try:
                if challenge_registered(dict(created["challenge"])) is not True:
                    self.service.cancel_challenge(created["challenge"]["challenge_id"])
                    return {"ok":False,"reason":"core_pending_command_binding_failed","backend_default":"paper","dispatched":False}
            except Exception:
                self.service.cancel_challenge(created["challenge"]["challenge_id"])
                return {"ok":False,"reason":"core_pending_command_binding_failed","backend_default":"paper","dispatched":False}
        if not self.deliver(identity,created["challenge"]|{"prompt":created["prompt"]}):
            self.service.cancel_challenge(created["challenge"]["challenge_id"])
            self.record_security_event(created["challenge"]["challenge_id"], "challenge_rejected", "android_challenge_delivery_failed")
            return {"ok":False,"reason":"android_challenge_delivery_failed","backend_default":"paper","dispatched":False}
        self.record_security_event(created["challenge"]["challenge_id"], "challenge_created", "delivered")
        return {"ok":True,"challenge_id":created["challenge"]["challenge_id"],"expires_at":created["challenge"]["expires_at"],"delivered":True,"backend_default":"paper","dispatched":False}

    def cancel_challenge(self, challenge_id: str) -> bool:
        return self.service.cancel_challenge(challenge_id)

    def consume_verified_assertion(self, assertion: Mapping[str, Any]) -> bool:
        challenge_id = str(assertion.get("challenge_id") or "")
        canonical = json.dumps(dict(assertion), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self._verified_assertions_lock:
            expected = self._verified_assertions.pop(challenge_id, None)
        return bool(expected and secrets.compare_digest(expected, actual))

    def submit_response(self,*,request:Any,challenge_id:str,decision:str,signature_der_b64:str,
        signed_at:int|None=None,signer_public_key_fingerprint:str|None=None)->dict[str,Any]:
        if not self.enabled:return {"ok":False,"reason":"remote_operator_auth_disabled","operator_confirmed":False,"dispatched":False}
        if self.localapi_whois is None:
            return {"ok":False,"reason":"tailscale_localapi_whois_unconfigured","operator_confirmed":False,"dispatched":False}
        try:
            identity=self._identity(request)
        except RuntimeError:
            self.record_security_event(challenge_id, "response_rejected", "tailscale_localapi_whois_unavailable")
            return {"ok":False,"reason":"tailscale_localapi_whois_unavailable","operator_confirmed":False,"dispatched":False}
        if identity is None:
            self.record_security_event(challenge_id, "response_rejected", "tailscale_operator_identity_unverified")
            return {"ok":False,"reason":"tailscale_operator_identity_unverified","operator_confirmed":False,"dispatched":False}
        result=self.service.verify_response(identity=identity,challenge_id=challenge_id,decision=decision,
            signature_der_b64=signature_der_b64,signed_at=signed_at,
            signer_public_key_fingerprint=signer_public_key_fingerprint)
        if result.get("ok") and result.get("approved") and result.get("issuer_channel")!="core_operator_ui":
            return {"ok":False,"reason":"core_confirmation_channel_invalid","operator_confirmed":False,"dispatched":False}
        self.record_security_event(challenge_id, "response_accepted" if result.get("ok") and result.get("approved") else "response_rejected",
                                   str(result.get("reason") or result.get("decision") or "approved"))
        if result.get("ok") and result.get("approved") and result.get("scope") == "mcp.endpoint.update":
            canonical = json.dumps(dict(result), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
            with self._verified_assertions_lock:
                self._verified_assertions[str(result["challenge_id"])] = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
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
                self._bridge.cancel_challenge(cid)
                return {"ok":False,"reason":"private_transport_dispatch_failed","backend_default":"paper","dispatched":False}
        with self._lock:
            self._inflight[cid]=packet
        return {"ok":True,"challenge_id":cid,"expires_at":res["expires_at"],"delivered":True,"backend_default":"paper","dispatched":False}

    def receive_signed_response(self,*,request:Any,challenge_id:str,decision:str,signature_der_b64:str,
        signed_at:int|None=None,signer_public_key_fingerprint:str|None=None)->dict[str,Any]:
        if not self._peer_allowed(request):
            return {"ok":False,"reason":"private_tailscale_peer_rejected","operator_confirmed":False,"dispatched":False}
        out=self._bridge.submit_response(request=request,challenge_id=challenge_id,decision=decision,
            signature_der_b64=signature_der_b64,signed_at=signed_at,
            signer_public_key_fingerprint=signer_public_key_fingerprint)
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
        signature_der_b64:str,signed_at:int|None=None,signer_public_key_fingerprint:str|None=None,
        authorize_fn:Callable[...,dict[str,Any]],adapter:Any,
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
            decision=decision,signature_der_b64=signature_der_b64,signed_at=signed_at,
            signer_public_key_fingerprint=signer_public_key_fingerprint)
            if transport is not None else self._bridge.submit_response(request=request,
            challenge_id=challenge_id,decision=decision,signature_der_b64=signature_der_b64,
            signed_at=signed_at,signer_public_key_fingerprint=signer_public_key_fingerprint))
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
    "DurableApprovalChallengeStore",
    "DEFAULT_CHALLENGE_STATE",
    "PrivateTailscaleChallengeTransport",
    "RemoteOperatorApprovalBridge",
    "build_localapi_whois_resolver",
    "remote_operator_auth_enabled",
]


