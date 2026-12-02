"""Read-only Niblit system doctor and narrowly scoped runtime repair actions.

The PowerShell supervisor remains the source of truth for managed-process
ownership and dependency order. This module exposes its structured report to
the authenticated mobile gateway and adds sanitized Cloud/Core observations.
No arbitrary command, path, process ID, or service name is accepted from clients.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
SUPERVISOR = ROOT / "scripts" / "niblit-runtime.ps1"
CLOUD_URL = os.getenv("NIBLIT_CLOUD_SERVER_URL", "http://127.0.0.1:8791").rstrip("/")
CORE_URL = f"http://127.0.0.1:{os.getenv('NIBLIT_API_PORT', '8801')}"


def _powershell() -> str:
    executable = shutil.which("powershell.exe") or shutil.which("powershell")
    if not executable:
        raise RuntimeError("Windows PowerShell is unavailable")
    return executable


def _run_supervisor(arguments: list[str], timeout: int = 45) -> subprocess.CompletedProcess[str]:
    if not SUPERVISOR.is_file():
        raise RuntimeError("The authoritative runtime supervisor is unavailable")
    command = [
        _powershell(), "-NoLogo", "-NoProfile", "-NonInteractive",
        "-ExecutionPolicy", "Bypass", "-File", str(SUPERVISOR), *arguments,
    ]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        command,
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=flags,
    )


def supervisor_doctor() -> dict[str, Any]:
    """Return the dependency graph and process-identity report as JSON."""
    result = _run_supervisor(["doctor", "all", "-JsonOutput"])
    try:
        report = json.loads(result.stdout.strip())
    except (json.JSONDecodeError, TypeError) as exc:
        raise RuntimeError("The runtime supervisor did not return a valid structured report") from exc
    if not isinstance(report, dict) or report.get("schema") != "niblit.runtime-doctor/1":
        raise RuntimeError("The runtime supervisor returned an unsupported report schema")
    return report


def reconcile_cloud_identity() -> dict[str, Any]:
    """Verify Cloud ownership first; only invoke the supervisor repair when needed."""
    report = supervisor_doctor()
    cloud = next(
        (item for item in report.get("managed_services", []) if item.get("service") == "cloud"),
        None,
    )
    if cloud is None:
        raise RuntimeError("Cloud managed-service identity is absent from the supervisor report")
    if cloud.get("identity_ok"):
        return {
            "action": "reconcile-cloud-identity",
            "restarted": False,
            "reconciled": False,
            "reason": "already_verified",
            "cloud": cloud,
            "doctor": report,
        }

    result = _run_supervisor(["repair", "cloud"], timeout=60)
    if "[repair] reconciled verified cloud listener PID" not in result.stdout:
        raise RuntimeError("Cloud identity reconciliation was not confirmed by the supervisor")
    report = supervisor_doctor()
    cloud = next(
        (item for item in report.get("managed_services", []) if item.get("service") == "cloud"),
        None,
    )
    if not cloud or not cloud.get("identity_ok"):
        raise RuntimeError("Cloud process identity did not verify after reconciliation")
    return {
        "action": "reconcile-cloud-identity",
        "restarted": False,
        "reconciled": True,
        "reason": "supervisor_repair_verified",
        "cloud": cloud,
        "doctor": report,
    }


def _get_json(client: httpx.Client, url: str) -> dict[str, Any] | None:
    try:
        response = client.get(url)
        response.raise_for_status()
        data = response.json()
        return data if isinstance(data, dict) else None
    except (httpx.HTTPError, ValueError):
        return None


def system_doctor() -> dict[str, Any]:
    """Aggregate supervisor, Cloud model-registry, and Core runtime evidence."""
    supervisor = supervisor_doctor()
    with httpx.Client(timeout=5.0, trust_env=False, follow_redirects=False) as client:
        cloud_health = _get_json(client, f"{CLOUD_URL}/health")
        cloud_detail = _get_json(client, f"{CLOUD_URL}/v1/models/detail")
        core_health = _get_json(client, f"{CORE_URL}/health")
        core_runtime = _get_json(client, f"{CORE_URL}/api/runtime/state")

    model_rows = []
    providers: dict[str, bool] = {}
    if cloud_detail:
        provider_data = cloud_detail.get("providers")
        if isinstance(provider_data, dict):
            providers = {str(key): bool(value) for key, value in provider_data.items()}
        for item in cloud_detail.get("models", []) if isinstance(cloud_detail.get("models"), list) else []:
            if isinstance(item, dict) and isinstance(item.get("id"), str):
                model_rows.append({
                    "id": item["id"],
                    "loaded": bool(item.get("loaded")),
                    "object": "model",
                })

    runtime_summary: dict[str, Any] = {"available": core_runtime is not None}
    if core_runtime:
        for key in ("runtime_state", "service_count", "module_count", "thread_count", "queue_depth", "failed_module_count", "warning_count"):
            if key in core_runtime:
                runtime_summary[key] = core_runtime[key]
        if "status" in core_runtime:
            runtime_summary["status"] = core_runtime["status"]

    failures = list(supervisor.get("failures", []))
    if not cloud_health or cloud_health.get("status") != "ready":
        failures.append("cloud(inference_not_ready)")
    if not core_health or core_health.get("status") != "ok":
        failures.append("core(api_not_ready)")
    status = "ready" if not failures else "not_ready"
    return {
        "schema": "niblit.system-doctor/1",
        "status": status,
        "config_revision": supervisor.get("config_revision"),
        "observed_at": supervisor.get("observed_at"),
        "dependency_order": supervisor.get("dependency_order", []),
        "dependencies": supervisor.get("dependencies", []),
        "managed_services": supervisor.get("managed_services", []),
        "failures": list(dict.fromkeys(failures)),
        "inference": {
            "status": "ready" if cloud_health and cloud_health.get("status") == "ready" else "unavailable",
            "default_model": cloud_health.get("default_model") if cloud_health else None,
            "models": model_rows,
            "providers": providers,
        },
        "core_runtime": runtime_summary,
        "safe_repairs": ["reconcile-cloud-identity"] if any("cloud(identity:" in str(x) for x in failures) else [],
    }
