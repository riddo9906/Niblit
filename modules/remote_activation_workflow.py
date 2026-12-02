"""Automated non-mutating readiness workflow for remote activation on D:\\NiblitAIOS."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

PROTECTED_POSITION_ID = "622748453"
PINNED_TARGETS = (
    {"service_name": "niblit-core", "port": 8801, "expected_pid": 18468},
    {"service_name": "niblit-mcp-gateway", "port": 8794, "expected_pid": 4404},
)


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
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            validator_rc = v_proc.returncode
        if Path(workflow_demo).exists():
            w_proc = subprocess.run(
                [cloud_python, "-B", workflow_demo],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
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
    }


def main() -> int:
    report = build_remote_activation_readiness_report(run_subprocesses=True)
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
