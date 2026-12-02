"""Control API: authentication boundary, model identity and honest refusals."""

from __future__ import annotations

import json
import struct

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import control_api


def _fake_gguf(path):
    # Minimal header: magic, version, zero tensors, zero metadata pairs.
    path.write_bytes(b"GGUF" + struct.pack("<I", 3) + struct.pack("<Q", 0) + struct.pack("<Q", 0))


@pytest.fixture()
def client(tmp_path, monkeypatch):
    models = tmp_path / "models"
    models.mkdir()
    _fake_gguf(models / "Qwen3-4B-Q4_K_M.gguf")
    monkeypatch.setenv("NIBLIT_MODEL_DIRS", str(models))
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv(control_api.TOKEN_ENV, raising=False)
    monkeypatch.delenv(control_api.READ_ONLY_ENV, raising=False)
    app = FastAPI()
    app.include_router(control_api.router)
    return TestClient(app, base_url="http://127.0.0.1:5000")


def test_models_are_discovered_from_disk_with_identity(client):
    response = client.get("/control/models")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["models"]) == 1
    model = payload["models"][0]
    assert model["model_id"] == "qwen3-4b-q4-k-m"
    assert model["quantisation"] == "Q4_K_M"
    assert model["exists"] is True
    assert model["size_bytes"] > 0
    # The digest is only claimed once it has actually been computed.
    assert model["sha256"] is None


def test_verify_action_computes_a_real_digest(client):
    response = client.post("/control/models/qwen3-4b-q4-k-m/verify")
    assert response.status_code == 200
    digest = response.json()["sha256"]
    assert len(digest) == 64
    inventory = client.get("/control/models").json()
    assert inventory["models"][0]["sha256"] == digest


def test_model_load_is_refused_and_names_the_owner(client):
    response = client.post("/control/models/qwen3-4b-q4-k-m/load")
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "model_lifecycle_owned_by_cloud"
    assert detail["owner"] == "niblit-cloud"


def test_role_assignment_resolves_against_a_real_model(client):
    response = client.put("/control/roles/reasoning", json={"model_id": "qwen3-4b-q4-k-m"})
    assert response.status_code == 200
    assert response.json()["resolved"] is True
    route = client.get("/control/route/reasoning").json()
    assert route["model_id"] == "qwen3-4b-q4-k-m"


def test_unknown_model_is_rejected(client):
    assert client.put("/control/roles/reasoning", json={"model_id": "nope"}).status_code == 404


def test_architecture_verification_records_counts(client):
    response = client.post("/control/architecture/verify")
    assert response.status_code == 200
    payload = response.json()
    assert payload["counts"]["implemented"] > 0
    assert payload["total"] == sum(payload["counts"].values())
    overview = client.get("/control/architecture").json()
    assert overview["last_verification"]["verified"] is True


def test_mutations_are_refused_in_read_only_mode(client, monkeypatch):
    monkeypatch.setenv(control_api.READ_ONLY_ENV, "1")
    response = client.post("/control/models/discover", json={"verify_hashes": False})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "control_read_only"
    # Reads still work.
    assert client.get("/control/models").status_code == 200


def test_token_authentication_is_enforced(client, monkeypatch):
    monkeypatch.setenv(control_api.TOKEN_ENV, "s" * 40)
    assert client.get("/control/models").status_code == 401
    authorised = client.get("/control/models",
                            headers={"Authorization": "Bearer " + "s" * 40})
    assert authorised.status_code == 200


def test_foreign_origin_is_refused(client):
    response = client.get("/control/models", headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "origin_refused"


def test_audit_records_the_operation_and_its_outcome(client):
    client.post("/control/models/discover", json={"verify_hashes": False})
    entries = client.get("/control/audit?limit=10").json()["entries"]
    assert entries
    assert entries[0]["action"] == "models.discover"
    assert entries[0]["outcome"] == "ok"


def test_services_report_probe_results_not_assumed_health(client):
    payload = client.get("/control/services").json()
    ids = {service["service_id"] for service in payload["services"]}
    assert ids == {"niblit-core", "niblit-lean-analysis", "niblit-cloud"}
    core = next(service for service in payload["services"]
                if service["service_id"] == "niblit-core")
    assert core["state"] == "ready"
    # Lean/Cloud are not running in this test process; they must not look healthy.
    lean = next(service for service in payload["services"]
                if service["service_id"] == "niblit-lean-analysis")
    assert lean["state"] in {"offline", "unavailable", "degraded"}


def test_capabilities_report_observed_health(client):
    payload = client.get("/control/capabilities").json()
    identifiers = {item["capability_id"] for item in payload["capabilities"]}
    assert "quant.lean_analysis" in identifiers
    lean = next(item for item in payload["capabilities"]
                if item["capability_id"] == "quant.lean_analysis")
    assert lean["health"] in {"healthy", "unavailable", "degraded"}
    assert lean["available"] is (lean["health"] == "healthy")


def test_toggle_is_persisted(client):
    response = client.post("/control/capabilities/quant.lean_analysis/toggle",
                           json={"enabled": False})
    assert response.status_code == 200
    assert response.json()["enabled"] is False
    again = client.get("/control/capabilities").json()
    assert next(item for item in again["capabilities"]
                if item["capability_id"] == "quant.lean_analysis")["enabled"] is False


# ── control-plane router inventory ───────────────────────────────────────────
# The Desktop boot screen asks which control-plane routers are mounted. The
# answer must be derived from the application in front of the request, so these
# tests prove the inventory reports *missing* when a router is absent and
# *mounted* only once it is actually included.


def _plane_app(*routers, with_control_surface: bool = False):
    from modules.control_api import control_plane_router

    app = FastAPI()
    app.include_router(control_plane_router)
    if with_control_surface:
        app.include_router(control_api.router)
    for extra in routers:
        app.include_router(extra)
    return TestClient(app)


def test_router_inventory_reports_missing_routers_honestly(monkeypatch):
    monkeypatch.delenv(control_api.TOKEN_ENV, raising=False)
    with _plane_app() as client:
        payload = client.get("/api/control-plane/routers").json()

    assert payload["contract"] == control_api.CONTRACT
    assert payload["route_total"] >= 1
    # Nothing but the plane router is mounted, so every declared surface that
    # has no routes of its own must be reported missing, not assumed healthy.
    assert payload["routers"]["market"] == "missing"
    assert payload["detail"]["market"]["routes"] == 0


def test_router_inventory_flips_to_mounted_when_included(monkeypatch):
    from fastapi import APIRouter

    monkeypatch.delenv(control_api.TOKEN_ENV, raising=False)
    market = APIRouter(prefix="/market")
    market.add_api_route("/overview", lambda: {"ok": True}, methods=["GET"])
    with _plane_app(market) as client:
        payload = client.get("/api/control-plane/routers").json()

    assert payload["routers"]["market"] == "mounted"
    assert payload["detail"]["market"]["routes"] == 1


def test_router_inventory_on_control_surface_matches(monkeypatch):
    monkeypatch.delenv(control_api.TOKEN_ENV, raising=False)
    with _plane_app(with_control_surface=True) as client:
        plane = client.get("/api/control-plane/routers").json()
        control = client.get("/control/routers").json()

    assert plane["routers"] == control["routers"]

def test_desktop_approval_queue_exposes_metadata_without_bearer_ids(client, monkeypatch):
    from modules import approval_authority

    monkeypatch.setattr(approval_authority, "pending_approvals", lambda limit=100: [{
        "principal_id": "human.operator",
        "tool_name": "desktop_write_file",
        "workspace_root": r"D:\\NiblitAIOS\\repositories\\Niblit",
        "action_digest": "a" * 64,
        "created_at": 100.0,
        "expires_at": 700.0,
        "status": "pending",
    }])
    response = client.get("/control/mcp/desktop-approvals")
    assert response.status_code == 200
    payload = response.json()
    assert payload["authority"] == "core.modules.approval_authority"
    assert payload["approval_ids_exposed"] is False
    assert payload["count"] == 1
    assert "approval_id" not in payload["items"][0]
    assert payload["items"][0]["action_digest"] == "a" * 64
