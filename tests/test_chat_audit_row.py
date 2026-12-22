"""One durable governance audit row per governed chat turn.

Link 5 of the Q2 loop proof: a /chat turn must leave an audit row in Core's
canonical governance audit store (``capability_registry.audit_events``) that
carries the request id, route, responding model, outcome and time.
"""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from types import SimpleNamespace

import pytest

import server


def _wait_for_audit_rows(db_path, event: str = "core.chat.turn", timeout: float = 2.0):
    deadline = time.monotonic() + timeout
    rows: list[sqlite3.Row] = []
    while time.monotonic() < deadline:
        if db_path.exists():
            connection = sqlite3.connect(str(db_path))
            connection.row_factory = sqlite3.Row
            try:
                rows = connection.execute(
                    "SELECT id, event, subject, outcome, detail, recorded_at "
                    "FROM audit_events WHERE event=? ORDER BY id",
                    (event,),
                ).fetchall()
            finally:
                connection.close()
            if rows:
                break
        time.sleep(0.05)
    return rows


@pytest.fixture()
def isolated_audit(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_CHAT_TRACE_DIR", str(tmp_path / "traces"))
    from modules.capability_registry import reset_capability_registry

    reset_capability_registry()
    try:
        yield tmp_path
    finally:
        try:
            from modules.capability_registry import get_capability_registry

            get_capability_registry().flush_audit(timeout=2.0)
        except Exception:
            pass
        reset_capability_registry()


def test_chat_turn_writes_one_audit_row_with_request_id_route_model_outcome_time(isolated_audit):
    body = SimpleNamespace(
        text="what is 2+2?", model="niblit", use_model=True,
        attachment_ids=[], request_id="req-link5-audit-01",
    )
    request = SimpleNamespace(headers={})
    response = {
        "reply": "four",
        "model": "qwen2.5-coder-3b",
        "source": "cloud_managed_gguf",
    }

    server._trace_chat_response(body, request, response)

    rows = _wait_for_audit_rows(isolated_audit / "capability_registry.db")
    assert len(rows) == 1, "a governed chat turn must write exactly one audit row"
    row = rows[0]
    assert row["subject"] == "req-link5-audit-01"
    assert row["outcome"] == "ok"
    assert float(row["recorded_at"]) > 0
    detail = json.loads(row["detail"])
    assert detail["request_id"] == "req-link5-audit-01"
    assert detail["route"] == "native"
    assert detail["model"] == "qwen2.5-coder-3b"
    assert detail["outcome"] == "ok"
    assert detail["time"].endswith("Z")


def test_audit_write_failure_raises_instead_of_returning_unaudited_reply(
        isolated_audit, monkeypatch, caplog):
    import modules.capability_registry as capability_registry

    def _explode(_turn):
        raise OSError("audit store unavailable")

    monkeypatch.setattr(capability_registry, "audit_chat_turn", _explode, raising=False)
    body = SimpleNamespace(
        text="hello", model="niblit", use_model=False,
        attachment_ids=[], request_id="req-link5-audit-fail",
    )
    request = SimpleNamespace(headers={})
    response = {"reply": "hi", "model": "niblit", "source": "chat"}

    with caplog.at_level(logging.ERROR, logger="NiblitServer"):
        with pytest.raises(RuntimeError, match="chat_audit_unavailable"):
            server._trace_chat_response(body, request, response)

    assert "Chat audit unavailable: OSError" in caplog.text
    assert not (isolated_audit / "capability_registry.db").exists() or not _wait_for_audit_rows(
        isolated_audit / "capability_registry.db", timeout=0.1)


def test_real_chat_endpoint_writes_audit_row_before_return(isolated_audit, monkeypatch):
    from fastapi.testclient import TestClient
    import modules.llm_chat_memory as llm_chat_memory

    memory = SimpleNamespace(load_messages=lambda limit=40: [],
                             add_exchange=lambda *a, **k: True)
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(
        command_registry=SimpleNamespace(commands={})))
    monkeypatch.setattr(
        server, "_niblit_assistant_chat",
        lambda core, text, attachment_ids=None: {
            "reply": "four", "model": "qwen-test", "source": "chat"},
    )
    monkeypatch.delenv("NIBLIT_SHARED_ADMISSION", raising=False)
    request_id = "b" * 32
    result = TestClient(server.app).post("/chat", json={
        "text": "what is 2+2?", "model": "niblit", "use_model": False,
        "request_id": request_id,
    })
    assert result.status_code == 200
    assert result.json()["reply"] == "four"

    connection = sqlite3.connect(str(isolated_audit / "capability_registry.db"))
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "SELECT subject, outcome, detail, recorded_at FROM audit_events "
            "WHERE event='core.chat.turn' ORDER BY id"
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 1
    assert rows[0]["subject"] == request_id
    detail = json.loads(rows[0]["detail"])
    assert detail["request_id"] == request_id
    assert detail["model"] == "qwen-test"
    assert detail["outcome"] == "ok"
    assert float(rows[0]["recorded_at"]) > 0


def test_chat_endpoint_fails_closed_when_audit_is_unavailable(
        isolated_audit, monkeypatch, caplog):
    from fastapi.testclient import TestClient
    import modules.capability_registry as capability_registry
    import modules.llm_chat_memory as llm_chat_memory

    memory = SimpleNamespace(load_messages=lambda limit=40: [],
                             added=[], add_exchange=lambda *a, **k: memory.added.append(a) or True)
    monkeypatch.setattr(llm_chat_memory, "get_llm_chat_memory", lambda: memory)
    monkeypatch.setattr(server, "get_core", lambda: SimpleNamespace(
        command_registry=SimpleNamespace(commands={})))
    monkeypatch.setattr(
        server, "_niblit_assistant_chat",
        lambda core, text, attachment_ids=None: {
            "reply": "unaudited", "model": "qwen-test", "source": "chat"},
    )
    monkeypatch.setattr(capability_registry, "audit_chat_turn",
                        lambda _turn: (_ for _ in ()).throw(OSError("audit store unavailable")))
    monkeypatch.delenv("NIBLIT_SHARED_ADMISSION", raising=False)
    result = TestClient(server.app).post("/chat", json={
        "text": "what is 2+2?", "model": "niblit", "use_model": False,
        "request_id": "c" * 32,
    })
    assert result.status_code == 503
    body = result.json()
    assert body["reply"] == ""
    assert body["error"]["code"] == "chat_audit_unavailable"
    assert memory.added == []
    db_path = isolated_audit / "capability_registry.db"
    if db_path.exists():
        connection = sqlite3.connect(str(db_path))
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE event='core.chat.turn'"
            ).fetchone()[0]
        finally:
            connection.close()
        assert count == 0
