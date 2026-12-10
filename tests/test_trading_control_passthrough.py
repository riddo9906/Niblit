"""Core's governed proxy carries ``action_digest`` and ``timeframe`` through.

Cloud binds its market view to both values. These tests prove that the core
proxy returns them on the approval and forwards them on the dispatch, without
sending anything to a live service.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import control_api as control
from modules import executor_api
from modules import trading_control_api


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(control, "guard", lambda *args, **kwargs: None)
    monkeypatch.setattr(control, "audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(control, "_actor", lambda request: "operator.test")
    monkeypatch.setattr(executor_api, "require_operator_approval_auth",
                        lambda request: None)
    app = FastAPI()
    app.include_router(trading_control_api.router)
    return TestClient(app)


def _order_request() -> dict:
    return {"symbol": "EURUSDm", "side": "buy", "volume": 0.01, "price": 1.1}


def test_approval_returns_the_action_digest_and_timeframe(client, monkeypatch):
    seen: dict = {}

    def fake_issue_approval(**kwargs):
        seen.update(kwargs)
        return {"approval_id": "niblit-exec-apr-test", "binding_digest": "d" * 64}

    monkeypatch.setattr(executor_api, "issue_approval", fake_issue_approval)
    response = client.post(
        "/api/trading/governed/approval",
        json={
            "trace_id": "trace-passthrough",
            "environment": "demo",
            "executing_identity": "cloud.executor",
            "action_digest": "a" * 64,
            "timeframe": "5m",
            "order_request": _order_request(),
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["action_digest"] == "a" * 64
    assert body["timeframe"] == "5m"
    assert seen["trace_id"] == "trace-passthrough"
    assert seen["ticket_payload"]["symbol"] == "EURUSDm"


def test_dispatch_forwards_the_action_digest_and_timeframe_to_cloud(client, monkeypatch):
    captured: dict = {}

    def fake_forward(method, path, *, body=None):
        captured.update({"method": method, "path": path, "body": body})
        return {"dispatched": False, "refused": True}

    monkeypatch.setattr(trading_control_api, "_forward", fake_forward)
    response = client.post(
        "/api/trading/governed/dispatch",
        json={
            "approval_id": "niblit-exec-apr-test",
            "trace_id": "trace-passthrough",
            "environment": "demo",
            "executing_identity": "cloud.executor",
            "action_digest": "b" * 64,
            "timeframe": "15m",
            "order_request": _order_request(),
        },
    )
    assert response.status_code == 200, response.text
    assert captured["path"] == "/trading/governed/dispatch"
    assert captured["body"]["action_digest"] == "b" * 64
    assert captured["body"]["timeframe"] == "15m"
    assert captured["body"]["environment"] == "demo"
