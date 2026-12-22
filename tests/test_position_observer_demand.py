import threading
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient


def test_get_core_does_not_start_position_observer_without_opt_in(monkeypatch):
    import server as srv

    core = SimpleNamespace(config=SimpleNamespace(enable_optional_bootstrap=True), aios_scheduler=object())
    monkeypatch.setattr(srv, "_core", core)
    monkeypatch.delenv("NIBLIT_POSITION_OBSERVER", raising=False)
    assert srv.get_core() is core
    assert not hasattr(core, "position_intelligence")


def test_positions_endpoint_scans_on_demand_only(monkeypatch):
    import server as srv
    import modules.position_intelligence as pi
    import modules.trading_desk as td
    import modules.memory_laboratory.runtime as mr

    class FakeMonitor:
        def __init__(self, *args, **kwargs):
            self.latest = {"state": "not_observed", "positions": []}
            self.lock = threading.Lock()
            self.scans = 0

        def scan(self):
            self.scans += 1
            self.latest = {
                "state": "observed",
                "positions": [{"assessment": "ABSTAIN"}],
                "checked_at": time.time(),
                "execution_authorized": False,
            }
            return self.latest

    monkeypatch.setattr(pi, "PositionIntelligence", FakeMonitor)
    monkeypatch.setattr(td, "Desk", lambda *args, **kwargs: object())
    monkeypatch.setattr(td, "core_market_analysis", lambda obs: {})
    monkeypatch.setattr(mr, "runtime_memory", lambda: None)
    core = SimpleNamespace()
    monkeypatch.setattr(srv, "get_core", lambda: core)
    client = TestClient(srv.app)

    first = client.get("/api/trading/positions")
    assert first.status_code == 200
    assert first.json()["state"] == "observing"
    monitor = core.position_intelligence
    deadline = time.time() + 2
    while monitor.scans < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert monitor.scans == 1

    second = client.get("/api/trading/positions")
    assert second.status_code == 200
    assert second.json()["state"] == "observed"
    assert monitor.scans == 1

    refreshed = client.get("/api/trading/positions?refresh=true")
    assert refreshed.status_code == 200
    assert refreshed.json()["state"] == "observed"
    assert monitor.scans == 2
