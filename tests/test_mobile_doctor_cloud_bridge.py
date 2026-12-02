"""Authenticated mobile doctor and native Cloud bridge contract tests."""
from fastapi.testclient import TestClient
from fastapi import HTTPException

from modules import mobile_runtime_service as mobile

client = TestClient(mobile.app)
ADMIN = {"name": "operator", "role": "admin", "account_id": "test-account", "tier": "community"}
VIEWER = {"name": "observer", "role": "viewer", "account_id": "test-account", "tier": "community"}


def auth(monkeypatch):
    def session(value):
        if value == "Bearer admin-test":
            return ADMIN
        if value == "Bearer viewer-test":
            return VIEWER
        raise HTTPException(401, "Sign in required")
    monkeypatch.setattr(mobile, "portal_session", session)


def test_doctor_is_authenticated_and_viewer_read_only(monkeypatch):
    auth(monkeypatch)
    report = {"schema": "niblit.system-doctor/1", "status": "ready", "dependencies": []}
    monkeypatch.setattr(mobile, "system_doctor", lambda: report)
    assert client.get("/mobile/doctor").status_code == 401
    response = client.get("/mobile/doctor", headers={"Authorization": "Bearer viewer-test"})
    assert response.status_code == 200
    assert response.json() == report


def test_doctor_repair_requires_admin_and_is_explicitly_no_restart(monkeypatch):
    auth(monkeypatch)
    cloud = {"service": "cloud", "identity_ok": True, "listener_pid": 18460}
    monkeypatch.setattr(mobile, "reconcile_cloud_identity", lambda: {
        "action": "reconcile-cloud-identity", "restarted": False, "cloud": cloud,
    })
    monkeypatch.setattr(mobile, "system_doctor", lambda: {"status": "ready"})
    body = {"action": "reconcile-cloud-identity"}
    assert client.post("/mobile/doctor/repair", headers={"Authorization": "Bearer viewer-test"}, json=body).status_code == 403
    response = client.post("/mobile/doctor/repair", headers={"Authorization": "Bearer admin-test"}, json=body)
    assert response.status_code == 200
    assert response.json()["restarted"] is False
    assert response.json()["cloud"]["identity_ok"] is True


def test_mobile_chat_uses_only_loaded_desktop_cloud_models_and_returns_manifest(monkeypatch):
    auth(monkeypatch)
    calls = []
    def cloud(path, body=None):
        if path == "/v1/models/detail":
            return {"models": [
                {"id": "qwen2.5-0.5b", "loaded": True},
                {"id": "qwen2.5-coder-3b", "loaded": False},
            ], "providers": {"openai": False, "anthropic": False}}
        if path == "/v1/chat/completions":
            calls.append(body)
            return {
                "model": "qwen2.5-0.5b",
                "choices": [{"message": {"role": "assistant", "content": "Hello from desktop Cloud"}}],
                "niblit_model": {
                    "model_manifest": {"manifest_id": "sha256:test-manifest"},
                    "runtime_descriptor": {"engine": {"backend": "llama_server"}},
                },
            }
        raise AssertionError(path)
    monkeypatch.setattr(mobile, "cloud_json", cloud)
    response = client.post("/mobile/chat", headers={"Authorization": "Bearer viewer-test"}, json={
        "model": "qwen2.5-0.5b",
        "messages": [{"role": "user", "content": "Hello"}],
        "max_tokens": 128,
    })
    assert response.status_code == 200
    data = response.json()
    assert data["choices"][0]["message"]["content"] == "Hello from desktop Cloud"
    assert data["niblit_model"]["manifest_id"] == "sha256:test-manifest"
    assert data["niblit_model"]["runtime_profile"] == "native-windows-vulkan"
    assert calls[0]["model"] == "qwen2.5-0.5b"
    assert calls[0]["stream"] is False


def test_mobile_chat_refuses_unloaded_or_unapproved_models(monkeypatch):
    auth(monkeypatch)
    monkeypatch.setattr(mobile, "cloud_json", lambda path, body=None: {
        "models": [{"id": "qwen2.5-coder-3b", "loaded": False}]
    })
    headers = {"Authorization": "Bearer viewer-test"}
    unloaded = client.post("/mobile/chat", headers=headers, json={
        "model": "qwen2.5-coder-3b", "messages": [{"role": "user", "content": "Hi"}]
    })
    assert unloaded.status_code == 409
    unapproved = client.post("/mobile/chat", headers=headers, json={
        "model": "qwen2.5-coder-14b", "messages": [{"role": "user", "content": "Hi"}]
    })
    assert unapproved.status_code == 400
