"""One memory API contract: write, read, search and cascade delete.

The memory desk ledger is the canonical memory store. Every record carries
provenance: source, request_id, model and timestamps. Legacy JSON/SQLite stores
are compatibility copies only. A delete through this API revokes the ledger
record and removes every matching copy or index entry in those stores.
``llm_chat_history.sqlite`` is a UI transcript, not memory, and is retained.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from modules.memory_laboratory.gateway import MemoryGateway, digest, now

TRANSCRIPT_ROLE = "ui_transcript_only"
TRANSCRIPT_STORE = "llm_chat_history.sqlite"
PROVENANCE_REQUIRED = ("source", "request_id", "model", "created_at", "observed_at")
IDENTIFIER_KEYS = {
    "key", "id", "request_id", "source", "source_id", "fact_key", "record_id",
    "memory_id", "doc_id", "legacy_key", "canonical_uri", "content_hash",
}


def _parse_timestamp(value: Any, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"provenance.{field} must be an ISO timestamp")
    text = value.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"provenance.{field} is not an ISO timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError(f"provenance.{field} must include a timezone")
    return parsed.astimezone(timezone.utc).isoformat()


def normalize_provenance(provenance: Mapping[str, Any] | None) -> dict[str, Any]:
    """Validate and fill the one provenance shape for a memory record."""
    if not isinstance(provenance, Mapping):
        raise ValueError("memory write requires provenance")
    source = str(provenance.get("source") or "").strip()
    request_id = str(provenance.get("request_id") or "").strip()
    if not source:
        raise ValueError("provenance.source is required")
    if not request_id:
        raise ValueError("provenance.request_id is required")
    if "model" not in provenance or provenance.get("model") is None:
        raise ValueError("provenance.model is required")
    model = str(provenance.get("model"))
    created = _parse_timestamp(provenance.get("created_at") or now(), "created_at")
    observed = _parse_timestamp(provenance.get("observed_at") or created, "observed_at")
    updated = _parse_timestamp(provenance.get("updated_at") or created, "updated_at")
    record = dict(provenance)
    record.update({
        "source": source,
        "request_id": request_id,
        "model": model,
        "created_at": created,
        "observed_at": observed,
        "updated_at": updated,
        "memory_store": "memory_desk ledger",
        "transcript_store": f"{TRANSCRIPT_STORE} (UI transcript only)",
    })
    return record


def _canonical_source(source: str, request_id: str) -> str:
    if request_id in source:
        return source
    return f"{source}#request={request_id}"


def _matches(value: Any, identifiers: set[str], request_id: str | None) -> bool:
    if isinstance(value, str):
        if value in identifiers:
            return True
        if request_id and len(request_id) >= 8 and request_id in value:
            return True
        return False
    if isinstance(value, Mapping):
        for key, item in value.items():
            if key in IDENTIFIER_KEYS and isinstance(item, str):
                if item in identifiers or (request_id and len(request_id) >= 8 and request_id in item):
                    return True
            if _matches(item, identifiers, request_id):
                return True
        return False
    if isinstance(value, (list, tuple)):
        return any(_matches(item, identifiers, request_id) for item in value)
    return False


class LegacyStorePaths:
    """Paths of compatibility stores that cascade delete must clean."""

    def __init__(
        self,
        *,
        json_path: str | Path | None = None,
        fused_sqlite: str | Path | None = None,
        data_sqlite: str | Path | None = None,
        chat_history_sqlite: str | Path | None = None,
    ) -> None:
        root = Path(__file__).resolve().parents[1]
        self.json_path = Path(json_path) if json_path else root / "niblit_memory.json"
        self.fused_sqlite = Path(fused_sqlite) if fused_sqlite else root / "niblit_fused.sqlite"
        self.data_sqlite = Path(data_sqlite) if data_sqlite else root / "niblit_data.sqlite"
        self.chat_history_sqlite = (
            Path(chat_history_sqlite) if chat_history_sqlite else root / "llm_chat_history.sqlite"
        )


class MemoryStoreAPI:
    """Canonical memory write/read/search/delete with provenance."""

    def __init__(self, gateway: MemoryGateway, *, legacy: LegacyStorePaths | None = None) -> None:
        self.gateway = gateway
        self.legacy = legacy or LegacyStorePaths()
        self._lock = threading.RLock()

    # ── write ─────────────────────────────────────────────────────────────────
    def write(
        self,
        content: str,
        *,
        source: str,
        request_id: str,
        model: str,
        namespace: str,
        principal: str,
        category: str = "episodic",
        structured: dict[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
        observed_at: str | None = None,
        created_at: str | None = None,
        ledger_source: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise ValueError("memory content is required")
        if len(content) > 200000:
            raise ValueError("memory content exceeds bounds")
        provenance_input = {
            "source": source,
            "request_id": request_id,
            "model": model,
            "created_at": created_at or now(),
            "observed_at": observed_at or created_at or now(),
        }
        provenance = normalize_provenance(provenance_input)
        source = provenance["source"]
        request_id = provenance["request_id"]
        ledger_source = ledger_source or _canonical_source(source, request_id)
        extra = dict(metadata or {})
        existing = self._find_request(request_id, namespace=namespace, principal=principal)
        if existing:
            ids = [row["id"] for row in existing]
            return {
                "stored": True,
                "already_stored": True,
                "id": ids[0],
                "ids": ids,
                "source": source,
                "request_id": request_id,
                "ledger_source": ledger_source,
                "provenance": json.loads(existing[0]["payload"]).get("provenance", provenance),
                "store": "memory_desk",
            }
        merged_provenance = {**dict(extra.get("provenance") or {}), **provenance}
        payload_metadata = {
            **extra,
            "source_type": extra.get("source_type", "memory_api"),
            "confidence": extra.get("confidence", 0.5),
            "structured": structured if structured is not None else extra.get("structured"),
            "provenance": merged_provenance,
        }
        segments = [(content[i:i + 1000], ledger_source + f"#offset={i}")
                    for i in range(0, len(content), 1000)]
        receipt = self.gateway.ingest(
            segments, source=ledger_source, namespace=namespace, principal=principal,
            category=category, metadata=payload_metadata,
        )
        ids = list((receipt or {}).get("ids") or [])
        return {
            "stored": bool(ids),
            "already_stored": False,
            "id": ids[0] if ids else "",
            "ids": ids,
            "source": source,
            "request_id": request_id,
            "ledger_source": ledger_source,
            "provenance": provenance,
            "collection": (receipt or {}).get("collection"),
            "store": "memory_desk",
        }

    def _find_request(self, request_id: str, *, namespace: str, principal: str) -> list[sqlite3.Row]:
        with self.gateway.db() as db:
            return db.execute(
                "SELECT id, source, payload FROM records WHERE namespace=? AND principal=? "
                "AND active=1 AND json_extract(payload,'$.provenance.request_id')=? ORDER BY id",
                (namespace, principal, request_id),
            ).fetchall()

    # ── read / search ─────────────────────────────────────────────────────────
    def read(self, record_id: str, *, namespace: str, principal: str) -> dict[str, Any] | None:
        if not str(record_id or "").strip():
            raise ValueError("record_id is required")
        with self.gateway.db() as db:
            row = db.execute(
                "SELECT payload FROM records WHERE id=? AND namespace=? AND principal=? AND active=1",
                (str(record_id), namespace, principal),
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def search(self, query: str, *, namespace: str, principal: str,
               limit: int = 5, category: str | None = None) -> dict[str, Any]:
        return self.gateway.retrieve(
            query, namespace=namespace, principal=principal, limit=limit, category=category
        )

    # ── cascade delete ────────────────────────────────────────────────────────
    def delete(
        self,
        record_id: str | None = None,
        *,
        request_id: str | None = None,
        namespace: str,
        principal: str,
    ) -> dict[str, Any]:
        if not record_id and not request_id:
            raise ValueError("record_id or request_id is required")
        with self._lock:
            with self.gateway.db() as db:
                if record_id:
                    rows = db.execute(
                        "SELECT id, source, payload FROM records WHERE id=? AND namespace=? AND principal=?",
                        (str(record_id), namespace, principal),
                    ).fetchall()
                else:
                    rows = db.execute(
                        "SELECT id, source, payload FROM records WHERE namespace=? AND principal=? "
                        "AND active=1 AND json_extract(payload,'$.provenance.request_id')=?",
                        (namespace, principal, str(request_id)),
                    ).fetchall()
            if not rows:
                return {
                    "deleted": False,
                    "already_absent": True,
                    "record_id": record_id,
                    "request_id": request_id,
                    "removed": {},
                    "orphans": {},
                    "clean": True,
                }
            ids = [row["id"] for row in rows]
            sources = sorted({row["source"] for row in rows})
            identifiers = set(ids)
            if request_id:
                identifiers.add(str(request_id))
            identifiers.update(sources)
            for row in rows:
                payload = json.loads(row["payload"])
                provenance = payload.get("provenance") or {}
                for key in ("source", "request_id", "legacy_key", "legacy_store_key",
                            "canonical_uri", "content_hash", "source_location", "doc_id"):
                    value = provenance.get(key)
                    if isinstance(value, str) and value:
                        identifiers.add(value)
                for key in ("memory_id", "source_id"):
                    value = payload.get(key)
                    if isinstance(value, str) and value:
                        identifiers.add(value)
                if isinstance(payload.get("structured"), Mapping):
                    for key in ("request_id", "legacy_key", "key"):
                        value = payload["structured"].get(key)
                        if isinstance(value, str) and value:
                            identifiers.add(value)
            req = request_id or next(
                (json.loads(row["payload"]).get("provenance", {}).get("request_id") for row in rows
                 if json.loads(row["payload"]).get("provenance", {}).get("request_id")), None
            )

            ledger_report = {"sources": len(sources), "records": len(rows), "projection_pending": False}
            deleted_sources = 0
            try:
                for source in sources:
                    result = self.gateway.delete_source(source, namespace=namespace, principal=principal)
                    deleted_sources += int((result or {}).get("deleted", 0))
                ledger_report["deleted"] = deleted_sources
            except Exception as exc:
                ledger_report["deleted"] = len(rows)
                ledger_report["projection_pending"] = True
                ledger_report["projection_error"] = type(exc).__name__

            json_report = self._cascade_json(identifiers, req)
            fused_report = self._cascade_fused(identifiers, req)
            data_report = self._cascade_data(identifiers, req)
            transcript_report = self._ensure_transcript_marker()
            legacy_qdrant = {"removed": 0, "reason": "no record-linked legacy points configured"}

            ledger_orphans = self._ledger_orphans(ids, sources, namespace, principal)
            json_orphans = json_report.pop("orphans", 0)
            fused_orphans = fused_report.pop("orphans", 0)
            data_orphans = data_report.pop("orphans", 0)
            orphans = {
                "memory_desk_ledger": ledger_orphans,
                "legacy_json": json_orphans,
                "legacy_fused_sqlite": fused_orphans,
                "legacy_data_sqlite": data_orphans,
            }
            removed = {
                "memory_desk_ledger": ledger_report.get("deleted", 0),
                "legacy_json": json_report.get("removed", 0),
                "legacy_fused_sqlite": fused_report.get("removed", 0),
                "legacy_data_sqlite": data_report.get("removed", 0),
                "legacy_qdrant": legacy_qdrant["removed"],
            }
            return {
                "deleted": True,
                "record_id": record_id or ids[0],
                "record_ids": ids,
                "request_id": req,
                "removed": removed,
                "stores": {
                    "memory_desk_ledger": ledger_report,
                    "legacy_json": json_report,
                    "legacy_fused_sqlite": fused_report,
                    "legacy_data_sqlite": data_report,
                    "legacy_qdrant": legacy_qdrant,
                    "llm_chat_history": transcript_report,
                },
                "orphans": orphans,
                "clean": all(value == 0 for value in orphans.values()),
            }

    def _ledger_orphans(self, ids: list[str], sources: list[str],
                        namespace: str, principal: str) -> int:
        count = 0
        with self.gateway.db() as db:
            tables = {
                row[0] for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            for record_id in ids:
                if db.execute("SELECT 1 FROM records WHERE id=? AND active=1", (record_id,)).fetchone():
                    count += 1
                if db.execute("SELECT 1 FROM lexical WHERE id=? LIMIT 1", (record_id,)).fetchone():
                    count += 1
            for source in sources:
                if "source_heads" in tables and db.execute(
                    "SELECT 1 FROM source_heads WHERE namespace=? AND principal=? AND source=?",
                    (namespace, principal, source),
                ).fetchone():
                    count += 1
                if "ingestion_outbox" in tables and db.execute(
                    "SELECT 1 FROM ingestion_outbox WHERE source=? AND json_extract(body,'$.namespace')=? "
                    "AND json_extract(body,'$.principal')=? AND state IN ('pending','processing')",
                    (source, namespace, principal),
                ).fetchone():
                    count += 1
        return count

    def _cascade_json(self, identifiers: set[str], request_id: str | None) -> dict[str, Any]:
        path = self.legacy.json_path
        if not path.exists():
            return {"present": False, "removed": 0, "orphans": 0}
        data = json.loads(path.read_text(encoding="utf-8"))
        removed = 0
        for key in ("facts", "interactions", "events", "relationships",
                    "learning_log", "learning_queue"):
            rows = data.get(key)
            if not isinstance(rows, list):
                continue
            kept = []
            for item in rows:
                if _matches(item, identifiers, request_id):
                    removed += 1
                else:
                    kept.append(item)
            data[key] = kept
        rel_index = data.get("relationship_index")
        if isinstance(rel_index, dict) and removed:
            data["relationship_index"] = {
                key: value for key, value in rel_index.items()
                if not _matches(key, identifiers, request_id)
                and not _matches(value, identifiers, request_id)
            }
        if removed:
            temp = path.with_suffix(path.suffix + ".tmp")
            temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(path)
        return {"present": True, "removed": removed, "orphans": self._json_orphans(identifiers, request_id)}

    def _json_orphans(self, identifiers: set[str], request_id: str | None) -> int:
        path = self.legacy.json_path
        if not path.exists():
            return 0
        data = json.loads(path.read_text(encoding="utf-8"))
        count = 0
        for key in ("facts", "interactions", "events", "relationships",
                    "learning_log", "learning_queue"):
            rows = data.get(key)
            if isinstance(rows, list):
                count += sum(1 for item in rows if _matches(item, identifiers, request_id))
        return count

    def _cascade_fused(self, identifiers: set[str], request_id: str | None) -> dict[str, Any]:
        path = self.legacy.fused_sqlite
        if not path.exists():
            return {"present": False, "removed": 0, "orphans": 0}
        table_columns = {
            "events": ("id", "type", "payload", "timestamp"),
            "knowledge": ("key", "value", "source", "created_at"),
            "graph_nodes": ("name", "label", "props"),
            "graph_edges": ("src", "rel", "dst"),
            "records": ("record_id", "data", "created_at"),
            "raw_vectors": ("id", "record_id", "vector_dim", "payload", "created_at"),
        }
        removed = 0
        tables_removed: dict[str, int] = {}
        with sqlite3.connect(path, timeout=10) as db:
            db.row_factory = sqlite3.Row
            present_tables = {
                row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            for table, columns in table_columns.items():
                if table not in present_tables:
                    continue
                cols = ", ".join(f'"{column}"' for column in columns)
                rows = db.execute(f'SELECT rowid, {cols} FROM "{table}"').fetchall()
                doomed = []
                for row in rows:
                    item = {column: row[column] for column in columns}
                    if _matches(item, identifiers, request_id):
                        doomed.append(row["rowid"])
                if doomed:
                    db.executemany(f'DELETE FROM "{table}" WHERE rowid=?', [(rid,) for rid in doomed])
                    tables_removed[table] = len(doomed)
                    removed += len(doomed)
            db.commit()
            orphans = 0
            for table, columns in table_columns.items():
                if table not in present_tables:
                    continue
                cols = ", ".join(f'"{column}"' for column in columns)
                for row in db.execute(f'SELECT {cols} FROM "{table}"'):
                    item = {column: row[column] for column in columns}
                    if _matches(item, identifiers, request_id):
                        orphans += 1
        return {"present": True, "removed": removed, "tables": tables_removed, "orphans": orphans}

    def _cascade_data(self, identifiers: set[str], request_id: str | None) -> dict[str, Any]:
        path = self.legacy.data_sqlite
        if not path.exists():
            return {"present": False, "removed": 0, "orphans": 0}
        with sqlite3.connect(path, timeout=10) as db:
            db.row_factory = sqlite3.Row
            exists = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge'"
            ).fetchone()
            if not exists:
                return {"present": True, "removed": 0, "orphans": 0}
            rows = db.execute("SELECT key, value, source, created_at FROM knowledge").fetchall()
            doomed = []
            for row in rows:
                item = {key: row[key] for key in ("key", "value", "source", "created_at")}
                if _matches(item, identifiers, request_id):
                    doomed.append(row["key"])
            if doomed:
                db.executemany("DELETE FROM knowledge WHERE key=?", [(key,) for key in doomed])
            db.commit()
            orphans = 0
            for row in db.execute("SELECT key, value, source, created_at FROM knowledge"):
                item = {key: row[key] for key in ("key", "value", "source", "created_at")}
                if _matches(item, identifiers, request_id):
                    orphans += 1
        return {"present": True, "removed": len(doomed), "orphans": orphans}

    def _ensure_transcript_marker(self) -> dict[str, Any]:
        path = self.legacy.chat_history_sqlite
        if not path.exists():
            return {"present": False, "retained": True, "role": TRANSCRIPT_ROLE}
        with sqlite3.connect(path, timeout=10) as db:
            db.execute("CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute(
                "INSERT OR REPLACE INTO store_meta(key,value) VALUES('role',?)",
                (TRANSCRIPT_ROLE,),
            )
            db.execute(
                "INSERT OR REPLACE INTO store_meta(key,value) VALUES('is_memory_store','false')"
            )
            db.commit()
            rows = 0
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='chat_history'").fetchone():
                rows = db.execute("SELECT count(*) FROM chat_history").fetchone()[0]
        return {
            "present": True,
            "retained": True,
            "role": TRANSCRIPT_ROLE,
            "is_memory_store": False,
            "rows": rows,
        }
