from __future__ import annotations

import json
from types import SimpleNamespace

from modules import runtime_doctor


def test_docker_container_report_exposes_restarts_without_secret_inspection(monkeypatch):
    output = "\n".join([
        "niblit-cloud-server-postgres-1|running|Up 15 hours (healthy)",
        "niblit-cloud-server-pgbouncer-1|restarting|Restarting (1) 39 seconds ago",
        "niblit-cloud-server-temporal-1|restarting|Restarting (1) 41 seconds ago",
        "niblit-memory-lab-qdrant-1|running|Up 15 hours (healthy)",
        "freqtrade|running|Up 15 hours",
        "niblit-r15-capability-candidate-qdrant-1|exited|Exited (255) 8 days ago",
        "unrelated-container|running|Up 1 hour",
    ])
    monkeypatch.setattr(runtime_doctor.shutil, "which", lambda name: "docker")
    seen = {}

    def fake_run(command, **kwargs):
        seen["command"] = command
        seen["kwargs"] = kwargs
        return SimpleNamespace(returncode=0, stdout=output, stderr="")

    monkeypatch.setattr(runtime_doctor.subprocess, "run", fake_run)
    report = runtime_doctor._docker_container_status()

    assert report["status"] == "available"
    containers = {item["name"]: item for item in report["containers"]}
    assert containers["niblit-cloud-server-postgres-1"]["health"] == "healthy"
    assert containers["niblit-cloud-server-pgbouncer-1"]["state"] == "restarting"
    assert containers["niblit-cloud-server-temporal-1"]["role"] == "workflow_orchestrator"
    assert "unrelated-container" not in containers
    assert "niblit-r15-capability-candidate-qdrant-1" not in containers
    assert any("pgbouncer" in warning for warning in report["warnings"])
    assert any("temporal" in warning for warning in report["warnings"])
    assert seen["command"][1:3] == ["ps", "-a"]
    assert seen["kwargs"]["timeout"] == 5
    assert "inspect" not in seen["command"]


def test_docker_container_report_is_explicit_when_cli_is_missing(monkeypatch):
    monkeypatch.setattr(runtime_doctor.shutil, "which", lambda name: None)
    report = runtime_doctor._docker_container_status()
    assert report == {
        "status": "unavailable",
        "containers": [],
        "warnings": ["docker_cli_unavailable"],
    }


def test_supervisor_doctor_adds_container_status_without_changing_process_report(monkeypatch):
    supervisor = {
        "schema": "niblit.runtime-doctor/1",
        "status": "ready",
        "managed_services": [{"service": "core", "identity_ok": True}],
        "dependencies": [],
        "failures": [],
    }
    container_report = {
        "status": "available",
        "containers": [{"name": "niblit-cloud-server-pgbouncer-1", "state": "restarting"}],
        "warnings": ["container:niblit-cloud-server-pgbouncer-1:restarting/restarting"],
    }
    monkeypatch.setattr(
        runtime_doctor, "_run_supervisor",
        lambda args: SimpleNamespace(stdout=json.dumps(supervisor)),
    )
    monkeypatch.setattr(runtime_doctor, "_docker_container_status", lambda: container_report)

    report = runtime_doctor.supervisor_doctor()

    assert report["status"] == "ready"
    assert report["managed_services"] == supervisor["managed_services"]
    assert report["containers"] == container_report["containers"]
    assert report["warnings"] == container_report["warnings"]
