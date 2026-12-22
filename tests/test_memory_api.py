"""One memory API contract and cascade delete across all legacy copies."""
from __future__ import annotations

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from modules.memory_api import LegacyStorePaths, MemoryStoreAPI
from modules.memory_laboratory import web
from modules.memory_laboratory.runtime import MemoryRuntime
from test_memory_laboratory_gateway import Backend, gateway


def _seed_legacy(tmp_path, *, legacy_key: str, request_id: str):
    json_path = tmp_path / "niblit_memory.json"
    fused = tmp_path / "niblit_fused.sqlite"
    data = tmp_path / "niblit_data.sqlite"
    chat = tmp_path / "llm_chat_history.sqlite"
    json_path.write_text(json.dumps({
        "facts": [
            {"key": legacy_key, "value": "copy for delete"},
            {"key": "unrelated-fact", "value": "keep me"},
        ],
        "interactions": [{"request_id": request_id, "text": "copy"}],
        "events": [{"id": "other-event", "text": "keep"}],
        "relationships": [{"fact_key": legacy_key, "relation": "related"}],
        "relationship_index": {legacy_key: ["related"], "unrelated-fact": []},
    }), encoding="utf-8")

    with sqlite3.connect(fused) as db:
        db.executescript("""
            CREATE TABLE events (id TEXT, type TEXT, payload TEXT, timestamp TEXT);
            CREATE TABLE knowledge (key TEXT, value TEXT, source TEXT, created_at TEXT);
            CREATE TABLE records (record_id TEXT, data TEXT, created_at TEXT);
            CREATE TABLE raw_vectors (id TEXT, record_id TEXT, vector_dim INTEGER,
                                      payload TEXT, created_at TEXT);
        """)
        db.execute("INSERT INTO events VALUES(?,?,?,?)",
                   ("event-1", "memory_event", json.dumps({"request_id": request_id}), "2026-01-01T00:00:00+00:00"))
        db.execute("INSERT INTO events VALUES(?,?,?,?)",
                   ("event-2", "memory_event", json.dumps({"id": "keep"}), "2026-01-01T00:00:00+00:00"))
        db.execute("INSERT INTO knowledge VALUES(?,?,?,?)",
                   (legacy_key, "copy", "legacy", "2026-01-01T00:00:00+00:00"))
        db.execute("INSERT INTO records VALUES(?,?,?)",
                   (request_id, json.dumps({"key": legacy_key}), "2026-01-01T00:00:00+00:00"))
        db.execute("INSERT INTO raw_vectors VALUES(?,?,?,?,?)",
                   ("vec-1", request_id, 3, json.dumps({"legacy_key": legacy_key}), "2026-01-01T00:00:00+00:00"))
        db.commit()

    with sqlite3.connect(data) as db:
        db.execute("CREATE TABLE knowledge (key TEXT, value TEXT, source TEXT, created_at TEXT)")
        db.execute("INSERT INTO knowledge VALUES(?,?,?,?)",
                   (legacy_key, "copy", "legacy", "2026-01-01T00:00:00+00:00"))
        db.execute("INSERT INTO knowledge VALUES(?,?,?,?)",
                   ("keep-url", "keep", "serpex", "2026-01-01T00:00:00+00:00"))
        db.commit()

    with sqlite3.connect(chat) as db:
        db.execute("CREATE TABLE chat_history (id INTEGER PRIMARY KEY, role TEXT, content TEXT)")
        db.execute("INSERT INTO chat_history(role,content) VALUES('user','transcript stays')")
        db.commit()

    return LegacyStorePaths(
        json_path=json_path, fused_sqlite=fused, data_sqlite=data, chat_history_sqlite=chat
    )


def _record_payload(**overrides):
    payload = {
        "content": "The Aurora test code is amber-72.",
        "source": "unit-test",
        "request_id": "req-memory-api-1",
        "model": "test-model",
        "namespace": "test",
        "principal": "operator",
        "category": "episodic",
        "created_at": "2026-12-17T00:00:00+00:00",
        "observed_at": "2026-12-17T00:00:01+00:00",
    }
    payload.update(overrides)
    return payload


def test_write_read_search_with_provenance_round_trip(tmp_path):
    g = gateway(tmp_path, Backend())
    api = MemoryStoreAPI(g, legacy=LegacyStorePaths(
        json_path=tmp_path / "missing.json",
        fused_sqlite=tmp_path / "missing-fused.sqlite",
        data_sqlite=tmp_path / "missing-data.sqlite",
        chat_history_sqlite=tmp_path / "missing-chat.sqlite",
    ))
    data = _record_payload()
    write = api.write(
        data.pop("content"), source=data.pop("source"), request_id=data.pop("request_id"),
        model=data.pop("model"), namespace=data.pop("namespace"), principal=data.pop("principal"),
        category=data.pop("category"), created_at=data.pop("created_at"),
        observed_at=data.pop("observed_at"),
    )
    assert write["stored"] is True and write["already_stored"] is False
    assert write["id"]

    record = api.read(write["id"], namespace="test", principal="operator")
    assert record is not None
    provenance = record["provenance"]
    for key in ("source", "request_id", "model", "created_at", "observed_at", "updated_at"):
        assert provenance[key]
    assert provenance["source"] == "unit-test"
    assert provenance["request_id"] == "req-memory-api-1"
    assert provenance["model"] == "test-model"

    repeated = api.write(
        "The Aurora test code is amber-72.", source="unit-test", request_id="req-memory-api-1",
        model="test-model", namespace="test", principal="operator", category="episodic",
    )
    assert repeated["already_stored"] is True and repeated["id"] == write["id"]

    found = api.search("Aurora amber", namespace="test", principal="operator")
    assert found["results"]
    assert found["results"][0]["provenance"]["request_id"] == "req-memory-api-1"

    with g.db() as db:
        assert db.execute("SELECT count(*) FROM records WHERE active=1").fetchone()[0] == 1


def test_write_requires_provenance(tmp_path):
    g = gateway(tmp_path, Backend())
    api = MemoryStoreAPI(g)
    with pytest.raises(ValueError):
        api.write("no source", source="", request_id="r", model="m",
                  namespace="test", principal="operator")
    with pytest.raises(ValueError):
        api.write("no request", source="s", request_id="", model="m",
                  namespace="test", principal="operator")
    with pytest.raises(ValueError):
        api.write("no model", source="s", request_id="r", model=None,
                  namespace="test", principal="operator")
    with pytest.raises(ValueError):
        api.write("bad time", source="s", request_id="r", model="m",
                  namespace="test", principal="operator",
                  created_at="2026-12-17T00:00:00")
    with g.db() as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 0


def test_delete_cascades_all_copies_and_reports_no_orphans(tmp_path):
    backend = Backend()
    g = gateway(tmp_path, backend)
    legacy_key = "legacy-fact-delete-1"
    request_id = "req-cascade-1"
    legacy = _seed_legacy(tmp_path, legacy_key=legacy_key, request_id=request_id)
    api = MemoryStoreAPI(g, legacy=legacy)
    write = api.write(
        "Cascade delete marker for all stores.", source="unit-test", request_id=request_id,
        model="test-model", namespace="test", principal="operator",
        metadata={"provenance": {"legacy_key": legacy_key}},
    )
    assert write["stored"] is True
    assert len(backend.points) == 1

    result = api.delete(write["id"], namespace="test", principal="operator")
    assert result["deleted"] is True
    assert result["clean"] is True
    assert result["removed"]["memory_desk_ledger"] == 1
    assert result["removed"]["legacy_json"] >= 3
    assert result["removed"]["legacy_fused_sqlite"] >= 4
    assert result["removed"]["legacy_data_sqlite"] == 1
    assert all(value == 0 for value in result["orphans"].values())
    assert result["stores"]["llm_chat_history"]["retained"] is True
    assert result["stores"]["llm_chat_history"]["role"] == "ui_transcript_only"

    with g.db() as db:
        assert db.execute("SELECT count(*) FROM records WHERE active=1").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM lexical").fetchone()[0] == 0
    assert backend.points == {}

    data = json.loads(legacy.json_path.read_text(encoding="utf-8"))
    assert [row["key"] for row in data["facts"]] == ["unrelated-fact"]
    assert data["relationships"] == []
    assert data["interactions"] == []
    assert "unrelated-fact" in data["relationship_index"]

    with sqlite3.connect(legacy.fused_sqlite) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM knowledge").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 0
        assert db.execute("SELECT count(*) FROM raw_vectors").fetchone()[0] == 0
    with sqlite3.connect(legacy.data_sqlite) as db:
        assert db.execute("SELECT key FROM knowledge").fetchall() == [("keep-url",)]
    with sqlite3.connect(legacy.chat_history_sqlite) as db:
        assert db.execute("SELECT count(*) FROM chat_history").fetchone()[0] == 1
        role = db.execute("SELECT value FROM store_meta WHERE key='role'").fetchone()[0]
        assert role == "ui_transcript_only"


def test_memory_desk_routes_use_the_one_api(tmp_path):
    desk_root = tmp_path / "desk"
    desk_root.mkdir()
    backend = Backend()
    g = gateway(desk_root, backend)
    app = web.create_app(g, root=desk_root, port=8772, runtime=MemoryRuntime(g))
    client = TestClient(app)
    token = app.state.session_token
    headers = {"origin": "http://127.0.0.1:8772", "x-niblit-desk-token": token}

    written = client.post("/api/memory/write", headers=headers, json={
        "content": "Route memory write marker",
        "source": "route-test",
        "request_id": "req-route-1",
        "model": "test-model",
        "category": "semantic",
    })
    assert written.status_code == 200, written.text
    body = written.json()
    assert body["stored"] is True and body["id"]
    record_id = body["id"]

    read = client.get(f"/api/memory/read/{record_id}")
    assert read.status_code == 200
    assert read.json()["record"]["provenance"]["request_id"] == "req-route-1"

    searched = client.post("/api/memory/search", headers=headers, json={
        "query": "Route memory write marker", "limit": 5,
    })
    assert searched.status_code == 200
    assert any((row.get("record_id") or row.get("id")) == record_id
               for row in searched.json()["results"])

    deleted = client.post("/api/memory/delete", headers=headers, json={"record_id": record_id})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["deleted"] is True
    assert deleted.json()["clean"] is True
    assert client.get(f"/api/memory/read/{record_id}").status_code == 404
