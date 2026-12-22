"""One request id for one POST /chat turn, across every link.

The client's valid 32-hex id must be the same id in the response body, the
durable admission rows and the chat trace/audit. An invalid or missing client
id is replaced by one generated id, not by a second id per subsystem.
"""
from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi.testclient import TestClient

import server
from modules.task_admission import AdmissionBusy, TaskAuthority
from test_memory_laboratory_gateway import Backend, gateway


class _Response:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _AdmissionClient:
    def __init__(self, authority):
        self.authority = authority

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        body = json or {}
        try:
            if url.endswith("/api/local-tutor/task/acquire"):
                result = self.authority.acquire(
                    body["owner"], request_id=body.get("request_id"))
            elif url.endswith("/api/local-tutor/task/finish"):
                self.authority.finish(
                    body["token"], uncertain=bool(body.get("uncertain")))
                result = {"state": "idle"}
            else:
                return _Response(404, {})
            return _Response(200, result)
        except AdmissionBusy:
            return _Response(409, {})


def test_one_post_chat_uses_the_client_id_in_response_admission_and_trace(
        tmp_path, monkeypatch):
    g = gateway(tmp_path, Backend())
    authority = TaskAuthority(g)
    key = tmp_path / "admission-key"
    key.write_text("test-admission-key-not-a-real-secret-12345")
    monkeypatch.setenv("NIBLIT_SHARED_ADMISSION", "1")
    monkeypatch.setenv("NIBLIT_PORTAL_GGUF_KEY_FILE", str(key))
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_CHAT_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.setattr(
        "modules.task_admission.httpx.Client",
        lambda **kwargs: _AdmissionClient(authority),
    )

    import niblit_brain
    from modules import llm_chat_memory
    from modules.capability_registry import (
        get_capability_registry,
        reset_capability_registry,
    )

    reset_capability_registry()
    brain = SimpleNamespace(
        model_catalog_sync=lambda: {"default": "qwen-test"},
        chat_completion_sync=lambda payload: {
            "model": "qwen-test",
            "choices": [{"message": {"content": "hello from the model"}}],
        },
    )
    memory = Mock()
    memory.load_messages.return_value = []
    memory.add_exchange.return_value = True
    monkeypatch.setattr(niblit_brain, "get_niblit_cloud_brain", lambda: brain)
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    monkeypatch.setattr(
        server, "get_core",
        lambda: SimpleNamespace(command_registry=SimpleNamespace(commands={})),
    )
    monkeypatch.setattr(
        server, "_niblit_assistant_chat",
        lambda core, text, attachment_ids=None: server._model_backed_chat(
            text, "qwen-test", attachment_ids,
            cognitive_context={
                "admission": "conversation",
                "inference": {"selected_model": "qwen-test"},
            },
        ),
    )

    request_id = "8ce20540" + "a" * 24
    try:
        result = TestClient(server.app).post("/chat", json={
            "text": "hello there",
            "model": "niblit",
            "use_model": True,
            "request_id": request_id,
        })
        assert result.status_code == 200
        body = result.json()
        assert body["request_id"] == request_id

        with g.db() as db:
            rows = db.execute(
                "SELECT request_id, owner, decision FROM task_admission_audit "
                "ORDER BY id"
            ).fetchall()
        assert [(r["request_id"], r["owner"], r["decision"]) for r in rows] == [
            (request_id, "niblit_chat", "acquired"),
            (request_id, "niblit_chat", "finished"),
        ]

        traces = list((tmp_path / "traces").glob("*.jsonl"))
        assert traces, "one chat trace must be written"
        records = [
            json.loads(line)
            for line in traces[0].read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert [r["correlation_id"] for r in records] == [request_id]

        get_capability_registry().flush_audit(timeout=2.0)
        connection = sqlite3.connect(str(tmp_path / "capability_registry.db"))
        try:
            audit_subjects = [
                row[0] for row in connection.execute(
                    "SELECT subject FROM audit_events WHERE event='core.chat.turn'"
                ).fetchall()
            ]
        finally:
            connection.close()
        assert audit_subjects == [request_id]
    finally:
        try:
            get_capability_registry().flush_audit(timeout=2.0)
        except Exception:
            pass
        reset_capability_registry()


def test_invalid_client_id_is_replaced_by_one_generated_id(tmp_path, monkeypatch):
    from modules.task_admission import request_id_scope, resolve_request_id

    resolved = resolve_request_id("not-a-32-hex-id")
    assert len(resolved) == 32 and resolved != "not-a-32-hex-id"
    assert resolve_request_id("a" * 32) == "a" * 32
    assert resolve_request_id(None) != resolve_request_id(None)
    assert resolve_request_id(resolved) == resolved
    with request_id_scope(resolved):
        from modules.task_admission import _request_id
        assert _request_id.get() == resolved
