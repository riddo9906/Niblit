import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient


def test_boot_is_bounded_while_core_initializes_slowly(monkeypatch):
    import server as srv

    release = threading.Event()

    def slow_core():
        release.wait(2.0)
        return object()

    monkeypatch.setattr(srv, "_core", None)
    monkeypatch.setattr(srv, "_BOOT_CORE_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(srv, "_boot_messages", [])
    monkeypatch.setattr(srv, "get_core", slow_core)
    monkeypatch.setattr(srv, "_get_unified_runtime", lambda: None)
    client = TestClient(srv.app)
    try:
        started = time.monotonic()
        response = client.get("/api/boot")
        elapsed = time.monotonic() - started
        assert response.status_code == 200
        assert response.json()["ready"] is False
        assert elapsed < 0.5
    finally:
        release.set()


def test_boot_does_not_wait_for_slow_runtime_boot(monkeypatch):
    import server as srv

    finished = threading.Event()
    runtime = MagicMock()

    def slow_boot(core=None):
        time.sleep(0.3)
        finished.set()
        return {"ok": True}

    runtime.boot.side_effect = slow_boot
    core = SimpleNamespace()
    monkeypatch.setattr(srv, "_core", core)
    monkeypatch.setattr(srv, "_BOOT_RUNTIME_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(srv, "_BOOT_RUNTIME_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(srv, "_boot_messages", [])
    monkeypatch.setattr(srv, "get_core", lambda: core)
    monkeypatch.setattr(srv, "_get_unified_runtime", lambda: runtime)
    client = TestClient(srv.app)
    started = time.monotonic()
    response = client.get("/api/boot")
    elapsed = time.monotonic() - started
    assert response.status_code == 200
    assert response.json()["ready"] is True
    assert elapsed < 0.25
    assert finished.wait(1.0)
    assert runtime.boot.called
