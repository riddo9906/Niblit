"""Fail-closed remote operator identity and Android asymmetric approval protocol.

This module is not an HTTP route and must only be called from Core's trusted
operator UI seam. Android device identity is obtained exclusively from the
Windows Tailscale LocalAPI WhoIs result for a direct tailnet peer. Tailscale
Serve user headers are never accepted as an Android device/node identity.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import secrets
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

PROTECTED_POSITION_ID = "622748453"
TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")
FORWARDED_HEADERS = frozenset({"forwarded", "x-forwarded-for", "x-real-ip", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port", "x-forwarded-prefix", "x-original-host", "x-original-forwarded-for"})


@dataclass(frozen=True)
class VerifiedOperatorIdentity:
    login: str
    node_id: str
    node_name: str
    source: str
    peer_ip: str = ""


def _same_origin(request: Any) -> bool:
    """Require exact Origin/Host authority agreement, including effective port."""
    headers = request.headers
    try:
        raw_origin = str(headers.get("origin", "")).strip()
        raw_host = str(headers.get("host", "")).strip()
        origin = urlsplit(raw_origin)
        host = urlsplit("//" + raw_host)
        peer = request.client.host if request.client else ""
        if origin.scheme not in {"https", "http", "tauri"} or not origin.hostname or not host.hostname:
            return False
        if origin.username or origin.password or origin.path or origin.query or origin.fragment:
            return False
        if host.username or host.password or host.path or host.query or host.fragment:
            return False
        if origin.hostname.casefold() != host.hostname.casefold():
            return False
        if origin.scheme in {"http", "https"}:
            default_port = 443 if origin.scheme == "https" else 80
            origin_port = origin.port or default_port
            host_port = host.port or default_port
        else:
            origin_port = origin.port
            host_port = host.port
        if origin_port != host_port or not peer:
            return False
        return True
    except (TypeError, ValueError):
        return False


def resolve_verified_tailscale_identity(
    request: Any,
    *,
    localapi_whois: Callable[[str], Mapping[str, Any]] | None = None,
    serve_proxy_configured: bool = False,
    allowed_logins: frozenset[str] | set[str] = frozenset(),
    raise_localapi_errors: bool = False,
) -> VerifiedOperatorIdentity | None:
    """Resolve identity from trusted infrastructure, never from request args.

    Only direct CGNAT tailnet peers resolved through server-side LocalAPI WhoIs
    are eligible. Loopback and Tailscale Serve headers cannot identify an
    enrolled Android device and are always rejected here.
    """
    headers = request.headers
    if any(headers.get(name) for name in FORWARDED_HEADERS):
        return None
    if not _same_origin(request):
        return None
    client = request.client
    peer_text = client.host if client else ""
    try:
        peer = ipaddress.ip_address(peer_text)
    except ValueError:
        return None

    identity: VerifiedOperatorIdentity | None = None
    if peer in TAILSCALE_CGNAT:
        if localapi_whois is None:
            return None
        try:
            peer_port = getattr(client, "port", None)
            if peer_port is not None:
                peer_address = f"[{peer}]:{int(peer_port)}" if peer.version == 6 else f"{peer}:{int(peer_port)}"
                if not 0 <= int(peer_port) <= 65535:
                    return None
            else:
                peer_address = str(peer)
            record = localapi_whois(peer_address)
            login = str(record.get("user_login") or "").strip().casefold()
            node_id = str(record.get("node_id") or "").strip()
            node_name = str(record.get("node_name") or "").strip()
            if not login or not node_id or not node_name:
                return None
            identity = VerifiedOperatorIdentity(login, node_id, node_name, "tailscale_localapi_whois", str(peer))
        except Exception:
            if raise_localapi_errors:
                raise RuntimeError("tailscale_localapi_whois_unavailable") from None
            return None
    # No loopback/Serve fallback: it cannot prove the Android device Node.ID.
    if identity is None:
        return None
    allow = {str(item).strip().casefold() for item in allowed_logins if str(item).strip()}
    if not allow or identity.login not in allow:
        return None
    return identity


def _contains_protected_position(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(PROTECTED_POSITION_ID in str(key) or _contains_protected_position(item)
                   for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_protected_position(item) for item in value)
    if isinstance(value, (str, int)):
        return PROTECTED_POSITION_ID in str(value)
    return False


def _contains_self_approval(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(_contains_self_approval(item) for item in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_self_approval(item) for item in value)
    return isinstance(value, str) and value.strip().casefold() == "niblit.approve"

def canonical_challenge_message(
    challenge: Mapping[str, Any],
    decision: str,
    *,
    signed_at: int | None = None,
    signer_public_key_fingerprint: str = "",
) -> bytes:
    """Canonical v2 signature input; endpoint and peer identity are first-class fields."""
    peer = challenge.get("tailscale_peer")
    payload = {
        "protocol": "niblit.android-approval.v2",
        "challenge_id": str(challenge["challenge_id"]),
        "issued_at": int(challenge["issued_at"]),
        "expires_at": int(challenge["expires_at"]),
        "nonce": str(challenge["nonce"]),
        "operator_id": str(challenge.get("operator_id") or challenge["operator_identity"]),
        "device_id": str(challenge.get("device_id") or challenge["tailscale_node_id"]),
        "tailscale_peer": dict(peer) if isinstance(peer, Mapping) else {},
        "operator_identity": str(challenge["operator_identity"]),
        "tailscale_node_id": str(challenge["tailscale_node_id"]),
        "scope": str(challenge["scope"]),
        "workspace_root": str(challenge["workspace_root"]),
        "action_digest": str(challenge["action_digest"]),
        "endpoint_url": str(challenge.get("endpoint_url") or ""),
        "tunnel_target": str(challenge.get("tunnel_target") or ""),
        "target_digest": str(challenge.get("target_digest") or ""),
        "decision": str(decision),
        "signer_public_key_fingerprint": str(signer_public_key_fingerprint or "").lower(),
        "signed_at": int(signed_at if signed_at is not None else challenge["issued_at"]),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


class AndroidApprovalChallengeService:
    """ECDSA P-256 challenge verifier with optional durable, atomic single-use state."""

    def __init__(
        self,
        *,
        public_key_resolver: Callable[[str, str], bytes],
        confirmation_sink: Callable[[VerifiedOperatorIdentity, Mapping[str, Any]], bool],
        ttl_seconds: int = 120,
        clock: Callable[[], float] = time.time,
        challenge_store: Any = None,
    ) -> None:
        self._public_key_resolver = public_key_resolver
        self._confirmation_sink = confirmation_sink
        self._ttl = max(15, min(int(ttl_seconds), 300))
        self._clock = clock
        self._challenge_store = challenge_store
        self._lock = threading.RLock()
        self._pending: dict[str, dict[str, Any]] = {}
        self._consumed: set[str] = set()

    def _get_challenge(self, challenge_id: str) -> tuple[dict[str, Any] | None, str]:
        if self._challenge_store is not None:
            record = self._challenge_store.get(challenge_id)
            if record is None:
                return None, "missing"
            return dict(record["challenge"]), str(record["state"])
        with self._lock:
            challenge = self._pending.get(challenge_id)
            if challenge is None:
                return None, "consumed" if challenge_id in self._consumed else "missing"
            return dict(challenge), "pending"

    def create_challenge(
        self,
        *,
        identity: VerifiedOperatorIdentity,
        action: Mapping[str, Any],
        scope: str,
        workspace_root: str,
        endpoint_url: str | None = None,
        tunnel_target: str | None = None,
        target_digest: str | None = None,
    ) -> dict[str, Any]:
        if _contains_protected_position(action):
            return {"ok": False, "reason": "protected_position_excluded", "backend_default": "paper", "dispatched": False}
        normalized_scope = str(scope or "").strip().casefold()
        if _contains_self_approval(action) or normalized_scope in {"niblit.approve", "trading.demo.dispatch", "trading.live.dispatch"}:
            return {"ok": False, "reason": "scope_not_eligible_for_remote_operator_approval", "backend_default": "paper", "dispatched": False}
        try:
            public_der = self._public_key_resolver(identity.login, identity.node_id)
            public_key = serialization.load_der_public_key(public_der)
            if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(public_key.curve, ec.SECP256R1):
                raise ValueError("android_key_must_be_ecdsa_p256")
        except Exception:
            return {"ok": False, "reason": "android_authenticator_not_enrolled", "backend_default": "paper", "dispatched": False}
        endpoint = str(endpoint_url if endpoint_url is not None else action.get("endpoint_url") or "")
        target = str(tunnel_target if tunnel_target is not None else action.get("tunnel_target") or "")
        target_hash = str(target_digest if target_digest is not None else action.get("target_digest") or "")
        if endpoint:
            expected_target_hash = hashlib.sha256(json.dumps(
                {"endpoint_url": endpoint, "tunnel_target": target},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            if not target or not target_hash or not hmac.compare_digest(expected_target_hash, target_hash):
                return {"ok": False, "reason": "endpoint_target_binding_invalid", "backend_default": "paper", "dispatched": False}
        now = int(self._clock())
        peer = {
            "peer_ip": str(identity.peer_ip or ""),
            "login": str(identity.login),
            "node_id": str(identity.node_id),
            "node_name": str(identity.node_name),
            "source": str(identity.source),
        }
        challenge = {
            "challenge_id": "andr-" + uuid.uuid4().hex,
            "action_digest": hashlib.sha256(json.dumps(dict(action), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")).hexdigest(),
            "scope": normalized_scope[:160],
            "workspace_root": str(workspace_root),
            "tailscale_node_id": identity.node_id,
            "operator_identity": identity.login,
            "operator_id": identity.login,
            "device_id": identity.node_id,
            "tailscale_peer": peer,
            "endpoint_url": endpoint,
            "tunnel_target": target,
            "target_digest": target_hash,
            "issued_at": now,
            "expires_at": now + self._ttl,
            "nonce": secrets.token_urlsafe(32),
        }
        try:
            if self._challenge_store is not None:
                self._challenge_store.create(challenge)
            else:
                with self._lock:
                    self._pending[challenge["challenge_id"]] = challenge
        except Exception:
            return {"ok": False, "reason": "challenge_state_persistence_failed", "backend_default": "paper", "dispatched": False}
        return {
            "ok": True,
            "challenge": dict(challenge),
            "prompt": {
                "title": "Niblit operator approval",
                "action": str(scope)[:120],
                "workspace": str(workspace_root),
                "endpoint_url": endpoint,
                "tunnel_target": target,
                "target_digest": target_hash,
                "action_digest_prefix": challenge["action_digest"][:16],
                "expires_at": challenge["expires_at"],
                "decisions": ["approve", "reject"],
                "backend_default": "paper",
                "dispatched": False,
            },
        }

    def cancel_challenge(self, challenge_id: str) -> bool:
        if self._challenge_store is not None:
            return bool(self._challenge_store.cancel(challenge_id, int(self._clock())))
        with self._lock:
            challenge = self._pending.pop(challenge_id, None)
            self._consumed.add(challenge_id)
            return challenge is not None

    def verify_response(
        self,
        *,
        identity: VerifiedOperatorIdentity,
        challenge_id: str,
        decision: str,
        signature_der_b64: str,
        signed_at: int | None = None,
        signer_public_key_fingerprint: str | None = None,
    ) -> dict[str, Any]:
        import base64
        if decision not in {"approve", "reject", "approve_once", "deny"}:
            return {"ok": False, "reason": "invalid_decision", "operator_confirmed": False, "dispatched": False}
        approved_decision = decision in {"approve", "approve_once"}
        stored_decision = "approve_once" if approved_decision else "deny"
        challenge, state = self._get_challenge(challenge_id)
        if challenge is None or state != "pending":
            return {"ok": False, "reason": "challenge_missing_or_consumed", "operator_confirmed": False, "dispatched": False}
        now = int(self._clock())
        if now >= int(challenge["expires_at"]):
            if self._challenge_store is not None:
                self._challenge_store.expire(challenge_id, now)
            else:
                with self._lock:
                    self._pending.pop(challenge_id, None)
                    self._consumed.add(challenge_id)
            return {"ok": False, "reason": "challenge_expired", "operator_confirmed": False, "dispatched": False}
        peer = challenge.get("tailscale_peer") if isinstance(challenge.get("tailscale_peer"), Mapping) else {}
        if (
            identity.login.casefold() != str(challenge["operator_identity"]).casefold()
            or identity.node_id != challenge["tailscale_node_id"]
            or identity.login.casefold() != str(challenge.get("operator_id") or "").casefold()
            or identity.node_id != str(challenge.get("device_id") or "")
            or str(peer.get("node_id") or "") != identity.node_id
            or str(peer.get("source") or "") != identity.source
            or (identity.peer_ip and str(peer.get("peer_ip") or "") != identity.peer_ip)
        ):
            return {"ok": False, "reason": "tailscale_identity_mismatch", "operator_confirmed": False, "dispatched": False}
        if signed_at is None or not signer_public_key_fingerprint:
            return {"ok": False, "reason": "signed_response_metadata_required", "operator_confirmed": False, "dispatched": False}
        signed_at = int(signed_at)
        if signed_at < int(challenge["issued_at"]) - 30 or signed_at > min(int(challenge["expires_at"]), now + 30):
            return {"ok": False, "reason": "signed_response_timestamp_invalid", "operator_confirmed": False, "dispatched": False}
        try:
            public_der = self._public_key_resolver(identity.login, identity.node_id)
            public_key = serialization.load_der_public_key(public_der)
            if not isinstance(public_key, ec.EllipticCurvePublicKey) or not isinstance(public_key.curve, ec.SECP256R1):
                raise ValueError("wrong key type")
            fingerprint = hashlib.sha256(bytes(public_der)).hexdigest()
            if not hmac.compare_digest(fingerprint, str(signer_public_key_fingerprint).strip().lower()):
                raise ValueError("signer fingerprint mismatch")
            signature = base64.b64decode(signature_der_b64, validate=True)
            message = canonical_challenge_message(
                challenge, decision, signed_at=signed_at,
                signer_public_key_fingerprint=fingerprint,
            )
            public_key.verify(signature, message, ec.ECDSA(hashes.SHA256()))
        except Exception:
            return {"ok": False, "reason": "authenticator_signature_invalid", "operator_confirmed": False, "dispatched": False}

        if self._challenge_store is not None:
            consumed = self._challenge_store.consume(
                challenge_id, nonce=str(challenge["nonce"]), now=now,
                decision=stored_decision, signer_fingerprint=fingerprint,
            )
            if consumed != "consumed":
                reason = "challenge_expired" if consumed == "expired" else "challenge_missing_or_consumed"
                return {"ok": False, "reason": reason, "operator_confirmed": False, "dispatched": False}
        else:
            with self._lock:
                live = self._pending.get(challenge_id)
                if live is None or challenge_id in self._consumed:
                    return {"ok": False, "reason": "challenge_missing_or_consumed", "operator_confirmed": False, "dispatched": False}
                self._consumed.add(challenge_id)
                self._pending.pop(challenge_id, None)

        if not approved_decision:
            return {"ok": True, "approved": False, "decision": decision, "operator_confirmed": False, "backend_default": "paper", "dispatched": False}
        assertion = {
            "challenge_id": challenge_id,
            "action_digest": challenge["action_digest"],
            "scope": challenge["scope"],
            "workspace_root": challenge["workspace_root"],
            "operator_identity": identity.login,
            "operator_id": identity.login,
            "tailscale_node_id": identity.node_id,
            "device_id": identity.node_id,
            "tailscale_peer": dict(challenge["tailscale_peer"]),
            "endpoint_url": challenge["endpoint_url"],
            "tunnel_target": challenge["tunnel_target"],
            "target_digest": challenge["target_digest"],
            "signer_public_key_fingerprint": fingerprint,
            "signed_at": signed_at,
            "issuer_channel": "core_operator_ui",
            "operator_confirmed": True,
            "single_use": True,
            "decision": "approve_once",
            "backend_default": "paper",
            "dispatched": False,
        }
        if not self._confirmation_sink(identity, assertion):
            return {"ok": False, "reason": "core_confirmation_sink_refused", "operator_confirmed": False, "dispatched": False}
        return {"ok": True, "approved": True, **assertion, "backend_default": "paper", "dispatched": False}


class AndroidKeyEnrollmentRegistry:
    """Opt-in registry for enrolled ECDSA P-256 public keys bound to operator logins."""

    def __init__(self, *, storage_path: str | Path | None = None, persist_on_disk: bool = False) -> None:
        self._lock = threading.RLock()
        self._keys: dict[tuple[str, str], bytes] = {}
        self._persist = bool(persist_on_disk and storage_path is not None)
        self._path = Path(storage_path) if storage_path is not None else None
        if self._persist and self._path is not None:
            if self._path.drive.lower() != "d:":
                raise ValueError("Enrollment registry storage must reside on D:")
            self._load_from_disk()

    def _load_from_disk(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        raw = json.loads(self._path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return
        for key_str, der_hex in raw.items():
            if "::" in key_str and isinstance(der_hex, str):
                login, node_id = key_str.split("::", 1)
                self._keys[(login.strip().casefold(), node_id.strip())] = bytes.fromhex(der_hex)

    def _save_to_disk(self) -> None:
        if not self._persist or self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        serializable = {f"{k[0]}::{k[1]}": v.hex() for k, v in self._keys.items()}
        self._path.write_text(json.dumps(serializable, indent=2, sort_keys=True), encoding="utf-8")

    def enroll_key(self, *, login: str, node_id: str, public_der: bytes) -> bool:
        norm_login = str(login or "").strip().casefold()
        norm_node = str(node_id or "").strip()
        if not norm_login or not norm_node or not public_der:
            return False
        loaded = serialization.load_der_public_key(bytes(public_der))
        if not isinstance(loaded, ec.EllipticCurvePublicKey):
            raise ValueError("Only ECDSA elliptic curve public keys are supported")
        with self._lock:
            self._keys[(norm_login, norm_node)] = bytes(public_der)
            self._save_to_disk()
        return True

    def resolve_public_key(self, login: str, node_id: str) -> bytes:
        norm_login = str(login or "").strip().casefold()
        norm_node = str(node_id or "").strip()
        with self._lock:
            der = self._keys.get((norm_login, norm_node))
        if der is None:
            raise KeyError("android_authenticator_not_enrolled")
        return der


class GovernedChallengeTransportBridge:
    """Opt-in transport hook routing signed Android responses into Core confirmation."""

    def __init__(
        self,
        *,
        challenge_service: AndroidApprovalChallengeService,
        transport_sender: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> None:
        self._service = challenge_service
        self._transport_sender = transport_sender
        self._lock = threading.RLock()
        self._dispatched_challenges: dict[str, dict[str, Any]] = {}

    def dispatch_challenge(
        self,
        *,
        identity: VerifiedOperatorIdentity,
        action: Mapping[str, Any],
        scope: str,
        workspace_root: str,
    ) -> dict[str, Any]:
        created = self._service.create_challenge(
            identity=identity,
            action=action,
            scope=scope,
            workspace_root=workspace_root,
        )
        if not created.get("ok"):
            return created
        prompt_packet = {
            "challenge": created["challenge"],
            "prompt": created["prompt"],
            "recipient_identity": identity.login,
            "recipient_node_id": identity.node_id,
        }
        delivered = True
        if self._transport_sender is not None:
            delivered = bool(self._transport_sender(prompt_packet))
        if not delivered:
            return {
                "ok": False,
                "reason": "challenge_transport_delivery_failed",
                "backend_default": "paper",
                "dispatched": False,
            }
        cid = created["challenge"]["challenge_id"]
        with self._lock:
            self._dispatched_challenges[cid] = dict(prompt_packet)
        return {
            "ok": True,
            "delivered": True,
            "challenge_id": cid,
            "prompt": created["prompt"],
            "backend_default": "paper",
            "dispatched": False,
        }

    def submit_signed_response(
        self,
        *,
        identity: VerifiedOperatorIdentity,
        challenge_id: str,
        decision: str,
        signature_der_b64: str,
    ) -> dict[str, Any]:
        result = self._service.verify_response(
            identity=identity,
            challenge_id=challenge_id,
            decision=decision,
            signature_der_b64=signature_der_b64,
        )
        if result.get("ok"):
            with self._lock:
                self._dispatched_challenges.pop(challenge_id, None)
        return result


__all__ = [
    "AndroidApprovalChallengeService",
    "AndroidKeyEnrollmentRegistry",
    "GovernedChallengeTransportBridge",
    "VerifiedOperatorIdentity",
    "canonical_challenge_message",
    "resolve_verified_tailscale_identity",
]



