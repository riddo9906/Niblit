"""Market Desk paper-loop proxy routes: validation, desk token and forwarding."""

from __future__ import annotations

import json

from fastapi.testclient import TestClient

from modules import trading_desk


def _client(tmp_path, monkeypatch):
    cfg = tmp_path / "cfg.json"
    cfg.write_text(json.dumps({
        "dry_run": True,
        "exchange": {"name": "binance"},
        "trading_mode": "spot",
        "strategy": "SampleStrategy",
        "api_server": {"username": "u", "password": "p"},
    }), encoding="utf-8")
    monkeypatch.setenv("NIBLIT_MT5_LIVE_ENABLED", "0")
    monkeypatch.delenv("NIBLIT_MT5_LIVE_KILL_SWITCH", raising=False)
    monkeypatch.delenv("NIBLIT_VPS_GATEWAY_PROFILE", raising=False)
    monkeypatch.delenv("NIBLIT_DESKTOP_OBSERVATION_ONLY", raising=False)
    desk = trading_desk.Desk(root=tmp_path / "root", config_path=cfg,
                             api_base="http://127.0.0.1:8080/api/v1/")
    app = trading_desk.create_app(desk=desk)
    return TestClient(app, base_url="http://127.0.0.1:8767")


def _token(client):
    html = client.get("/").text
    marker = 'name="desk-token" content="'
    start = html.index(marker) + len(marker)
    return html[start:html.index('"', start)]


def test_desk_serves_paper_panel_and_script(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    html = client.get("/").text
    assert 'id="paper-loop"' in html
    assert "/paper.js" in html
    assert client.get("/paper.js").status_code == 200


def test_paper_proxy_forwards_allowed_actions(tmp_path, monkeypatch):
    calls = []

    async def fake(method, tail, *, params=None, body=None):
        calls.append({"method": method, "tail": tail, "params": params, "body": body})
        if tail == "runs":
            return {"runs": [], "ledger": {"ok": True, "entries": 0, "head": None, "broken_at": None}}
        if tail == "quote":
            return {"symbol": "EURUSDm", "bid": 1.0681, "ask": 1.0682, "source": "test"}
        return {"run_id": "paper-test", "status": "open"}

    monkeypatch.setattr(trading_desk, "_paper_core_request", fake)
    client = _client(tmp_path, monkeypatch)
    headers = {"origin": "http://127.0.0.1:8767", "x-desk-token": _token(client)}

    runs = client.get("/api/paper/runs?limit=5")
    assert runs.status_code == 200
    assert runs.json()["ledger"]["ok"] is True
    assert client.get("/api/paper/quote").json()["symbol"] == "EURUSDm"

    body = {"symbol": "EURUSDm", "side": "long", "volume": 0.02,
            "stop_loss": 1.06318, "take_profit": 1.07818,
            "idempotency_key": "desk-open-key-0001"}
    opened = client.post("/api/paper/open", json=body, headers=headers)
    assert opened.status_code == 200
    assert opened.json()["run_id"] == "paper-test"
    closed = client.post("/api/paper/positions/pos-54e5561e9bd2/close",
                         json={"idempotency_key": "desk-close-key-0001"}, headers=headers)
    assert closed.status_code == 200

    assert calls[0] == {"method": "GET", "tail": "runs", "params": {"limit": "5"}, "body": None}
    assert calls[1] == {"method": "GET", "tail": "quote", "params": {}, "body": None}
    assert calls[2] == {"method": "POST", "tail": "open", "params": None, "body": body}
    assert calls[3]["tail"] == "positions/pos-54e5561e9bd2/close"
    assert calls[3]["body"] == {"idempotency_key": "desk-close-key-0001"}


def test_paper_proxy_refuses_unknown_actions_and_requires_desk_token(tmp_path, monkeypatch):
    async def fake(method, tail, *, params=None, body=None):
        raise AssertionError("must not reach Core")

    monkeypatch.setattr(trading_desk, "_paper_core_request", fake)
    client = _client(tmp_path, monkeypatch)
    headers = {"origin": "http://127.0.0.1:8767", "x-desk-token": _token(client)}

    assert client.get("/api/paper/delete").status_code == 404
    assert client.post("/api/paper/open", json={}).status_code == 403
    assert client.post("/api/paper/open", json=[1, 2], headers=headers).status_code == 422
    assert client.post("/api/paper/positions/not-valid!/close", json={},
                       headers=headers).status_code == 404
    assert client.post("/api/paper/positions/pos-1/unknown", json={},
                       headers=headers).status_code == 404


def test_paper_proxy_forwards_demo_execute_and_executions(tmp_path, monkeypatch):
    calls = []

    async def fake(method, tail, *, params=None, body=None):
        calls.append({"method": method, "tail": tail, "params": params, "body": body})
        if tail == "demo-executions":
            return {"executions": [], "ledger": {"ok": True, "entries": 0, "head": None, "broken_at": None}}
        return {"execution_id": "demo-test", "status": "dispatched", "duplicate": False}

    monkeypatch.setattr(trading_desk, "_paper_core_request", fake)
    client = _client(tmp_path, monkeypatch)
    headers = {"origin": "http://127.0.0.1:8767", "x-desk-token": _token(client)}
    html = client.get("/").text
    assert 'id="paper-demo-execute"' in html
    assert "paper-demo-executions" in html
    script = client.get("/paper.js").text
    assert "/api/paper/demo-execute" in script
    assert "/api/paper/demo-executions" in script

    listed = client.get("/api/paper/demo-executions?limit=5")
    assert listed.status_code == 200
    assert listed.json()["ledger"]["ok"] is True
    body = {"position_id": "pos-54e5561e9bd2", "idempotency_key": "desk-demo-key-0001"}
    executed = client.post("/api/paper/demo-execute", json=body, headers=headers)
    assert executed.status_code == 200
    assert executed.json()["execution_id"] == "demo-test"
    assert client.post("/api/paper/demo-execute", json=body).status_code == 403
    assert client.get("/api/paper/demo-executions/demo-test").status_code == 200
    assert client.get("/api/paper/demo-executions/not-valid!").status_code == 404
    assert calls[0]["tail"] == "demo-executions"
    assert calls[1]["tail"] == "demo-execute"
    assert calls[1]["body"] == body
    assert calls[2]["tail"] == "demo-executions/demo-test"
