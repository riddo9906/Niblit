"""Regression tests: Core HTTP liveness and demand-driven boot workers."""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time

from fastapi.testclient import TestClient


def test_adaptive_firewall_global_stats_does_not_deadlock():
    from modules.niblit_cyber_membrane import AdaptiveFirewall

    firewall = AdaptiveFirewall()
    result = {}

    def work():
        result["stats"] = firewall.global_stats()

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(timeout=1.0)

    assert not worker.is_alive(), "AdaptiveFirewall.global_stats deadlocked on its own lock"
    assert result["stats"]["top_threats"] == []


def test_health_answers_without_booting_core_or_touching_a_backend(monkeypatch):
    import server

    def explode(*_args, **_kwargs):
        raise AssertionError("health path constructed NiblitCore")

    monkeypatch.setattr(server, "_core", None)
    monkeypatch.setattr(server, "NiblitCore", type("_ExplodingCore", (), {"__init__": explode}))

    started = time.monotonic()
    response = TestClient(server.app).get("/health")
    elapsed = time.monotonic() - started

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert elapsed < 2.0
    assert server.bound_core() is None


def test_import_and_boot_paths_do_not_autostart_ale(monkeypatch):
    import modules.autonomous_learning_engine as ale_module

    monkeypatch.setattr(ale_module, "_autonomous_engine", None)
    import server  # noqa: F401 - import must not construct or start ALE

    assert ale_module.get_autonomous_engine() is None
    assert not any(
        thread.name == "ALE-BackgroundLoop" and thread.is_alive()
        for thread in threading.enumerate()
    )


def test_core_boot_does_not_start_curriculum_teaching_by_default(monkeypatch):
    from niblit_core import NiblitCore

    monkeypatch.delenv("NIBLIT_CURRICULUM_TEACH", raising=False)

    class NullLogger:
        @contextmanager
        def context(self, _name):
            yield

    class Curriculum:
        def start_teaching(self):
            raise AssertionError("boot started curriculum research teaching")

    core = object.__new__(NiblitCore)
    core.logger = NullLogger()
    core._essential_init_failures = []
    core._essential_init_event = threading.Event()
    core._essential_ready = False
    core._optional_init_status = "pending"
    core._deferred_init_phase = "running"
    core._INIT_LAYER5_TIMEOUT_DEFAULT = 0.1
    core._push_init_progress = lambda _message: None
    core._init_vector_store = lambda: None
    core._init_ai_adapters = lambda: None
    core._init_brain_and_router = lambda: None
    core._init_learning_systems = lambda: None
    core._init_system_services = lambda: None

    def init_optional():
        core.graded_curriculum = Curriculum()

    core._init_optional_services = init_optional
    core._verify_unified_loop = lambda: None
    core._init_with_timeout = lambda fn, _name, timeout=0: (fn(), True)[1]

    NiblitCore._initialize_modules(core)

    assert core._optional_init_status == "initialized"
    assert core._essential_ready is True


def test_topic_refresh_does_nothing_while_ale_is_idle():
    from types import SimpleNamespace
    from modules.background_topic_refresh import background_topic_refresh_loop

    class NeverDTM:
        def propose_new_topics(self, **_kwargs):
            raise AssertionError("topic refresh ran while ALE was idle")

    stop_ref = threading.Event()
    worker = threading.Thread(
        target=background_topic_refresh_loop,
        kwargs=dict(dtm=NeverDTM(), ale=SimpleNamespace(running=False),
                    interval_secs=0.05, stop_event=stop_ref, initial_delay_secs=0),
        daemon=True,
    )
    worker.start()
    time.sleep(0.1)
    stop_ref.set()
    worker.join(timeout=1.0)

    assert not worker.is_alive()
