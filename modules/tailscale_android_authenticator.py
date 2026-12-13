"""Legacy in-memory HMAC harness for tests.

Production Android approval uses ECDSA P-256 and durable single-use challenge
state in remote_operator_auth / remote_operator_bridge. This module remains a
small deterministic compatibility harness for unit tests only.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

PROTECTED_POSITION_ID = "622748453"
LOOPBACK_ALIASES = frozenset({"localhost", "127.0.0.1", "::1", "tauri.localhost"})
TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def is_loopback_or_tailscale_ip(value: str | None) -> bool:
    if not value:
        return False
    cleaned = str(value).strip().strip("[]").lower()
    if cleaned in LOOPBACK_ALIASES:
        return True
    try:
        return ipaddress.ip_address(cleaned) in TAILSCALE_CGNAT
    except ValueError:
        return False


def evaluate_tailscale_permission_route(
    *,
    peer_ip: str | None,
    host_header: str | None,
    origin_header: str | None,
    tailscale_login: str | None = None,
    tailscale_node: str | None = None,
    allowed_tailscale_identities: set[str] | frozenset[str] | None = None,
    forwarded_headers_present: bool = False,
    require_verified_identity: bool = True,
) -> dict[str, Any]:
    """Evaluate Tailscale/local permission routing without trusting proxy headers."""
    if forwarded_headers_present:
        return {
            "allowed": False,
            "reason": "untrusted_forwarded_headers",
            "route_class": "rejected",
        }
    if not is_loopback_or_tailscale_ip(peer_ip):
        return {
            "allowed": False,
            "reason": "peer_outside_trusted_network",
            "route_class": "rejected",
        }

    try:
        parsed_origin = urlsplit(origin_header or "")
        host_name = urlsplit("//" + (host_header or "")).hostname
        origin_host = parsed_origin.hostname
    except (TypeError, ValueError):
        return {
            "allowed": False,
            "reason": "malformed_origin_or_host",
            "route_class": "rejected",
        }

    if parsed_origin.scheme not in {"http", "https", "tauri"}:
        return {
            "allowed": False,
            "reason": "disallowed_origin_scheme",
            "route_class": "rejected",
        }
    if not (is_loopback_or_tailscale_ip(host_name) and is_loopback_or_tailscale_ip(origin_host)):
        return {
            "allowed": False,
            "reason": "untrusted_host_or_origin",
            "route_class": "rejected",
        }

    host_key = "loopback" if (host_name or "").casefold() in LOOPBACK_ALIASES else (host_name or "").casefold()
    origin_key = "loopback" if (origin_host or "").casefold() in LOOPBACK_ALIASES else (origin_host or "").casefold()
    if not host_key or host_key != origin_key:
        return {
            "allowed": False,
            "reason": "origin_host_mismatch",
            "route_class": "rejected",
        }

    is_tailscale_peer = False
    try:
        is_tailscale_peer = ipaddress.ip_address(str(peer_ip).strip().strip("[]")) in TAILSCALE_CGNAT
    except ValueError:
        is_tailscale_peer = False

    identity = (tailscale_login or "").strip()
    node = (tailscale_node or "").strip()
    if is_tailscale_peer and require_verified_identity:
        if not identity or not node:
            return {
                "allowed": False,
                "reason": "tailscale_identity_required",
                "route_class": "tailscale_unverified",
            }
        if allowed_tailscale_identities is not None and identity not in allowed_tailscale_identities:
            return {
                "allowed": False,
                "reason": "tailscale_identity_not_allowlisted",
                "route_class": "tailscale_unverified",
            }

    return {
        "allowed": True,
        "reason": "verified_tailscale_or_local_route",
        "route_class": "tailscale_authenticated" if is_tailscale_peer else "local_ui",
        "tailscale_identity": identity or None,
        "tailscale_node": node or None,
    }


@dataclass(frozen=True)
class AndroidApprovalChallenge:
    challenge_id: str
    action_digest: str
    scope: str
    workspace_root: str
    tailscale_node: str
    operator_identity: str
    issued_at: float
    expires_at: float
    nonce: str
    operator_id: str = ""
    device_id: str = ""
    tailscale_peer_json: str = "{}"
    endpoint_url: str = ""
    tunnel_target: str = ""
    target_digest: str = ""
    backend_default: str = "paper"
    dispatched: bool = False


class AndroidApprovalAuthenticator:
    """Manages time-bound, single-use Android approval prompts for operator mutations."""

    def __init__(self, signing_key: bytes, *, default_ttl_seconds: int = 120) -> None:
        if not signing_key or len(signing_key) < 16:
            raise ValueError("signing_key must be at least 16 bytes")
        self._signing_key = bytes(signing_key)
        self._default_ttl_seconds = max(15, int(default_ttl_seconds))
        self._lock = threading.RLock()
        self._challenges: dict[str, AndroidApprovalChallenge] = {}
        self._consumed_ids: set[str] = set()

    def create_challenge(
        self,
        *,
        action_payload: dict[str, Any],
        scope: str,
        workspace_root: str,
        tailscale_node: str,
        operator_identity: str,
        ttl_seconds: int | None = None,
        now_ts: float | None = None,
        endpoint_url: str = "",
        tunnel_target: str = "",
        target_digest: str = "",
        tailscale_peer: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw_pos = str(action_payload.get("position_id") or "")
        if raw_pos == PROTECTED_POSITION_ID:
            return {
                "ok": False,
                "reason": "protected_position_excluded",
                "backend_default": "paper",
                "dispatched": False,
            }
        if scope == "niblit.approve":
            return {
                "ok": False,
                "reason": "scope_niblit_approve_forbidden",
                "backend_default": "paper",
                "dispatched": False,
            }

        endpoint = str(endpoint_url or action_payload.get("endpoint_url") or "")
        target = str(tunnel_target or action_payload.get("tunnel_target") or "")
        target_hash = str(target_digest or action_payload.get("target_digest") or "")
        if endpoint:
            parsed_endpoint = urlsplit(endpoint)
            parsed_target = urlsplit(target)
            if (parsed_endpoint.scheme.lower() != "https" or not parsed_endpoint.hostname
                    or parsed_endpoint.username or parsed_endpoint.password or parsed_endpoint.query
                    or parsed_endpoint.fragment or parsed_endpoint.path not in ("", "/")
                    or parsed_endpoint.port not in (None, 443)
                    or parsed_target.scheme.lower() != "http"
                    or parsed_target.hostname not in {"127.0.0.1", "localhost", "::1"}
                    or parsed_target.port != 8795 or parsed_target.username or parsed_target.password
                    or parsed_target.path not in ("", "/") or parsed_target.query or parsed_target.fragment):
                return {"ok": False, "reason": "endpoint_target_not_private_gemini_mcp", "backend_default": "paper", "dispatched": False}
            endpoint = f"https://{parsed_endpoint.hostname.lower().rstrip('.') }"
            expected_target_hash = hashlib.sha256(json.dumps(
                {"endpoint_url": endpoint, "tunnel_target": "http://127.0.0.1:8795"},
                sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            if not target_hash or not hmac.compare_digest(target_hash, expected_target_hash):
                return {"ok": False, "reason": "endpoint_target_digest_mismatch", "backend_default": "paper", "dispatched": False}
            target = "http://127.0.0.1:8795"
            action_payload = dict(action_payload)
            action_payload.update({"endpoint_url": endpoint, "tunnel_target": target, "target_digest": target_hash})
        now = time.time() if now_ts is None else float(now_ts)
        ttl = self._default_ttl_seconds if ttl_seconds is None else max(5, int(ttl_seconds))
        canonical_bytes = json.dumps(action_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        digest = hashlib.sha256(canonical_bytes).hexdigest()
        peer_payload = dict(tailscale_peer or {"login": operator_identity, "node_id": tailscale_node})
        if peer_payload.get("login") != operator_identity or peer_payload.get("node_id") != tailscale_node:
            return {"ok": False, "reason": "tailscale_peer_binding_mismatch", "backend_default": "paper", "dispatched": False}
        challenge_id = f"andr-{uuid.uuid4().hex[:16]}"
        nonce = uuid.uuid4().hex
        challenge = AndroidApprovalChallenge(
            challenge_id=challenge_id,
            action_digest=digest,
            scope=scope,
            workspace_root=workspace_root,
            tailscale_node=tailscale_node,
            operator_identity=operator_identity,
            issued_at=now,
            expires_at=now + ttl,
            nonce=nonce,
            operator_id=operator_identity,
            device_id=tailscale_node,
            tailscale_peer_json=json.dumps(peer_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False),
            endpoint_url=endpoint,
            tunnel_target=target,
            target_digest=target_hash,
        )
        with self._lock:
            self._challenges[challenge_id] = challenge
        return {
            "ok": True,
            "challenge_id": challenge_id,
            "action_digest": digest,
            "scope": scope,
            "tailscale_node": tailscale_node,
            "operator_identity": operator_identity,
            "expires_at": challenge.expires_at,
            "prompt_payload": {
                "title": "Niblit Android Approval Request",
                "challenge_id": challenge_id,
                "scope": scope,
                "workspace_root": workspace_root,
                "tailscale_node": tailscale_node,
                "operator_identity": operator_identity,
                "operator_id": operator_identity,
                "device_id": tailscale_node,
                "tailscale_peer": peer_payload,
                "endpoint_url": endpoint,
                "tunnel_target": target,
                "target_digest": target_hash,
                "action_digest_prefix": digest[:16],
                "actions": ["approve_once", "deny"],
                "backend_default": "paper",
                "dispatched": False,
            },
        }

    def sign_android_response(
        self,
        *,
        challenge_id: str,
        decision: str,
        responder_node: str,
        responder_identity: str,
    ) -> str:
        with self._lock:
            challenge = self._challenges.get(challenge_id)
        if challenge is None:
            raise KeyError(f"Unknown challenge_id: {challenge_id}")
        payload = {
            "challenge_id": challenge.challenge_id,
            "issued_at": int(challenge.issued_at),
            "expires_at": int(challenge.expires_at),
            "nonce": challenge.nonce,
            "operator_id": challenge.operator_id,
            "device_id": challenge.device_id,
            "tailscale_peer": json.loads(challenge.tailscale_peer_json),
            "action_digest": challenge.action_digest,
            "scope": challenge.scope,
            "workspace_root": challenge.workspace_root,
            "endpoint_url": challenge.endpoint_url,
            "tunnel_target": challenge.tunnel_target,
            "target_digest": challenge.target_digest,
            "responder_node": responder_node,
            "responder_identity": responder_identity,
            "decision": decision,
        }
        message = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        return hmac.new(self._signing_key, message, hashlib.sha256).hexdigest()

    def verify_and_consume_response(
        self,
        *,
        challenge_id: str,
        decision: str,
        responder_node: str,
        responder_identity: str,
        signature_hex: str,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        current = time.time() if now_ts is None else float(now_ts)
        if decision not in {"approve_once", "deny"}:
            return {
                "ok": False,
                "approved": False,
                "operator_confirmed": False,
                "reason": "invalid_decision",
                "backend_default": "paper",
                "dispatched": False,
            }

        with self._lock:
            if challenge_id in self._consumed_ids:
                return {
                    "ok": False,
                    "approved": False,
                    "operator_confirmed": False,
                    "reason": "challenge_already_consumed",
                    "backend_default": "paper",
                    "dispatched": False,
                }
            challenge = self._challenges.get(challenge_id)
            if challenge is None:
                return {
                    "ok": False,
                    "approved": False,
                    "operator_confirmed": False,
                    "reason": "challenge_not_found",
                    "backend_default": "paper",
                    "dispatched": False,
                }
            if current >= challenge.expires_at:
                self._challenges.pop(challenge_id, None)
                self._consumed_ids.add(challenge_id)
                return {
                    "ok": False,
                    "approved": False,
                    "operator_confirmed": False,
                    "reason": "challenge_expired",
                    "backend_default": "paper",
                    "dispatched": False,
                }
            if (responder_node != challenge.tailscale_node or responder_identity != challenge.operator_identity
                    or responder_node != challenge.device_id or responder_identity != challenge.operator_id):
                return {
                    "ok": False,
                    "approved": False,
                    "operator_confirmed": False,
                    "reason": "tailscale_identity_mismatch",
                    "backend_default": "paper",
                    "dispatched": False,
                }

            expected_sig = self.sign_android_response(
                challenge_id=challenge.challenge_id,
                decision=decision,
                responder_node=responder_node,
                responder_identity=responder_identity,
            )
            if not hmac.compare_digest(expected_sig, str(signature_hex or "")):
                return {
                    "ok": False,
                    "approved": False,
                    "operator_confirmed": False,
                    "reason": "invalid_authenticator_signature",
                    "backend_default": "paper",
                    "dispatched": False,
                }

            self._consumed_ids.add(challenge_id)
            self._challenges.pop(challenge_id, None)

        approved = decision == "approve_once"
        return {
            "ok": approved,
            "approved": approved,
            "decision": decision,
            "challenge_id": challenge_id,
            "action_digest": challenge.action_digest,
            "operator_confirmed": approved,
            "issuer_channel": "core_operator_ui",
            "authenticator_source": "android_tailscale_authenticator",
            "responder_identity": responder_identity,
            "responder_node": responder_node,
            "backend_default": "paper",
            "dispatched": False,
        }


__all__ = [
    "AndroidApprovalAuthenticator",
    "AndroidApprovalChallenge",
    "PROTECTED_POSITION_ID",
    "evaluate_tailscale_permission_route",
    "is_loopback_or_tailscale_ip",
]
