"""Server-side Tailscale identity resolution and private approval transport hooks.

The default Windows LocalAPI adapter invokes the supported Tailscale CLI LocalAPI
debug client; tests inject a request runner. No client-supplied identity is trusted.
"""
from __future__ import annotations

import ipaddress
import json
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import quote

from modules.remote_operator_auth import (
    FORWARDED_HEADERS,
    TAILSCALE_CGNAT,
    VerifiedOperatorIdentity,
    resolve_verified_tailscale_identity,
)

FORBIDDEN_REMOTE_SCOPES = frozenset({
    "niblit.approve", "trading.demo.dispatch", "trading.live.dispatch",
})


def parse_localapi_whois_payload(payload: Mapping[str, Any]) -> VerifiedOperatorIdentity | None:
    """Parse the documented LocalAPI WhoIs Node/UserProfile response shape."""
    if not isinstance(payload, Mapping):
        return None
    profile = payload.get("UserProfile")
    node = payload.get("Node")
    profile = profile if isinstance(profile, Mapping) else {}
    node = node if isinstance(node, Mapping) else {}
    login = str(profile.get("LoginName") or payload.get("user_login") or "").strip().casefold()
    # StableID is preferred; ID is retained as a compatibility fallback.
    node_id = str(node.get("ID") or node.get("StableID") or payload.get("node_id") or "").strip()
    node_name = str(node.get("ComputedName") or node.get("Name") or payload.get("node_name") or "").strip()
    if not login or not node_id or not node_name:
        return None
    return VerifiedOperatorIdentity(login, node_id, node_name, "tailscale_localapi_whois")


class TailscaleLocalAPIWhoIsClient:
    """WhoIs client using tailscale's LocalAPI CLI bridge on Windows.

    The CLI owns access to the protected LocalAPI endpoint/named pipe. A custom
    runner can be injected for environments with a native LocalAPI socket client.
    """

    def __init__(
        self,
        *,
        executable: str = "tailscale",
        command_runner: Callable[..., Any] = subprocess.run,
        timeout_seconds: float = 5.0,
    ) -> None:
        self.executable = str(executable)
        self._runner = command_runner
        self.timeout_seconds = max(0.5, min(float(timeout_seconds), 15.0))

    def query_whois(self, peer_ip: str) -> Mapping[str, Any]:
        raw_peer = str(peer_ip).strip()
        try:
            if raw_peer.startswith("["):
                closing = raw_peer.find("]")
                if closing < 0:
                    raise ValueError
                peer = ipaddress.ip_address(raw_peer[1:closing])
                suffix = raw_peer[closing + 1:]
                if suffix:
                    if not suffix.startswith(":") or not suffix[1:].isdigit():
                        raise ValueError
                    port = int(suffix[1:])
                else:
                    port = None
            else:
                try:
                    peer = ipaddress.ip_address(raw_peer)
                    port = None
                except ValueError:
                    host, sep, port_text = raw_peer.rpartition(":")
                    if not sep or not port_text.isdigit():
                        raise ValueError
                    peer = ipaddress.ip_address(host)
                    port = int(port_text)
            if port is not None and not 0 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError("invalid_peer_address") from None
        if peer not in TAILSCALE_CGNAT:
            raise ValueError("peer_not_in_tailscale_cgnat")
        addr = f"[{peer}]:{port}" if peer.version == 6 and port is not None else (f"{peer}:{port}" if port is not None else str(peer))
        path = "v0/whois?addr=" + quote(addr, safe=":.[]")
        try:
            result = self._runner(
                [self.executable, "debug", "localapi", "GET", path],
                capture_output=True, text=True, timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("tailscale_localapi_timeout") from None
        except FileNotFoundError:
            raise RuntimeError("tailscale_cli_not_found") from None
        except Exception:
            raise RuntimeError("tailscale_localapi_unavailable") from None
        if getattr(result, "returncode", 1) != 0:
            raise RuntimeError("tailscale_localapi_whois_failed")
        stdout = getattr(result, "stdout", "")
        try:
            payload = json.loads(stdout)
        except (TypeError, ValueError):
            raise RuntimeError("tailscale_localapi_whois_invalid_json") from None
        identity = parse_localapi_whois_payload(payload)
        if identity is None:
            raise RuntimeError("tailscale_localapi_identity_incomplete")
        return {
            "user_login": identity.login,
            "node_id": identity.node_id,
            "node_name": identity.node_name,
        }


def resolve_tailscale_operator_permission(
    *,
    headers: Mapping[str, str],
    peer_ip: str,
    scope: str,
    allowed_logins: set[str] | frozenset[str],
    whois_client: TailscaleLocalAPIWhoIsClient | None = None,
    whois_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
    serve_proxy_configured: bool = False,
    allowed_scopes: set[str] | frozenset[str] | None = None,
    payload: Any = None,
) -> dict[str, Any]:
    """Resolve a trusted Tailscale identity and enforce operator/scope policy."""
    normalized_headers = {str(k).casefold(): str(v) for k, v in headers.items()}
    if any(normalized_headers.get(name) for name in FORWARDED_HEADERS):
        return {"ok": False, "reason": "untrusted_forwarded_headers", "identity": None}
    normalized_scope = str(scope or "").strip().casefold()
    if normalized_scope in FORBIDDEN_REMOTE_SCOPES:
        return {"ok": False, "reason": "forbidden_remote_scope", "identity": None}
    if allowed_scopes is not None and normalized_scope not in {
        str(item).strip().casefold() for item in allowed_scopes
    }:
        return {"ok": False, "reason": "scope_not_allowlisted", "identity": None}
    if payload is not None and _contains_protected_position(payload):
        return {"ok": False, "reason": "protected_position_excluded", "identity": None}
    try:
        peer = ipaddress.ip_address(str(peer_ip).strip().strip("[]"))
    except ValueError:
        return {"ok": False, "reason": "invalid_peer_ip", "identity": None}
    fetcher = whois_fetcher or (whois_client.query_whois if whois_client else None)
    identity = resolve_verified_tailscale_identity(
        _RequestView(peer_ip=str(peer), headers=normalized_headers),
        localapi_whois=fetcher,
        serve_proxy_configured=serve_proxy_configured,
        allowed_logins=allowed_logins,
    )
    if identity is None:
        return {"ok": False, "reason": "unauthenticated_or_unallowlisted_tailscale_peer", "identity": None}
    return {"ok": True, "reason": "authorized_tailscale_operator", "identity": identity}


@dataclass
class _RequestView:
    client: Any
    headers: Mapping[str, str]

    def __init__(self, peer_ip: str, headers: Mapping[str, str]):
        self.client = type("Peer", (), {"host": peer_ip})()
        self.headers = headers


def _contains_protected_position(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(622748453 in str(key) or _contains_protected_position(item)
                   for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_protected_position(item) for item in value)
    if isinstance(value, (str, int)):
        return 622748453 in str(value)
    return False


class TailscalePrivateChallengeTransport:
    """Callback transport boundary; delivery/response are served only after re-resolving peer identity.

    The callbacks must be private tailnet HTTP clients/handlers. This class does
    not open a listener, configure Serve/Funnel, or accept identity from packets.
    """

    def __init__(
        self,
        *,
        allowed_logins: set[str] | frozenset[str],
        deliver_private: Callable[[VerifiedOperatorIdentity, Mapping[str, Any]], bool],
        whois_client: TailscaleLocalAPIWhoIsClient | None = None,
        whois_fetcher: Callable[[str], Mapping[str, Any]] | None = None,
        serve_proxy_configured: bool = False,
    ) -> None:
        self.allowed_logins = frozenset(str(x).strip().casefold() for x in allowed_logins if str(x).strip())
        self.deliver_private = deliver_private
        self.whois_client = whois_client
        self.whois_fetcher = whois_fetcher
        self.serve_proxy_configured = bool(serve_proxy_configured)

    def resolve_peer(self, *, peer_ip: str, headers: Mapping[str, str]) -> VerifiedOperatorIdentity:
        result = resolve_tailscale_operator_permission(
            headers=headers, peer_ip=peer_ip, scope="operator.command.execute",
            allowed_logins=self.allowed_logins, whois_client=self.whois_client,
            whois_fetcher=self.whois_fetcher,
            serve_proxy_configured=self.serve_proxy_configured,
        )
        if not result["ok"]:
            raise PermissionError(result["reason"])
        return result["identity"]

    def dispatch(self, *, peer_ip: str, headers: Mapping[str, str],
                 packet: Mapping[str, Any]) -> bool:
        identity = self.resolve_peer(peer_ip=peer_ip, headers=headers)
        # Only challenge metadata is permitted; never transmit Core command args.
        challenge = packet.get("challenge")
        prompt = packet.get("prompt")
        if not isinstance(challenge, Mapping) or not isinstance(prompt, Mapping):
            return False
        if set(packet) - {"challenge", "prompt"}:
            return False
        return bool(self.deliver_private(identity, {"challenge": dict(challenge), "prompt": dict(prompt)}))

    def resolve_response_peer(self, *, peer_ip: str, headers: Mapping[str, str]) -> VerifiedOperatorIdentity:
        return self.resolve_peer(peer_ip=peer_ip, headers=headers)


class RemoteOperatorApprovalTransport:
    """Adapter joining verified private transport callbacks to the Core bridge."""

    def __init__(self, *, transport: TailscalePrivateChallengeTransport, bridge: Any):
        self.transport = transport
        self.bridge = bridge

    def send_to_verified_identity(self, identity: VerifiedOperatorIdentity,
                                  packet: Mapping[str, Any]) -> bool:
        if identity.source != "tailscale_localapi_whois":
            return False
        if identity.login.strip().casefold() not in self.transport.allowed_logins:
            return False
        prompt = packet.get("prompt")
        if not isinstance(prompt, Mapping):
            return False
        if "challenge" in packet:
            if set(packet) - {"challenge", "prompt"}:
                return False
            challenge = packet.get("challenge")
        else:
            # RemoteOperatorApprovalBridge passes challenge fields flat,
            # with the prompt added as a sibling field.
            challenge = {key: value for key, value in packet.items() if key != "prompt"}
        allowed_challenge_fields = {
            "challenge_id", "action_digest", "scope", "workspace_root",
            "tailscale_node_id", "operator_identity", "operator_id", "device_id",
            "tailscale_peer", "endpoint_url", "tunnel_target", "target_digest",
            "issued_at", "expires_at", "nonce",
        }
        allowed_prompt_fields = {
            "title", "action", "workspace", "endpoint_url", "tunnel_target", "target_digest",
            "action_digest_prefix", "expires_at", "decisions", "backend_default", "dispatched",
        }
        if not isinstance(challenge, Mapping) or set(challenge) - allowed_challenge_fields:
            return False
        if (str(challenge.get("operator_id") or "").casefold() != identity.login.casefold()
                or str(challenge.get("device_id") or "") != identity.node_id
                or str(challenge.get("tailscale_node_id") or "") != identity.node_id):
            return False
        peer = challenge.get("tailscale_peer")
        if (not isinstance(peer, Mapping)
                or str(peer.get("node_id") or "") != identity.node_id
                or str(peer.get("login") or "").casefold() != identity.login.casefold()
                or str(peer.get("source") or "") != identity.source
                or (identity.peer_ip and str(peer.get("peer_ip") or "") != identity.peer_ip)):
            return False
        if set(prompt) - allowed_prompt_fields:
            return False
        return bool(self.transport.deliver_private(
            identity, {"challenge": dict(challenge), "prompt": dict(prompt)}))

    def receive_signed_response(self, *, request: Any, challenge_id: str,
                                decision: str, signature_der_b64: str,
                                signed_at: int | None = None,
                                signer_public_key_fingerprint: str | None = None) -> dict[str, Any]:
        peer_ip = request.client.host if request.client else ""
        identity = self.transport.resolve_response_peer(
            peer_ip=peer_ip, headers=request.headers)
        result = self.bridge.submit_response(
            request=request, challenge_id=challenge_id, decision=decision,
            signature_der_b64=signature_der_b64, signed_at=signed_at,
            signer_public_key_fingerprint=signer_public_key_fingerprint)
        if result.get("ok") and result.get("operator_identity") not in {None, identity.login}:
            return {"ok": False, "reason": "response_identity_binding_mismatch",
                    "operator_confirmed": False, "dispatched": False}
        return result
__all__ = [
    "FORBIDDEN_REMOTE_SCOPES", "TailscaleLocalAPIWhoIsClient",
    "TailscalePrivateChallengeTransport", "RemoteOperatorApprovalTransport", "parse_localapi_whois_payload",
    "resolve_tailscale_operator_permission",
]


# Override the initial structural scanner with value-wide recursive matching.
def _contains_protected_position(value: Any) -> bool:
    protected = str(622748453)
    if isinstance(value, Mapping):
        return any(protected in str(key) or _contains_protected_position(item)
                   for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_protected_position(item) for item in value)
    if isinstance(value, (str, int)):
        return protected in str(value)
    return False
