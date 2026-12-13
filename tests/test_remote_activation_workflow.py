from __future__ import annotations

import hashlib
import json

from modules.remote_activation_workflow import (
    McpEndpointApprovalWorkflow,
    build_endpoint_update_action,
)


def _digest(action):
    return hashlib.sha256(json.dumps(
        action, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


class FakeBridge:
    def __init__(self):
        self.action = None
        self.challenge_registered = None

    def create_challenge(self, **kwargs):
        self.action = dict(kwargs["action"])
        self.challenge_registered = kwargs.get("challenge_registered")
        challenge = {
            "challenge_id": "andr-endpoint-test",
            "action_digest": _digest(self.action),
            "scope": kwargs["scope"],
            "workspace_root": kwargs["workspace_root"],
            "endpoint_url": self.action["endpoint_url"],
            "tunnel_target": self.action["tunnel_target"],
            "target_digest": self.action["target_digest"],
            "operator_identity": "operator@example.com",
            "device_id": "pixel-node",
            "expires_at": 5000,
        }
        if self.challenge_registered and not self.challenge_registered(challenge):
            return {"ok": False, "reason": "challenge_registration_refused"}
        return {"ok": True, **challenge}

    def submit_response(self, **kwargs):
        action = self.action
        return {
            "ok": True,
            "approved": True,
            "challenge_id": kwargs["challenge_id"],
            "action_digest": _digest(action),
            "scope": "mcp.endpoint.update",
            "workspace_root": r"D:\NiblitAIOS",
            "operator_identity": "operator@example.com",
            "device_id": "pixel-node",
            "tailscale_peer": {"login": "operator@example.com", "node_id": "pixel-node"},
            "endpoint_url": action["endpoint_url"],
            "tunnel_target": action["tunnel_target"],
            "target_digest": action["target_digest"],
            "signer_public_key_fingerprint": "b" * 64,
            "signed_at": 4000,
            "issuer_channel": "core_operator_ui",
            "operator_confirmed": True,
            "single_use": True,
            "decision": "approve_once",
            "backend_default": "paper",
            "dispatched": False,
        }


class FakeEndpointStore:
    def __init__(self):
        self.calls = []

    def publish_verified_endpoint(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return {"ok": True, "changed": True, "backend_default": "paper", "dispatched": False}


def test_endpoint_challenge_binds_url_and_loopback_mcp_target():
    action = build_endpoint_update_action("https://niblit.trycloudflare.com")
    assert action["endpoint_url"] == "https://niblit.trycloudflare.com"
    assert action["tunnel_target"] == "http://127.0.0.1:8795"
    assert action["target_digest"] == hashlib.sha256(json.dumps(
        {"endpoint_url": action["endpoint_url"], "tunnel_target": action["tunnel_target"]},
        sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def test_approval_workflow_publishes_only_after_exact_signed_binding():
    bridge = FakeBridge()
    store = FakeEndpointStore()
    probes = []
    workflow = McpEndpointApprovalWorkflow(
        bridge=bridge, endpoint_store=store,
        probe_endpoint=lambda url: probes.append(url) or {
            "health": 200, "authorization_metadata": 200, "resource_metadata": 200,
        },
    )
    created = workflow.create_challenge(
        request=object(), endpoint_url="https://niblit.trycloudflare.com",
    )
    assert created["ok"] and created["challenge_id"] == "andr-endpoint-test"
    assert bridge.action["endpoint_url"] == created["endpoint_url"]
    assert bridge.action["tunnel_target"] == "http://127.0.0.1:8795"

    result = workflow.approve_and_publish(
        request=object(), challenge_id=created["challenge_id"],
        endpoint_url="https://niblit.trycloudflare.com",
        decision="approve", signature_der_b64="signature",
        signed_at=4000, signer_public_key_fingerprint="b" * 64,
    )
    assert result["ok"] and len(store.calls) == 1
    assert probes == ["https://niblit.trycloudflare.com"]
    args, kwargs = store.calls[0]
    assert args[0] == "https://niblit.trycloudflare.com"
    assert kwargs["approval_assertion"]["action_digest"] == _digest(bridge.action)
    assert kwargs["health_status"] == kwargs["authorization_metadata_status"] == kwargs["resource_metadata_status"] == 200


def test_endpoint_url_or_tunnel_target_mutation_fails_before_store_write():
    bridge = FakeBridge()
    store = FakeEndpointStore()
    workflow = McpEndpointApprovalWorkflow(
        bridge=bridge, endpoint_store=store,
        probe_endpoint=lambda _url: {"health": 200, "authorization_metadata": 200, "resource_metadata": 200},
    )
    created = workflow.create_challenge(
        request=object(), endpoint_url="https://niblit.trycloudflare.com",
    )
    changed = workflow.approve_and_publish(
        request=object(), challenge_id=created["challenge_id"],
        endpoint_url="https://attacker.trycloudflare.com",
        decision="approve", signature_der_b64="signature",
        signed_at=4000, signer_public_key_fingerprint="b" * 64,
    )
    assert changed["reason"] == "endpoint_approval_binding_mismatch"
    assert store.calls == []


def test_endpoint_workflow_fails_closed_without_server_side_preflight():
    bridge = FakeBridge()
    store = FakeEndpointStore()
    workflow = McpEndpointApprovalWorkflow(bridge=bridge, endpoint_store=store)
    created = workflow.create_challenge(
        request=object(), endpoint_url="https://niblit.trycloudflare.com",
    )
    result = workflow.approve_and_publish(
        request=object(), challenge_id=created["challenge_id"],
        endpoint_url="https://niblit.trycloudflare.com",
        decision="approve", signature_der_b64="signature",
        signed_at=4000, signer_public_key_fingerprint="b" * 64,
    )
    assert result["reason"] == "endpoint_preflight_provider_unavailable"
    assert store.calls == []
