"""Persistent, versioned memory records.

Versioning is the core invariant: `(memory_id, version)` rows are append-only.
The current version is a pointer in `memory_current`, and superseding writes a
new row plus a lifecycle link; it never updates an old row's content. That is
what makes "what did we believe on date X" answerable and what makes a
contradiction reviewable instead of invisible.

Evidence is stored as links to *research* evidence (the same `evidence` table
ids the Internet Manager produced), with the quote and content hash copied so a
memory remains auditable even if the research record is later deleted. The copy
is deliberate: memory must not silently lose its basis.

Deletion is implemented as a real purge across the record tables, the full-text
index and evidence links. There is no vector collection for these records and no
replica, so those are the whole set; that is stated in the deletion manifest
rather than implied.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Mapping, Sequence

SCHEMA_VERSION = 1
MEMORY_TYPES = ("working", "episodic", "semantic", "procedural", "prospective", "evidence")
LIFECYCLE_STATUSES = ("active", "superseded", "archived", "expired", "deleted")


class MemoryStoreError(Exception):
    pass


def default_path(base: str | Path | None = None) -> Path:
    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[2] / "outputs")
    return Path(base) / "memory_intel.sqlite3"


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


def sha256_json(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     default=str).encode("utf-8")).hexdigest()


class MemoryStore:
    def __init__(self, path: str | Path | None = None, *, clock=time.time) -> None:
        self.path = Path(path or default_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._initialise()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _initialise(self) -> None:
        with self._connect() as connection:
            try:
                connection.execute("CREATE VIRTUAL TABLE temp._p USING fts5(x)")
            except sqlite3.OperationalError as exc:  # pragma: no cover
                raise MemoryStoreError(f"SQLite FTS5 is unavailable: {exc}") from exc
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS memory_schema (version INTEGER NOT NULL);

                CREATE TABLE IF NOT EXISTS entities (
                    entity_id TEXT PRIMARY KEY,
                    canonical_name TEXT NOT NULL,
                    entity_type TEXT NOT NULL,
                    aliases TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(canonical_name, entity_type)
                );

                CREATE TABLE IF NOT EXISTS records (
                    memory_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    memory_type TEXT NOT NULL,
                    subject TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    object TEXT NOT NULL,
                    validity TEXT NOT NULL,
                    epistemic TEXT NOT NULL,
                    provenance TEXT NOT NULL,
                    lifecycle TEXT NOT NULL,
                    identity_key TEXT NOT NULL,
                    text TEXT NOT NULL,
                    record_sha256 TEXT NOT NULL,
                    recorded_at REAL NOT NULL,
                    PRIMARY KEY (memory_id, version)
                );
                CREATE INDEX IF NOT EXISTS records_identity ON records(identity_key);
                CREATE INDEX IF NOT EXISTS records_type ON records(memory_type);

                CREATE TABLE IF NOT EXISTS current (
                    memory_id TEXT PRIMARY KEY,
                    version INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memory_evidence (
                    link_id TEXT PRIMARY KEY,
                    memory_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    evidence_id TEXT,
                    source_id TEXT,
                    relationship TEXT NOT NULL,
                    quote TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS memory_evidence_memory ON memory_evidence(memory_id);

                CREATE TABLE IF NOT EXISTS relations (
                    relation_id TEXT PRIMARY KEY,
                    from_ref TEXT NOT NULL,
                    relation TEXT NOT NULL,
                    to_ref TEXT NOT NULL,
                    detail TEXT,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS relations_from ON relations(from_ref);

                -- R21: an explicit disagreement between two independently sourced
                -- claims under the same conditions. Both claims are retained; this
                -- row records the conflict and its resolution state.
                CREATE TABLE IF NOT EXISTS contradictions (
                    contradiction_id TEXT PRIMARY KEY,
                    subject_id TEXT NOT NULL,
                    predicate TEXT NOT NULL,
                    condition TEXT NOT NULL,
                    status TEXT NOT NULL,
                    claims TEXT NOT NULL,
                    resolution TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS contradictions_subject ON contradictions(subject_id);

                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id TEXT,
                    version INTEGER,
                    action TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    detail TEXT,
                    at REAL NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS record_fts USING fts5(
                    memory_id UNINDEXED, text, tokenize='unicode61'
                );
                """
            )
            if connection.execute("SELECT version FROM memory_schema").fetchone() is None:
                connection.execute("INSERT INTO memory_schema(version) VALUES(?)", (SCHEMA_VERSION,))

    # ── entities ─────────────────────────────────────────────────────────
    def resolve_entity(self, canonical_name: str, entity_type: str,
                       aliases: Sequence[str] = ()) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM entities WHERE canonical_name=? AND entity_type=?",
                (canonical_name, entity_type)).fetchone()
            if row:
                known = set(json.loads(row["aliases"]))
                merged = sorted(known | set(aliases))
                if merged != sorted(known):
                    connection.execute("UPDATE entities SET aliases=? WHERE entity_id=?",
                                       (json.dumps(merged), row["entity_id"]))
                return {**dict(row), "aliases": merged}
            entity_id = new_id("entity")
            aliases_json = json.dumps(sorted(set(aliases)))
            connection.execute(
                "INSERT INTO entities(entity_id,canonical_name,entity_type,aliases,created_at) "
                "VALUES(?,?,?,?,?)",
                (entity_id, canonical_name, entity_type, aliases_json, self.clock()))
        return {"entity_id": entity_id, "canonical_name": canonical_name,
                "entity_type": entity_type, "aliases": sorted(set(aliases))}

    def entities(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM entities ORDER BY canonical_name").fetchall()
        return [{**dict(row), "aliases": json.loads(row["aliases"])} for row in rows]

    def entity_candidates(self, name: str) -> list[dict[str, Any]]:
        """Entities whose canonical name or alias matches, for ambiguity review."""
        lowered = name.strip().lower()
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM entities").fetchall()
        matches = []
        for row in rows:
            aliases = [alias.lower() for alias in json.loads(row["aliases"])]
            if row["canonical_name"].lower() == lowered or lowered in aliases:
                matches.append({**dict(row), "aliases": json.loads(row["aliases"])})
        return matches

    # ── records ──────────────────────────────────────────────────────────
    def write_version(self, *, memory_type: str, subject: Mapping[str, Any],
                      predicate: str, object_value: Mapping[str, Any],
                      validity: Mapping[str, Any], epistemic: Mapping[str, Any],
                      provenance: Mapping[str, Any], lifecycle: Mapping[str, Any],
                      identity_key: str, search_text: str,
                      memory_id: str | None = None, version: int | None = None) -> dict[str, Any]:
        memory_id = memory_id or new_id("memory")
        with self._connect() as connection:
            if version is None:
                row = connection.execute(
                    "SELECT MAX(version) AS v FROM records WHERE memory_id=?", (memory_id,)).fetchone()
                version = int(row["v"] or 0) + 1
            payload = {"memory_type": memory_type, "subject": dict(subject),
                       "predicate": predicate, "object": dict(object_value),
                       "validity": dict(validity), "epistemic": dict(epistemic),
                       "provenance": dict(provenance), "lifecycle": dict(lifecycle),
                       "version": version, "memory_id": memory_id}
            record_sha = sha256_json(payload)
            connection.execute(
                "INSERT INTO records(memory_id,version,memory_type,subject,predicate,object,"
                "validity,epistemic,provenance,lifecycle,identity_key,text,record_sha256,"
                "recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (memory_id, version, memory_type, json.dumps(dict(subject), sort_keys=True),
                 predicate, json.dumps(dict(object_value), sort_keys=True),
                 json.dumps(dict(validity), sort_keys=True),
                 json.dumps(dict(epistemic), sort_keys=True),
                 json.dumps(dict(provenance), sort_keys=True),
                 json.dumps(dict(lifecycle), sort_keys=True), identity_key, search_text,
                 record_sha, self.clock()))
            connection.execute("INSERT OR REPLACE INTO current(memory_id,version) VALUES(?,?)",
                               (memory_id, version))
            connection.execute(
                "INSERT INTO record_fts(memory_id,text) VALUES(?,?)", (memory_id, search_text))
        return {"memory_id": memory_id, "version": version, "record_sha256": record_sha}

    def link_evidence(self, memory_id: str, version: int, items: Sequence[Mapping[str, Any]]) -> int:
        written = 0
        with self._connect() as connection:
            for item in items:
                connection.execute(
                    "INSERT INTO memory_evidence(link_id,memory_id,version,evidence_id,source_id,"
                    "relationship,quote,content_sha256,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (new_id("mlink"), memory_id, version, item.get("evidence_id"),
                     item.get("source_id"), item.get("relationship", "supports"),
                     str(item.get("quote", "")), str(item.get("content_sha256", "")),
                     self.clock()))
                written += 1
        return written

    def relate(self, from_ref: str, relation: str, to_ref: str,
               detail: Mapping[str, Any] | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO relations(relation_id,from_ref,relation,to_ref,detail,created_at) "
                "VALUES(?,?,?,?,?,?)",
                (new_id("rel"), from_ref, relation, to_ref,
                 json.dumps(dict(detail), sort_keys=True) if detail else None, self.clock()))

    # ── contradictions (R21) ─────────────────────────────────────────────
    def open_contradiction(self, *, subject_id: str, predicate: str,
                           condition: Mapping[str, Any] | None,
                           claims: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
        contradiction_id = new_id("contradiction")
        now = self.clock()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO contradictions(contradiction_id,subject_id,predicate,condition,"
                "status,claims,resolution,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                (contradiction_id, subject_id, predicate,
                 json.dumps(dict(condition or {}), sort_keys=True), "unresolved",
                 json.dumps([dict(claim) for claim in claims], sort_keys=True), None,
                 now, now))
        return self.contradiction(contradiction_id)  # type: ignore[return-value]

    def contradiction(self, contradiction_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM contradictions WHERE contradiction_id=?",
                                     (contradiction_id,)).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["condition"] = json.loads(record["condition"] or "{}")
        record["claims"] = json.loads(record["claims"] or "[]")
        record["resolution"] = json.loads(record["resolution"]) if record["resolution"] else None
        return record

    def contradictions(self, *, status: str | None = None,
                       limit: int = 50) -> list[dict[str, Any]]:
        sql = "SELECT contradiction_id FROM contradictions"
        parameters: list[Any] = []
        if status:
            sql += " WHERE status=?"
            parameters.append(status)
        sql += " ORDER BY created_at DESC LIMIT ?"
        parameters.append(max(1, min(int(limit), 200)))
        with self._connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        return [record for record in (self.contradiction(row["contradiction_id"])
                                      for row in rows) if record]

    def resolve_contradiction(self, contradiction_id: str, *, resolution: Mapping[str, Any],
                              status: str = "resolved") -> dict[str, Any] | None:
        now = self.clock()
        with self._connect() as connection:
            connection.execute("UPDATE contradictions SET status=?, resolution=?, updated_at=? "
                               "WHERE contradiction_id=?",
                               (status, json.dumps(dict(resolution), sort_keys=True), now,
                                contradiction_id))
        return self.contradiction(contradiction_id)

    def relations(self, ref: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM relations WHERE from_ref=? OR to_ref=? ORDER BY created_at",
                (ref, ref)).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None}
                for row in rows]

    def event(self, action: str, *, memory_id: str | None = None, version: int | None = None,
              actor: str = "core", detail: Mapping[str, Any] | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO events(memory_id,version,action,actor,detail,at) VALUES(?,?,?,?,?,?)",
                (memory_id, version, action, actor,
                 json.dumps(dict(detail), sort_keys=True) if detail else None, self.clock()))

    def events(self, memory_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._connect() as connection:
            if memory_id:
                rows = connection.execute(
                    "SELECT * FROM events WHERE memory_id=? ORDER BY seq DESC LIMIT ?",
                    (memory_id, limit)).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM events ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None}
                for row in rows]

    def get(self, memory_id: str, version: int | None = None) -> dict[str, Any] | None:
        with self._connect() as connection:
            if version is None:
                pointer = connection.execute(
                    "SELECT version FROM current WHERE memory_id=?", (memory_id,)).fetchone()
                if pointer is None:
                    return None
                version = int(pointer["version"])
            row = connection.execute(
                "SELECT * FROM records WHERE memory_id=? AND version=?",
                (memory_id, version)).fetchone()
            if row is None:
                return None
            links = connection.execute(
                "SELECT * FROM memory_evidence WHERE memory_id=? AND version=?",
                (memory_id, version)).fetchall()
        return self._hydrate(dict(row), [dict(link) for link in links])

    def history(self, memory_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM records WHERE memory_id=? ORDER BY version", (memory_id,)).fetchall()
            version_links = {}
            for link in connection.execute(
                    "SELECT * FROM memory_evidence WHERE memory_id=?", (memory_id,)).fetchall():
                version_links.setdefault(link["version"], []).append(dict(link))
        return [self._hydrate(dict(row), version_links.get(row["version"], [])) for row in rows]

    def _hydrate(self, row: dict[str, Any], links: list[dict[str, Any]]) -> dict[str, Any]:
        return {
            "contract": "niblit.memory-record/1",
            "memory_id": row["memory_id"],
            "version": row["version"],
            "memory_type": row["memory_type"],
            "subject": json.loads(row["subject"]),
            "predicate": row["predicate"],
            "object": json.loads(row["object"]),
            "validity": json.loads(row["validity"]),
            "epistemic_status": json.loads(row["epistemic"]),
            "provenance": json.loads(row["provenance"]),
            "lifecycle": json.loads(row["lifecycle"]),
            "record_sha256": row["record_sha256"],
            "recorded_at": row["recorded_at"],
            "evidence": links,
        }

    def set_lifecycle(self, memory_id: str, version: int, **changes: Any) -> dict[str, Any] | None:
        record = self.get(memory_id, version)
        if record is None:
            return None
        lifecycle = {**record["lifecycle"], **changes}
        with self._connect() as connection:
            connection.execute(
                "UPDATE records SET lifecycle=? WHERE memory_id=? AND version=?",
                (json.dumps(lifecycle, sort_keys=True), memory_id, version))
        return self.get(memory_id, version)

    def search(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        from modules.internet.store import _fts_query

        expression = _fts_query(query)
        if not expression:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT memory_id, bm25(record_fts) AS rank FROM record_fts "
                "WHERE record_fts MATCH ? ORDER BY rank LIMIT ?",
                (expression, max(1, min(int(limit), 100)))).fetchall()
        results, seen = [], set()
        for row in rows:
            if row["memory_id"] in seen:
                continue
            record = self.get(row["memory_id"])
            if record:
                seen.add(row["memory_id"])
                record["retrieval"] = {"mode": "lexical", "lexical_rank": row["rank"]}
                results.append(record)
        return results

    def search_versions(self, query: str, *, limit: int = 40) -> list[dict[str, Any]]:
        """Every stored version whose memory matches, newest version first.

        Used when a caller explicitly asks for a non-active lifecycle status;
        the default retrieval path deliberately searches only current records.
        """
        from modules.internet.store import _fts_query

        expression = _fts_query(query)
        if not expression:
            return []
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT memory_id FROM record_fts WHERE record_fts MATCH ? "
                "ORDER BY bm25(record_fts) LIMIT ?",
                (expression, max(1, min(int(limit) * 4, 400)))).fetchall()
        ids: list[str] = []
        for row in rows:
            if row["memory_id"] not in ids:
                ids.append(row["memory_id"])
            if len(ids) >= max(1, min(int(limit), 100)):
                break
        records: list[dict[str, Any]] = []
        for memory_id in ids:
            records.extend(reversed(self.history(memory_id)))
        return records

    def all_types(self) -> dict[str, int]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT memory_type, COUNT(*) AS n FROM records GROUP BY memory_type").fetchall()
        return {row["memory_type"]: row["n"] for row in rows}

    def due(self, before: float | None = None) -> list[dict[str, Any]]:
        """Prospective/working records whose obligation time has arrived.

        This is a query, not a scheduler: Core's existing scheduler decides when
        to act. Duplicating a scheduler here would create a second source of
        truth for time-based work.
        """
        cutoff = before if before is not None else self.clock()
        with self._connect() as connection:
            rows = connection.execute("SELECT memory_id FROM current").fetchall()
        found = []
        for row in rows:
            record = self.get(row["memory_id"])
            if not record:
                continue
            if record["memory_type"] not in ("prospective", "working"):
                continue
            due_at = record["validity"].get("due_at") or record["validity"].get("expires_at")
            if due_at is not None and float(due_at) <= cutoff:
                found.append(record)
        return found

    def purge(self, memory_id: str) -> dict[str, Any]:
        """Delete a memory: records, versions, index rows and evidence links."""
        record = self.get(memory_id)
        with self._connect() as connection:
            versions = connection.execute(
                "SELECT COUNT(*) AS n FROM records WHERE memory_id=?", (memory_id,)).fetchone()["n"]
            links = connection.execute(
                "SELECT COUNT(*) AS n FROM memory_evidence WHERE memory_id=?",
                (memory_id,)).fetchone()["n"]
            contradiction_rows = connection.execute(
                "SELECT contradiction_id FROM contradictions WHERE claims LIKE ?",
                (f"%{memory_id}%",)).fetchall()
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM record_fts WHERE memory_id=?", (memory_id,))
            connection.execute("DELETE FROM memory_evidence WHERE memory_id=?", (memory_id,))
            connection.execute("DELETE FROM records WHERE memory_id=?", (memory_id,))
            connection.execute("DELETE FROM current WHERE memory_id=?", (memory_id,))
            for row in contradiction_rows:
                connection.execute("DELETE FROM contradictions WHERE contradiction_id=?",
                                   (row["contradiction_id"],))
        self.event("delete", memory_id=memory_id, detail={
            "versions_removed": versions, "evidence_links_removed": links,
            "vector_store": "not_used", "replicas": "none",
            "note": "research evidence that originated this memory is not deleted by this "
                    "operation; it is a separate retained record"})
        return {"memory_id": memory_id, "existed": record is not None,
                "versions_removed": versions, "evidence_links_removed": links,
                "contradictions_removed": len(contradiction_rows),
                "index": "record_fts purged", "vectors": "not_used", "replicas": "none",
                "retained_elsewhere": ["internet research evidence (separate retention)"]}


__all__ = ["LIFECYCLE_STATUSES", "MEMORY_TYPES", "MemoryStore", "MemoryStoreError",
           "default_path", "new_id", "sha256_json"]
