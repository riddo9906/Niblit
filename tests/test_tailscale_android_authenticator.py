from __future__ import annotations

from dataclasses import replace

from modules.remote_activation_workflow import build_endpoint_update_action
from modules.tailscale_android_authenticator import (
    AndroidApprovalAuthenticator,
    PROTECTED_POSITION_ID,
    evaluate_tailscale_permission_route,
)


def test_tailscale_route_accepts_verified_identity_and_local_ui():
    ts = evaluate_tailscale_permission_route(
        peer_ip="100.100.20.30",
        host_header="100.100.20.30:8801",
        origin_header="http://100.100.20.30:5202",
        tailscale_login="riyaad@tailnet",
        tailscale_node="pixel-android",
        allowed_tailscale_identities={"riyaad@tailnet"},
    )
    assert ts["allowed"] is True
    assert ts["route_class"] == "tailscale_authenticated"

    local = evaluate_tailscale_permission_route(
        peer_ip="127.0.0.1",
        host_header="127.0.0.1:8801",
        origin_header="tauri://localhost",
    )
    assert local["allowed"] is True
    assert local["route_class"] == "local_ui"


def test_tailscale_route_rejects_unauthenticated_and_forwarded_spoofs():
    unverified_ts = evaluate_tailscale_permission_route(
        peer_ip="100.100.20.30",
        host_header="100.100.20.30:8801",
        origin_header="http://100.100.20.30:5202",
        tailscale_login="",
        tailscale_node="",
    )
    assert unverified_ts["allowed"] is False
    assert unverified_ts["reason"] == "tailscale_identity_required"

    forwarded_spoof = evaluate_tailscale_permission_route(
        peer_ip="100.100.20.30",
        host_header="100.100.20.30:8801",
        origin_header="http://100.100.20.30:5202",
        tailscale_login="riyaad@tailnet",
        tailscale_node="pixel-android",
        forwarded_headers_present=True,
    )
    assert forwarded_spoof["allowed"] is False
    assert forwarded_spoof["reason"] == "untrusted_forwarded_headers"


def test_android_authenticator_approve_once_replay_expiry_and_invariants():
    auth = AndroidApprovalAuthenticator(b"0123456789abcdef0123456789abcdef", default_ttl_seconds=120)
    created = auth.create_challenge(
        action_payload={"command": "restart_gateway", "target": "127.0.0.1:8794"},
        scope="service.restart",
        workspace_root=r"D:\NiblitAIOS",
        tailscale_node="pixel-android",
        operator_identity="riyaad@tailnet",
        now_ts=1000.0,
    )
    assert created["ok"] is True
    cid = created["challenge_id"]

    sig = auth.sign_android_response(
        challenge_id=cid,
        decision="approve_once",
        responder_node="pixel-android",
        responder_identity="riyaad@tailnet",
    )
    verified = auth.verify_and_consume_response(
        challenge_id=cid,
        decision="approve_once",
        responder_node="pixel-android",
        responder_identity="riyaad@tailnet",
        signature_hex=sig,
        now_ts=1010.0,
    )
    assert verified["ok"] is True
    assert verified["approved"] is True
    assert verified["operator_confirmed"] is True
    assert verified["backend_default"] == "paper"
    assert verified["dispatched"] is False

    replay = auth.verify_and_consume_response(
        challenge_id=cid,
        decision="approve_once",
        responder_node="pixel-android",
        responder_identity="riyaad@tailnet",
        signature_hex=sig,
        now_ts=1015.0,
    )
    assert replay["approved"] is False
    assert replay["reason"] == "challenge_already_consumed"

    expired_created = auth.create_challenge(
        action_payload={"command": "status"},
        scope="operator.command.execute",
        workspace_root=r"D:\NiblitAIOS",
        tailscale_node="pixel-android",
        operator_identity="riyaad@tailnet",
        ttl_seconds=30,
        now_ts=2000.0,
    )
    exp_id = expired_created["challenge_id"]
    exp_sig = auth.sign_android_response(
        challenge_id=exp_id,
        decision="approve_once",
        responder_node="pixel-android",
        responder_identity="riyaad@tailnet",
    )
    expired_res = auth.verify_and_consume_response(
        challenge_id=exp_id,
        decision="approve_once",
        responder_node="pixel-android",
        responder_identity="riyaad@tailnet",
        signature_hex=exp_sig,
        now_ts=2050.0,
    )
    assert expired_res["approved"] is False
    assert expired_res["reason"] == "challenge_expired"

    blocked_pos = auth.create_challenge(
        action_payload={"position_id": PROTECTED_POSITION_ID},
        scope="trading.demo.dispatch",
        workspace_root=r"D:\NiblitAIOS",
        tailscale_node="pixel-android",
        operator_identity="riyaad@tailnet",
    )
    assert blocked_pos["ok"] is False
    assert blocked_pos["reason"] == "protected_position_excluded"

    blocked_scope = auth.create_challenge(
        action_payload={"tool": "any"},
        scope="niblit.approve",
        workspace_root=r"D:\NiblitAIOS",
        tailscale_node="pixel-android",
        operator_identity="riyaad@tailnet",
    )
    assert blocked_scope["ok"] is False

    assert blocked_scope["reason"] == "scope_niblit_approve_forbidden"


def test_legacy_authenticator_challenge_binds_endpoint_and_tunnel_target():
    auth = AndroidApprovalAuthenticator(b"0123456789abcdef0123456789abcdef")
    action = build_endpoint_update_action("https://approved.trycloudflare.com")
    created = auth.create_challenge(
        action_payload=action,
        scope="mcp.endpoint.update",
        workspace_root=r"D:\NiblitAIOS",
        tailscale_node="pixel-android",
        operator_identity="riyaad@tailnet",
        endpoint_url=action["endpoint_url"],
        tunnel_target=action["tunnel_target"],
        target_digest=action["target_digest"],
        tailscale_peer={
            "login": "riyaad@tailnet", "node_id": "pixel-android",
            "node_name": "Pixel", "source": "tailscale_localapi_whois",
            "peer_ip": "100.100.20.30",
        },
        now_ts=3000.0,
    )
    assert created["ok"] is True
    cid = created["challenge_id"]
    challenge = auth._challenges[cid]
    assert challenge.endpoint_url == action["endpoint_url"]
    assert challenge.tunnel_target == "http://127.0.0.1:8795"
    signature = auth.sign_android_response(
        challenge_id=cid, decision="approve_once",
        responder_node="pixel-android", responder_identity="riyaad@tailnet",
    )
    auth._challenges[cid] = replace(
        challenge, endpoint_url="https://attacker.trycloudflare.com"
    )
    rejected = auth.verify_and_consume_response(
        challenge_id=cid, decision="approve_once",
        responder_node="pixel-android", responder_identity="riyaad@tailnet",
        signature_hex=signature, now_ts=3010.0,
    )
    assert rejected["ok"] is False
    assert rejected["reason"] == "invalid_authenticator_signature"

    invalid_target = auth.create_challenge(
        action_payload={"operation": "mcp.endpoint.update"},
        scope="mcp.endpoint.update",
        workspace_root=r"D:\NiblitAIOS",
        tailscale_node="pixel-android",
        operator_identity="riyaad@tailnet",
        endpoint_url="https://approved.trycloudflare.com",
        tunnel_target="https://public.example:8795",
        target_digest="not-a-digest",
        now_ts=4000.0,
    )
    assert invalid_target["ok"] is False
    assert invalid_target["reason"] == "endpoint_target_not_private_gemini_mcp"
