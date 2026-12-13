"""Liveness and status GETs must report Core, not create it.

A health or status response that constructs the runtime is answering a
different question from the one it was asked: ``online``/``status`` would be
true by construction, and a single probe would start schedulers, providers and
background threads. These routes read the bound Core instead.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient


def _explode(*_args, **_kwargs):
    raise AssertionError("a read path constructed NiblitCore")


@pytest.fixture()
def unbound(monkeypatch):
    """No Core bound, and constructing one is a hard failure."""
    import server

    monkeypatch.setattr(server, "_core", None)
    monkeypatch.setattr(server, "NiblitCore", type("_ExplodingCore", (), {
        "__init__": _explode,
    }))
    return server


def test_ping_reports_liveness_without_booting_a_core(unbound):
    response = TestClient(unbound.app).get("/ping")

    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert unbound.bound_core() is None


def test_api_status_reports_an_unbound_core_truthfully(unbound, monkeypatch):
    monkeypatch.setattr(unbound, "_get_unified_runtime", lambda: None)

    payload = TestClient(unbound.app).get("/api/status").json()

    assert payload["online"] is False
    assert unbound.bound_core() is None


def test_bg_status_reports_telemetry_without_booting_a_core(unbound, monkeypatch):
    monkeypatch.setattr(unbound, "_get_unified_runtime", lambda: None)

    payload = TestClient(unbound.app).get("/api/bg_status").json()

    assert payload["ale"] is None
    assert unbound.bound_core() is None
