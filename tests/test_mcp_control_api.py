from __future__ import annotations

import hashlib
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import control_api, workspace_selection


def _client():
    app = FastAPI()
    app.include_router(control_api.router)
    return TestClient(app)


def test_runtime_doctor_route_returns_supervisor_report(monkeypatch):
    expected = {"schema": "niblit.runtime-doctor/1", "status": "not_ready",
                "dependencies": [], "managed_services": [], "failures": ["lean_offline"]}
    monkeypatch.setattr("modules.runtime_doctor.supervisor_doctor", lambda: expected)
    response = _client().get("/control/doctor")
    assert response.status_code == 200
    assert response.json() == expected


def test_runtime_doctor_route_surfaces_unavailable_without_fake_report(monkeypatch):
    def fail():
        raise RuntimeError("supervisor unavailable")
    monkeypatch.setattr("modules.runtime_doctor.supervisor_doctor", fail)
    response = _client().get("/control/doctor")
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "runtime_doctor_unavailable"
    assert "supervisor unavailable" in response.json()["detail"]["detail"]


def test_mcp_profile_projection_is_safe_and_reports_configured_surfaces():
    response = _client().get("/control/mcp/profiles")
    assert response.status_code == 200
    payload = response.json()
    profiles = {item["profile_id"]: item for item in payload["profiles"]}
    assert profiles["gemini.collaborator"]["expected_tool_count"] == 19
    assert profiles["freebuff.engineering_operator"]["expected_tool_count"] == 27
    assert "tool_allowlist" not in profiles["gemini.collaborator"]


def test_workspace_settings_get_and_compare_and_swap_update(tmp_path, monkeypatch):
    target = tmp_path / "workspace-selection.json"
    monkeypatch.setattr(workspace_selection, "DEFAULT_SETTINGS_PATH", target)
    monkeypatch.setattr(control_api, "audit", lambda *args, **kwargs: True)
    client = _client()

    initial = client.get("/control/workspace-selection")
    assert initial.status_code == 200
    digest = initial.json()["sha256"]
    settings = initial.json()["settings"]
    settings["default_workspace"] = "architecture"

    updated = client.put("/control/workspace-selection", json={
        "settings": settings, "expected_sha256": digest, "confirm": True,
    })
    assert updated.status_code == 200
    assert updated.json()["settings"]["default_workspace"] == "architecture"
    assert target.exists()

    stale = client.put("/control/workspace-selection", json={
        "settings": settings, "expected_sha256": digest, "confirm": True,
    })
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "workspace_settings_changed"


def test_workspace_settings_mutation_requires_confirmation(tmp_path, monkeypatch):
    target = tmp_path / "workspace-selection.json"
    monkeypatch.setattr(workspace_selection, "DEFAULT_SETTINGS_PATH", target)
    client = _client()
    initial = client.get("/control/workspace-selection").json()
    response = client.put("/control/workspace-selection", json={
        "settings": initial["settings"],
        "expected_sha256": initial["sha256"],
        "confirm": False,
    })
    assert response.status_code == 400
    assert not target.exists()


def test_mcp_audit_projection_includes_trace_and_excludes_approval_ids(monkeypatch):
    from modules import external_capability_facade

    class FakeFacade:
        def recent_audit(self, limit=100):
            return [{"trace_id": "trace-123", "reason_code": "role_not_permitted",
                     "principal_id": "gemini.collaborator", "tool_name": "desktop_write_file"}]

    monkeypatch.setattr(external_capability_facade, "get_facade", lambda: FakeFacade())
    response = _client().get("/control/mcp/audit")
    assert response.status_code == 200
    event = response.json()["items"][0]
    assert event["trace_id"] == "trace-123"
    assert event["reason_code"] == "role_not_permitted"
    assert "approval_id" not in event


def test_workspace_settings_mutation_rejects_stale_digest(tmp_path, monkeypatch):
    target = tmp_path / "workspace-selection.json"
    monkeypatch.setattr(workspace_selection, "DEFAULT_SETTINGS_PATH", target)
    client = _client()
    initial = client.get("/control/workspace-selection").json()
    target.write_text(json.dumps(workspace_selection.default_settings()), encoding="utf-8")
    response = client.put("/control/workspace-selection", json={
        "settings": initial["settings"],
        "expected_sha256": "0" * 64,
        "confirm": True,
    })
    assert response.status_code == 409


def test_gateway_internal_status_is_loopback_only_and_redacted():
    import asyncio
    import json
    from starlette.requests import Request
    from modules.mcp_gateway_app import _gateway_status

    def request_from(host):
        return Request({
            "type": "http", "method": "GET", "path": "/internal/status",
            "headers": [], "query_string": b"", "scheme": "http",
            "client": (host, 43120), "server": ("127.0.0.1", 8794),
        })

    local = asyncio.run(_gateway_status(request_from("127.0.0.1")))
    assert local.status_code == 200
    payload = json.loads(local.body)
    assert payload["status"] == "ok"
    assert payload["connected_sessions"] == "not_tracked"
    assert "approval_id" not in payload and "token" not in payload

    remote = asyncio.run(_gateway_status(request_from("192.0.2.10")))
    assert remote.status_code == 403


def test_external_invoke_contract_accepts_core_bound_client_profile():
    from modules.external_api import InvokeIn

    payload = InvokeIn(
        tool="niblit_system_status", arguments={}, workspace_id="chat",
        client_profile_id="gemini.collaborator",
    )
    assert payload.client_profile_id == "gemini.collaborator"
