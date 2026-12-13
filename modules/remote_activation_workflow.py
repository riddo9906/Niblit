"""Non-mutating remote activation readiness and signed MCP endpoint approval workflow."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlsplit

PROTECTED_POSITION_ID = "622748453"
PINNED_TARGETS = (
    {"service_name": "niblit-core", "port": 8801, "expected_pid": 18468},
    {"service_name": "niblit-mcp-gateway", "port": 8794, "expected_pid": 4404},
)
DEFAULT_TUNNEL_TARGET = "http://127.0.0.1:8795"
ENDPOINT_APPROVAL_SCOPE = "mcp.endpoint.update"
WORKSPACE_ROOT = r"D:\NiblitAIOS"


def _canonical_digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_endpoint_update_action(
    endpoint_url: str,
    tunnel_target: str = DEFAULT_TUNNEL_TARGET,
    *,
    allowed_hosts: set[str] | None = None,
) -> dict[str, str]:
    """Build the exact digest-bound public-origin -> loopback-target change."""
    parsed = urlsplit(str(endpoint_url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    exact = {str(item).lower().rstrip(".") for item in (allowed_hosts or set())}
    suffix_ok = host.endswith(".trycloudflare.com") and host != "trycloudflare.com"
    if (
        parsed.scheme.lower() != "https" or not host or parsed.username or parsed.password
        or parsed.port not in (None, 443) or parsed.path not in ("", "/")
        or parsed.query or parsed.fragment or (host not in exact and not suffix_ok)
    ):
        raise ValueError("endpoint_url_not_an_allowlisted_https_origin")
    target = urlsplit(str(tunnel_target or "").strip())
    if (
        target.scheme.lower() != "http" or target.hostname not in {"127.0.0.1", "localhost", "::1"}
        or target.port != 8795 or target.username or target.password
        or target.path not in ("", "/") or target.query or target.fragment
    ):
        raise ValueError("tunnel_target_must_be_loopback_gemini_mcp_8795")
    normalized_url = f"https://{host}"
    normalized_target = DEFAULT_TUNNEL_TARGET
    target_digest = _canonical_digest({
        "endpoint_url": normalized_url,
        "tunnel_target": normalized_target,
    })
    return {
        "operation": "mcp.endpoint.update",
        "endpoint_url": normalized_url,
        "tunnel_target": normalized_target,
        "target_digest": target_digest,
    }


class McpEndpointApprovalWorkflow:
    """Core-only coordinator: verify Android signature before publishing endpoint state."""

    def __init__(
        self,
        *,
        bridge: Any,
        endpoint_store: Any,
        allowed_hosts: set[str] | None = None,
        workspace_root: str = WORKSPACE_ROOT,
        probe_endpoint: Callable[[str], Mapping[str, int]] | None = None,
        config_update: Callable[[str, str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    ) -> None:
        self.bridge = bridge
        self.endpoint_store = endpoint_store
        self.allowed_hosts = set(allowed_hosts or ())
        self.workspace_root = str(workspace_root)
        self.probe_endpoint = probe_endpoint
        self.config_update = config_update

    def create_challenge(
        self,
        *,
        request: Any,
        endpoint_url: str,
        tunnel_target: str = DEFAULT_TUNNEL_TARGET,
        challenge_registered: Callable[[Mapping[str, Any]], bool] | None = None,
    ) -> dict[str, Any]:
        action = build_endpoint_update_action(
            endpoint_url, tunnel_target, allowed_hosts=self.allowed_hosts
        )
        result = self.bridge.create_challenge(
            request=request,
            action=action,
            scope=ENDPOINT_APPROVAL_SCOPE,
            workspace_root=self.workspace_root,
            challenge_registered=challenge_registered,
            endpoint_url=action["endpoint_url"],
            tunnel_target=action["tunnel_target"],
            target_digest=action["target_digest"],
        )
        if not result.get("ok"):
            return {
                "ok": False,
                "reason": result.get("reason", "endpoint_approval_challenge_failed"),
                "backend_default": "paper",
                "dispatched": False,
            }
        return {
            "ok": True,
            "challenge_id": result["challenge_id"],
            "expires_at": result["expires_at"],
            "endpoint_url": action["endpoint_url"],
            "tunnel_target": action["tunnel_target"],
            "target_digest": action["target_digest"],
            "backend_default": "paper",
            "dispatched": False,
        }

    def approve_and_publish(
        self,
        *,
        request: Any,
        challenge_id: str,
        endpoint_url: str,
        tunnel_target: str = DEFAULT_TUNNEL_TARGET,
        decision: str,
        signature_der_b64: str,
        signed_at: int,
        signer_public_key_fingerprint: str,
    ) -> dict[str, Any]:
        action = build_endpoint_update_action(
            endpoint_url, tunnel_target, allowed_hosts=self.allowed_hosts
        )
        verified = self.bridge.submit_response(
            request=request,
            challenge_id=challenge_id,
            decision=decision,
            signature_der_b64=signature_der_b64,
            signed_at=signed_at,
            signer_public_key_fingerprint=signer_public_key_fingerprint,
        )
        if not verified.get("ok") or not verified.get("approved"):
            return {
                "ok": False,
                "reason": verified.get("reason", "endpoint_operator_denied"),
                "backend_default": "paper",
                "dispatched": False,
            }
        if (
            verified.get("scope") != ENDPOINT_APPROVAL_SCOPE
            or verified.get("workspace_root") != self.workspace_root
            or verified.get("action_digest") != _canonical_digest(action)
            or verified.get("endpoint_url") != action["endpoint_url"]
            or verified.get("tunnel_target") != action["tunnel_target"]
            or verified.get("target_digest") != action["target_digest"]
            or verified.get("decision") != "approve_once"
            or verified.get("operator_confirmed") is not True
            or verified.get("issuer_channel") != "core_operator_ui"
            or verified.get("single_use") is not True
            or verified.get("dispatched") is not False
        ):
            return {
                "ok": False,
                "reason": "endpoint_approval_binding_mismatch",
                "backend_default": "paper",
                "dispatched": False,
            }
        if self.probe_endpoint is None:
            return {"ok": False, "reason": "endpoint_preflight_provider_unavailable",
                    "backend_default": "paper", "dispatched": False}
        try:
            statuses = dict(self.probe_endpoint(action["endpoint_url"]))
        except Exception:
            return {"ok": False, "reason": "endpoint_preflight_failed",
                    "backend_default": "paper", "dispatched": False}
        published = self.endpoint_store.publish_verified_endpoint(
            action["endpoint_url"],
            health_status=int(statuses.get("health", 0)),
            authorization_metadata_status=int(statuses.get("authorization_metadata", 0)),
            resource_metadata_status=int(statuses.get("resource_metadata", 0)),
            allowed_hosts=self.allowed_hosts,
            tunnel_target=action["tunnel_target"],
            approval_assertion=verified,
        )
        if not published.get("ok"):
            return published
        if self.config_update is not None:
            try:
                sync = dict(self.config_update(
                    action["endpoint_url"], action["tunnel_target"], verified
                ))
            except Exception:
                sync = {"ok": False, "reason": "workspace_config_sync_failed", "changed": False}
            published["workspace_config_sync"] = sync
            if not sync.get("ok"):
                published["state"] = "endpoint_published_workspace_config_sync_pending"
                published["backend_default"] = "paper"
                published["dispatched"] = False
        return published


def build_remote_activation_readiness_report(
    *,
    cloud_python: str = r"D:\NiblitAIOS\repositories\niblit-cloud-server\venv\Scripts\python.exe",
    tunnel_validator: str = r"D:\NiblitAIOS\repositories\niblit-cloud-server\scripts\validate_named_tunnel_config.py",
    tunnel_config: str = r"D:\NiblitAIOS\integrations\freebuff\docs\cloudflared.named-tunnel.example.yml",
    workflow_demo: str = r"D:\NiblitAIOS\repositories\niblit-cloud-server\scripts\demo_governed_endpoint_workflow.py",
    restart_plan_path: str = r"D:\NiblitAIOS\integrations\freebuff\docs\core-gateway-restart-plan.review.json",
    public_url_path: str = r"D:\NiblitAIOS\data\gemini-mcp\public-url.txt",
    run_subprocesses: bool = True,
) -> dict[str, Any]:
    plan_file = Path(restart_plan_path)
    plan_data = json.loads(plan_file.read_text(encoding="utf-8")) if plan_file.exists() else {}
    public_url = Path(public_url_path).read_text(encoding="utf-8").strip() if Path(public_url_path).exists() else ""

    validator_rc: int | None = None
    workflow_rc: int | None = None
    if run_subprocesses and Path(cloud_python).exists():
        if Path(tunnel_validator).exists() and Path(tunnel_config).exists():
            v_proc = subprocess.run(
                [cloud_python, "-B", tunnel_validator, tunnel_config],
                capture_output=True, text=True, timeout=30, check=False,
            )
            validator_rc = v_proc.returncode
        if Path(workflow_demo).exists():
            w_proc = subprocess.run(
                [cloud_python, "-B", workflow_demo],
                capture_output=True, text=True, timeout=30, check=False,
            )
            workflow_rc = w_proc.returncode

    token_present = bool(os.environ.get("NIBLIT_EXTERNAL_TOKEN", "").strip())
    return {
        "ok": True,
        "execution_authorized": False,
        "restart_allowed": False,
        "auto_restart": False,
        "backend_default": "paper",
        "dispatched": False,
        "excluded_position_id": PROTECTED_POSITION_ID,
        "pinned_targets": list(PINNED_TARGETS),
        "restart_plan_status": plan_data.get("plan_status", "missing"),
        "active_public_url": public_url,
        "external_token_present": token_present,
        "oauth_handshake_status": "oauth_handshake_pending_until_authenticated_session",
        "validator_exit_code": validator_rc,
        "workflow_demo_exit_code": workflow_rc,
        "endpoint_approval_required": True,
        "endpoint_url_signature_bound": True,
        "tunnel_target_signature_bound": True,
        "challenge_state_store": r"D:\NiblitAIOS\data\remote-operator\approval-challenges.sqlite3",
        "tailscale_identity_provider": "server_side_localapi_whois",
    }


def main() -> int:
    report = build_remote_activation_readiness_report(run_subprocesses=True)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
