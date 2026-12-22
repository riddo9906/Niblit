from types import SimpleNamespace

from fastapi.testclient import TestClient


def _control(tmp_path):
    from modules.permission_manager import PermissionManager
    from test_memory_laboratory_gateway import Backend, gateway

    g = gateway(tmp_path, Backend())
    pm = PermissionManager()
    pm.path = str(tmp_path / "permissions.json")
    pm.perms = {"command.operator.autonomous_learn_start": False, "trading.execute": False}
    (tmp_path / "permissions.json").write_text('{"command.operator.autonomous_learn_start": false, "trading.execute": false}')
    return pm, g


def test_learning_proposals_accept_core_port_with_configured_ui_origin(tmp_path, monkeypatch):
    import server

    pm, g = _control(tmp_path)
    monkeypatch.setattr(server, "_learning_control", (pm, g, "core-a", "operator-session-nonce"))
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(autonomous_engine=None))
    monkeypatch.setenv("NIBLIT_UI_ORIGINS", "http://localhost:5173,http://127.0.0.1:5173")
    client = TestClient(server.app, base_url="http://127.0.0.1:8801")
    response = client.get("/api/learning/proposals", headers={"Origin": "http://localhost:5173"})
    assert response.status_code == 200
    assert "requests" in response.json()


def test_learning_proposals_still_refuse_foreign_origin_and_host(tmp_path, monkeypatch):
    import server

    pm, g = _control(tmp_path)
    monkeypatch.setattr(server, "_learning_control", (pm, g, "core-a", "operator-session-nonce"))
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(autonomous_engine=None))
    monkeypatch.setenv("NIBLIT_UI_ORIGINS", "http://localhost:5173")
    local = TestClient(server.app, base_url="http://127.0.0.1:8801")
    assert local.get("/api/learning/proposals",
                     headers={"Origin": "https://untrusted.invalid"}).status_code == 403
    remote = TestClient(server.app, base_url="http://evil.example")
    assert remote.get("/api/learning/proposals",
                      headers={"Origin": "http://localhost:5173"}).status_code in {403, 421}
