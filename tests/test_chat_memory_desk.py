"""Finished chat turns write one memory-desk record with provenance.

The memory desk holds the memory with provenance (exchange text, source,
model, request_id). llm_chat_history.sqlite stays the UI transcript. One
request_id gives one record; a desk outage must never break the reply.
"""
from __future__ import annotations

import json
import logging
from urllib.parse import urlsplit

from fastapi.testclient import TestClient

import server
from modules.memory_laboratory import web
from modules.memory_laboratory.runtime import MemoryRuntime
from test_memory_laboratory_gateway import Backend, gateway

KEY = "test-local-tutor-key-not-a-real-secret-12345"


def _desk(tmp_path, monkeypatch):
    desk_root = tmp_path / "desk"
    private = desk_root / "runtime/client-portal"
    private.mkdir(parents=True)
    (private / "gguf-api-key").write_text(KEY)
    g = gateway(desk_root, Backend())
    app = web.create_app(g, root=desk_root, port=8772, runtime=MemoryRuntime(g))
    monkeypatch.setenv("NIBLIT_PORTAL_GGUF_KEY_FILE", str(private / "gguf-api-key"))
    return g, TestClient(app)


class _DeskTransport:
    def __init__(self, desk):
        self.desk = desk

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        return self.desk.post(urlsplit(url).path, json=json, headers=headers or {})


class _DownTransport:
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def post(self, url, headers=None, json=None):
        raise ConnectionError("memory desk unavailable")


def _reset_audit(monkeypatch, tmp_path):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("NIBLIT_CHAT_TRACE_DIR", str(tmp_path / "traces"))
    from modules.capability_registry import reset_capability_registry

    reset_capability_registry()


def test_duplicate_chat_turn_request_id_writes_one_memory_desk_record(tmp_path, monkeypatch):
    g, desk = _desk(tmp_path, monkeypatch)
    marker = "memdesk-marker-123"
    request_id = "b" * 32
    payload = {
        "request_id": request_id,
        "source": "cloud_managed_gguf",
        "model": "qwen2.5-coder-3b",
        "user": f"hello {marker}",
        "assistant": f"reply {marker}",
    }
    headers = {"authorization": "Bearer " + KEY}

    first = desk.post("/api/local-tutor/chat-turn", json=payload, headers=headers)
    second = desk.post("/api/local-tutor/chat-turn", json=payload, headers=headers)
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["stored"] is True
    assert first.json()["id"] == second.json()["id"]
    assert second.json()["already_stored"] is True

    with g.db() as db:
        rows = db.execute("SELECT id, source, payload FROM records WHERE active=1").fetchall()
    assert len(rows) == 1
    record = json.loads(rows[0]["payload"])
    assert record["content"].find(marker) != -1
    assert record["provenance"]["request_id"] == request_id
    assert record["provenance"]["source"] == "cloud_managed_gguf"
    assert record["provenance"]["model"] == "qwen2.5-coder-3b"

    listed = desk.get(f"/api/records?query={marker}")
    assert listed.status_code == 200
    assert listed.json()["total"] == 1


def test_finished_chat_turn_writes_one_memory_desk_record_with_request_id_and_source(
        tmp_path, monkeypatch):
    g, desk = _desk(tmp_path, monkeypatch)
    _reset_audit(monkeypatch, tmp_path)
    monkeypatch.setattr("modules.native_evidence_learning.httpx.Client",
                        lambda **kwargs: _DeskTransport(desk))
    monkeypatch.setattr(server, "_chat_sync", lambda body, principal_context=None: {
        "reply": "reply memdesk-core-marker",
        "source": "cloud_managed_gguf",
        "model": "qwen2.5-coder-3b",
    })
    request_id = "c" * 32
    try:
        result = TestClient(server.app).post("/chat", json={
            "text": "hello memdesk-core-marker",
            "model": "niblit",
            "use_model": True,
            "request_id": request_id,
        })
        assert result.status_code == 200
        body = result.json()
        assert body["reply"] == "reply memdesk-core-marker"
        assert body["request_id"] == request_id
        assert body["memory_record_id"]

        listed = desk.get("/api/records?query=memdesk-core-marker")
        assert listed.status_code == 200
        records = listed.json()["records"]
        assert len(records) == 1
        record = records[0]
        assert record["provenance"]["request_id"] == request_id
        assert record["provenance"]["source"] == "cloud_managed_gguf"
        assert record["provenance"]["model"] == "qwen2.5-coder-3b"
        assert "hello memdesk-core-marker" in record["content"]
        assert "reply memdesk-core-marker" in record["content"]
    finally:
        from modules.capability_registry import reset_capability_registry

        reset_capability_registry()


def test_memory_desk_outage_does_not_break_the_chat_reply(tmp_path, monkeypatch, caplog):
    _reset_audit(monkeypatch, tmp_path)
    monkeypatch.setenv("NIBLIT_PORTAL_GGUF_KEY_FILE", str(tmp_path / "missing-key"))
    monkeypatch.setattr(server, "_chat_sync", lambda body, principal_context=None: {
        "reply": "reply still works",
        "source": "cloud_managed_gguf",
        "model": "qwen2.5-coder-3b",
    })
    request_id = "d" * 32
    try:
        with caplog.at_level(logging.WARNING, logger="NiblitServer"):
            result = TestClient(server.app).post("/chat", json={
                "text": "hello outage case",
                "model": "niblit",
                "use_model": True,
                "request_id": request_id,
            })
        assert result.status_code == 200
        body = result.json()
        assert body["reply"] == "reply still works"
        assert "memory_record_id" not in body
        assert "Chat memory record unavailable" in caplog.text
    finally:
        from modules.capability_registry import reset_capability_registry

        reset_capability_registry()


def test_chat_turn_record_retries_once_on_timeout_and_keeps_one_record(tmp_path, monkeypatch):
    """A slow cold memory write must not lose the turn's record."""
    import httpx

    g, desk = _desk(tmp_path, monkeypatch)
    calls = {"n": 0}

    class _FlakyTransport:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise httpx.ReadTimeout("slow memory desk write")
            return desk.post(urlsplit(url).path, json=json, headers=headers or {})

    monkeypatch.setattr("modules.native_evidence_learning.httpx.Client",
                        lambda **kwargs: _FlakyTransport())
    from modules.native_evidence_learning import NativeMemoryBridge

    request_id = "e" * 32
    receipt = NativeMemoryBridge().record_chat_turn(
        request_id=request_id, source="cloud_managed_gguf", model="qwen2.5-coder-3b",
        user="hello retry-marker", assistant="reply retry-marker")
    assert receipt["stored"] is True
    assert calls["n"] == 2
    with g.db() as db:
        rows = db.execute("SELECT id FROM records WHERE active=1").fetchall()
    assert len(rows) == 1


def test_chat_turn_record_gives_up_after_second_timeout(tmp_path, monkeypatch):
    import httpx
    import pytest

    _desk(tmp_path, monkeypatch)
    calls = {"n": 0}

    class _AlwaysSlow:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            calls["n"] += 1
            raise httpx.ReadTimeout("memory desk still slow")

    monkeypatch.setattr("modules.native_evidence_learning.httpx.Client",
                        lambda **kwargs: _AlwaysSlow())
    from modules.native_evidence_learning import NativeMemoryBridge

    with pytest.raises(httpx.TimeoutException):
        NativeMemoryBridge().record_chat_turn(
            request_id="f" * 32, source="cloud_managed_gguf", model="qwen2.5-coder-3b",
            user="hello slow", assistant="reply slow")
    assert calls["n"] == 2
