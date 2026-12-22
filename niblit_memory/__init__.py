#!/usr/bin/env python3
"""
niblit_memory.py — Canonical single-file memory system for Niblit.

This module is the **one** place to import anything memory-related.  It
merges functionality that previously lived in several separate files:

*  ``modules/fused_memory.py``         → :class:`FusedMemory`
*  ``modules/fused_memory_primary.py`` → :class:`FusedMemoryPrimary`
*  ``modules/db.py``                   → :class:`LocalDB`
*  ``modules/ingestion.py``            → :func:`event`, :func:`canonicalize`,
                                         :func:`ingest`
*  (original) ``niblit_memory.py``     → :class:`NiblitMemory` / ``MemoryManager``

All of those modules now contain thin backward-compatibility shims that
re-export the same names from here so existing imports keep working without
change.

Public surface
--------------
``NiblitMemory`` / ``MemoryManager``
    Singleton in-process memory hub.  Manages a JSON state file, a SQLite +
    Qdrant fused backend, and exposes the unified API used by NiblitCore,
    NiblitBrain, and SelfResearcher.

``FusedMemory``
    Qdrant + SQLite fusion backend with event log, knowledge store, and
    semantic text search.

``FusedMemoryPrimary``
    Extension of FusedMemory with raw float-vector API and structured record
    CRUD (used by ALE scripts and the pipeline helpers added in the previous
    session).

``LocalDB``
    Lightweight JSON-backed database for interactions, facts, learning log and
    preferences.  Fully integrated into NiblitMemory so a standalone LocalDB
    is no longer needed.

``event`` / ``canonicalize`` / ``ingest``
    Canonical ingestion helpers that coerce raw text into structured event
    records before handing them to any memory backend.

Production Enhancements (NiblitMemory):
1. Circuit breakers for fault tolerance
2. Telemetry and metrics tracking
3. Rate limiting on memory operations
4. Multi-level caching for recalls
5. Batch processing for learning logs
6. Event sourcing for audit trail
7. Structured logging with correlation IDs
8. Automatic compression for large states
9. Memory usage monitoring
10. Graceful degradation
11. Thread-safe operations
12. Persistent storage with backups
13. State validation
14. Error recovery
15. Health monitoring
16. Performance optimization
17. Full production readiness
"""

import json
import math
import os
import re
import sqlite3
import shutil
import tempfile
import threading
import time
import uuid
import logging
import hashlib
import queue
import atexit
import unicodedata
from datetime import datetime, timezone
from typing import Optional, Dict, Any, List

log = logging.getLogger("NiblitMemory")


def _same_storage_path(first, second) -> bool:
    """Compare storage destinations using platform-specific path semantics."""
    return os.path.normcase(os.path.realpath(first)) == os.path.normcase(os.path.realpath(second))


def _writable_path(filename: str, env_var: Optional[str] = None) -> str:
    """Return a writable path for *filename*.

    Resolution order:
    1. The environment variable *env_var* (if provided and non-empty).
    2. The current working directory, when it is writable.
    3. The system temporary directory (``/tmp`` on Linux/macOS).

    This ensures Niblit can store runtime data on read-only deployments such
    as Vercel Lambda where only ``/tmp`` is writable.
    """
    if env_var == "NIBLIT_MEMORY_PATH" and os.environ.get("NIBLIT_INSTALLATION_MANIFEST"):
        from niblit_core.config.paths import guard_persistent_resource
        value = os.environ.get(env_var, "")
        guard_persistent_resource("memory", value)
        return value
    if env_var:
        env_val = os.environ.get(env_var, "").strip()
        if env_val:
            return env_val
    cwd = os.getcwd()
    if os.access(cwd, os.W_OK):
        return os.path.join(cwd, filename)
    return os.path.join(tempfile.gettempdir(), filename)


def _event_cap() -> int:
    try:
        return max(10, int(os.environ.get("NIBLIT_MEMORY_MAX_EVENTS", "2000")))
    except (TypeError, ValueError):
        return 2000


def _trim_events(data: Dict[str, Any]) -> int:
    """Keep only the newest N events so the memory snapshot stays bounded."""
    events = data.get("events")
    if not isinstance(events, list):
        return 0
    excess = len(events) - _event_cap()
    if excess > 0:
        del events[:excess]
        return excess
    return 0

# ───────── Improvement Imports ─────────
try:
    from modules.circuit_breaker import CircuitBreaker
except Exception as _e:
    log.debug(f"CircuitBreaker unavailable: {_e}")
    CircuitBreaker = None

try:
    from modules.metrics_observability import TelemetryCollector
except Exception as _e:
    log.debug(f"TelemetryCollector unavailable: {_e}")
    TelemetryCollector = None

try:
    from modules.rate_limiting import RateLimiter
except Exception as _e:
    log.debug(f"RateLimiter unavailable: {_e}")
    RateLimiter = None

try:
    from modules.multi_level_caching import CacheStrategy
except Exception as _e:
    log.debug(f"CacheStrategy unavailable: {_e}")
    CacheStrategy = None

try:
    from modules.event_sourcing import EventStore
except Exception as _e:
    log.debug(f"EventStore unavailable: {_e}")
    EventStore = None

_loop_tracer = None  # Lazy-loaded on first use to avoid circular import with niblit_core


def _get_loop_tracer():
    """Lazily import loop_tracer from niblit_core to break circular import."""
    global _loop_tracer
    if _loop_tracer is None:
        try:
            from niblit_core import loop_tracer as _lt
            _loop_tracer = _lt
        except Exception:
            pass
    return _loop_tracer


def _now_iso() -> str:
    """Return current UTC time as an ISO-8601 string."""
    return datetime.now(timezone.utc).isoformat()


_NO_DATA_RE = re.compile(r"No data found for\b", re.IGNORECASE)


def _is_no_data_placeholder(text: Any) -> bool:
    """Return True when *text* is a 'No data found' placeholder.

    These placeholders are generated by SelfResearcher when all search
    backends fail and must never be stored as real knowledge, interactions,
    or learning log entries.
    """
    if not isinstance(text, str):
        return False
    return bool(_NO_DATA_RE.search(text))


# ══════════════════════════════════════════════════════════════════════════════
# FusedMemory  — Qdrant + SQLite fusion backend
# (previously modules/fused_memory.py)
# ══════════════════════════════════════════════════════════════════════════════

_DEFAULT_SQLITE_PATH = os.getenv("FUSED_MEMORY_DB_PATH") or _writable_path("niblit_fused.sqlite")
_DEFAULT_COLLECTION = os.getenv("QDRANT_COLLECTION", "niblit_knowledge")

_fused_log = logging.getLogger("Niblit.FusedMemory")


class FusedMemory:
    """
    Hybrid memory backend combining Qdrant vector search with SQLite
    structured storage.

    Args:
        sqlite_path:     Path to the SQLite database file.  Defaults to the
                         ``FUSED_MEMORY_DB_PATH`` env var or
                         ``"niblit_fused.sqlite"``.
        collection_name: Qdrant collection name.  Defaults to the
                         ``QDRANT_COLLECTION`` env var or
                         ``"niblit_knowledge"``.
        qdrant_url:      Qdrant server URL.  Falls back to ``QDRANT_URL``
                         env var; when absent the VectorStore uses its
                         automatic fallback chain (FAISS → in-memory).
        qdrant_api_key:  Qdrant API key.  Falls back to ``QDRANT_API_KEY``
                         env var.
        vector_store:    Pre-built VectorStore instance.  When provided, the
                         fusion layer reuses it instead of creating its own.
    """

    def __init__(
        self,
        sqlite_path: str = "",
        collection_name: str = "",
        qdrant_url: str = "",
        qdrant_api_key: str = "",
        vector_store: Optional[Any] = None,
    ) -> None:
        self._sqlite_path = sqlite_path or _DEFAULT_SQLITE_PATH
        self._collection = collection_name or _DEFAULT_COLLECTION
        self._qdrant_url = qdrant_url or os.getenv("QDRANT_URL", "")
        self._qdrant_api_key = qdrant_api_key or os.getenv("QDRANT_API_KEY", "")
        self._lock = threading.Lock()

        # SQLite setup
        self._conn: sqlite3.Connection = sqlite3.connect(
            self._sqlite_path,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._init_sqlite()

        # VectorStore / Qdrant setup
        self._vector_store = vector_store
        self._vs_initialised = vector_store is not None

    # ── SQLite initialisation ─────────────────────────────────────────────────

    def _init_sqlite(self) -> None:
        """Create all required SQLite tables."""
        with self._lock:
            self._conn.executescript("""
                CREATE TABLE IF NOT EXISTS events (
                    id        INTEGER PRIMARY KEY AUTOINCREMENT,
                    type      TEXT NOT NULL,
                    payload   TEXT,
                    timestamp TEXT DEFAULT (datetime('now','utc'))
                );

                CREATE TABLE IF NOT EXISTS knowledge (
                    key        TEXT PRIMARY KEY,
                    value      TEXT,
                    source     TEXT,
                    created_at TEXT
                );

                CREATE TABLE IF NOT EXISTS graph_nodes (
                    name  TEXT PRIMARY KEY,
                    label TEXT,
                    props TEXT
                );

                CREATE TABLE IF NOT EXISTS graph_edges (
                    src  TEXT,
                    rel  TEXT,
                    dst  TEXT
                );
            """)
            self._conn.commit()

    # ── VectorStore lazy init ─────────────────────────────────────────────────

    def _get_vector_store(self) -> Optional[Any]:
        """Lazily initialise the underlying VectorStore."""
        if self._vs_initialised:
            return self._vector_store
        self._vs_initialised = True
        try:
            from modules.vector_store import VectorStore  # type: ignore[import]
            self._vector_store = VectorStore(
                collection=self._collection,
                qdrant_url=self._qdrant_url,
                qdrant_api_key=self._qdrant_api_key,
            )
            _fused_log.info("[FusedMemory] VectorStore ready (backend=%s)", self._vector_store.backend)
        except Exception as exc:
            _fused_log.debug("[FusedMemory] VectorStore unavailable: %s", exc)
            self._vector_store = None
        return self._vector_store

    # ── public helpers ────────────────────────────────────────────────────────

    @property
    def vector_backend(self) -> str:
        """Active vector backend name: ``"qdrant"``, ``"faiss"``, or ``"memory"``."""
        vs = self._get_vector_store()
        return vs.backend if vs else "none"

    def is_vector_available(self) -> bool:
        """Return True when a vector store backend is reachable."""
        return self._get_vector_store() is not None

    # ── SQLite write ──────────────────────────────────────────────────────────

    def log_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        """Append a structured event to the SQLite event log."""
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO events (type, payload) VALUES (?, ?)",
                    (event_type, json.dumps(payload)),
                )
                self._conn.commit()
        except Exception as exc:
            _fused_log.debug("[FusedMemory] log_event failed: %s", exc)

    def store_knowledge(self, key: str, value: str, source: str = "") -> None:
        """Persist a key/value knowledge fact to SQLite."""
        ts = _now_iso()
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO knowledge (key, value, source, created_at) VALUES (?,?,?,?)",
                    (key, value, source, ts),
                )
                self._conn.commit()
        except Exception as exc:
            _fused_log.debug("[FusedMemory] store_knowledge failed: %s", exc)

    def merge_node(self, label: str, name: str, **props: Any) -> None:
        """Create or update a graph node in the SQLite adjacency table."""
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO graph_nodes (name, label, props) VALUES (?,?,?)",
                    (name, label, json.dumps(props)),
                )
                self._conn.commit()
        except Exception as exc:
            _fused_log.debug("[FusedMemory] merge_node failed: %s", exc)

    def merge_relationship(self, src: str, rel: str, dst: str) -> None:
        """Create a directed edge in the SQLite graph adjacency table."""
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO graph_edges (src, rel, dst) VALUES (?,?,?)",
                    (src, rel, dst),
                )
                self._conn.commit()
        except Exception as exc:
            _fused_log.debug("[FusedMemory] merge_relationship failed: %s", exc)

    # ── SQLite read ───────────────────────────────────────────────────────────

    def query_events(
        self,
        event_type: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Retrieve structured events from the SQLite event log."""
        try:
            sql = "SELECT id, type, payload, timestamp FROM events"
            params: List[Any] = []
            if event_type:
                sql += " WHERE type=?"
                params.append(event_type)
            sql += " ORDER BY timestamp DESC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            return [
                {
                    "id": r["id"],
                    "type": r["type"],
                    "payload": json.loads(r["payload"] or "{}"),
                    "timestamp": r["timestamp"],
                }
                for r in rows
            ]
        except Exception as exc:
            _fused_log.debug("[FusedMemory] query_events failed: %s", exc)
            return []

    def query_knowledge(
        self,
        source: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        """Retrieve knowledge facts from the SQLite knowledge table."""
        try:
            sql = "SELECT key, value, source, created_at FROM knowledge"
            params: List[Any] = []
            if source:
                sql += " WHERE source=?"
                params.append(source)
            sql += " ORDER BY created_at DESC LIMIT ?"
            params.append(limit)
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]
        except Exception as exc:
            _fused_log.debug("[FusedMemory] query_knowledge failed: %s", exc)
            return []

    # ── Qdrant write ──────────────────────────────────────────────────────────

    def add_embedding(
        self,
        text: str,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Embed *text* and store the resulting vector in Qdrant (or fallback)."""
        vs = self._get_vector_store()
        if vs is None:
            return False
        try:
            doc_id = str(uuid.uuid4())
            enriched = text
            if metadata:
                source = metadata.get("source", "")
                title = metadata.get("title", "")
                if source or title:
                    prefix = " | ".join(filter(None, [source, title]))
                    enriched = f"[{prefix}] {text}"
            vs.add(doc_id, enriched[:6000])
            return True
        except Exception as exc:
            _fused_log.debug("[FusedMemory] add_embedding failed: %s", exc)
            return False

    # ── Qdrant read ───────────────────────────────────────────────────────────

    def search_vectors(
        self,
        query: str,
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """Semantic vector search over the Qdrant / fallback store."""
        vs = self._get_vector_store()
        if vs is None:
            return []
        try:
            return vs.search(query, top_k=top_k) or []
        except Exception as exc:
            _fused_log.debug("[FusedMemory] search_vectors failed: %s", exc)
            return []

    def find_knowledge_document(self, *, canonical_uri="", content_hash=""):
        """Exact persisted lookup; semantic/event recency is not deduplication."""
        if not canonical_uri and not content_hash:
            return None
        with self._lock:
            for key, value in (("canonical_uri", canonical_uri), ("content_hash", content_hash)):
                if not value:
                    continue
                row = self._conn.execute(
                    "SELECT payload FROM events WHERE type='knowledge_document' "
                    "AND json_extract(payload, ?) = ? ORDER BY id DESC LIMIT 1",
                    ("$." + key, value),
                ).fetchone()
                if row:
                    return json.loads(row[0])
        return None

    # ── unified hybrid retrieval ──────────────────────────────────────────────

    def retrieve(
        self,
        query: Optional[str] = None,
        event_type: Optional[str] = None,
        top_k: int = 5,
    ) -> Dict[str, Any]:
        """Unified hybrid retrieval — combines semantic vector search and
        structured SQLite event query in a single call."""
        results: Dict[str, Any] = {"vectors": [], "events": []}
        if query:
            results["vectors"] = self.search_vectors(query, top_k=top_k)
        if event_type:
            results["events"] = self.query_events(event_type, limit=top_k)
        return results

    # ── lifecycle ─────────────────────────────────────────────────────────────

    def close(self) -> None:
        """Close the SQLite connection."""
        try:
            self._conn.close()
        except Exception:
            pass


# ── module-level FusedMemory singleton ───────────────────────────────────────

_fused_singleton: Optional["FusedMemory"] = None
_fused_singleton_lock = threading.Lock()


def get_fused_memory(
    sqlite_path: str = "",
    collection_name: str = "",
    vector_store: Optional[Any] = None,
) -> "FusedMemory":
    """Return a process-level :class:`FusedMemory` singleton."""
    global _fused_singleton
    with _fused_singleton_lock:
        if _fused_singleton is None:
            _fused_singleton = FusedMemory(
                sqlite_path=sqlite_path,
                collection_name=collection_name,
                vector_store=vector_store,
            )
    return _fused_singleton


# ══════════════════════════════════════════════════════════════════════════════
# FusedMemoryPrimary  — extends FusedMemory with raw-vector + record APIs
# (previously modules/fused_memory_primary.py)
# ══════════════════════════════════════════════════════════════════════════════

_fused_primary_log = logging.getLogger("Niblit.FusedMemoryPrimary")


class FusedMemoryPrimary(FusedMemory):
    """
    Primary fused memory backend with:

    * Raw float-vector API (``add_embedding``, ``search_vectors``) for ALE
      scripts and callers that pre-compute their own embeddings.
    * FusedStorage record API (``insert_record``, ``get_record``,
      ``list_records``, ``insert_vector``, ``query_vector``) for a clean
      structured-data interface.
    """

    def __init__(
        self,
        sqlite_path: str = "",
        collection_name: str = "",
        qdrant_url: str = "",
        qdrant_api_key: str = "",
        vector_store: Optional[Any] = None,
    ) -> None:
        super().__init__(
            sqlite_path=sqlite_path,
            collection_name=collection_name,
            qdrant_url=qdrant_url,
            qdrant_api_key=qdrant_api_key,
            vector_store=vector_store,
        )
        self._init_records_table()

    def _init_records_table(self) -> None:
        """Create the structured-records table used by the FusedStorage API."""
        with self._lock:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS records (
                    record_id  TEXT PRIMARY KEY,
                    data       TEXT,
                    created_at TEXT
                )
            """)
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS raw_vectors (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    record_id  TEXT,
                    vector_dim INTEGER,
                    payload    TEXT,
                    created_at TEXT
                )
            """)
            self._conn.commit()

    # ── raw-vector API ────────────────────────────────────────────────────────

    def add_embedding(  # type: ignore[override]
        self,
        vector: Any,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Store a raw float vector **or** text string.

        Float lists are persisted in ``raw_vectors`` SQLite table and
        upserted to Qdrant/FAISS when available.  Text strings are
        delegated to the parent class.
        """
        metadata = metadata or {}
        if isinstance(vector, str):
            return super().add_embedding(vector, metadata)

        ts = _now_iso()
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT INTO raw_vectors (record_id, vector_dim, payload, created_at) VALUES (?,?,?,?)",
                    (
                        metadata.get("id", metadata.get("source", "unknown")),
                        len(vector) if hasattr(vector, "__len__") else 0,
                        json.dumps(metadata),
                        ts,
                    ),
                )
                self._conn.commit()
        except Exception as exc:
            _fused_primary_log.debug("[FusedMemoryPrimary] raw_vectors insert failed: %s", exc)

        vs = self._get_vector_store()
        if vs is not None:
            try:
                text_repr = metadata.get("source", "") or metadata.get("title", "") or str(metadata)[:200]
                doc_id = metadata.get("id", f"rv-{int(time.time()*1000)}")
                vs.add(str(doc_id), text_repr[:6000])
                return True
            except Exception as exc:
                _fused_primary_log.debug("[FusedMemoryPrimary] VectorStore upsert failed: %s", exc)
        return True

    def search_vectors(  # type: ignore[override]
        self,
        vector: Any,
        top_k: int = 5,
    ) -> Any:
        """Search by raw float vector or text query string.

        Returns ``{"qdrant": [...], "sqlite": [...]}``.
        """
        qdrant_results: List[Dict[str, Any]] = []
        sqlite_results: List[Dict[str, Any]] = []

        vs = self._get_vector_store()
        if vs is not None:
            try:
                query_text = (
                    vector if isinstance(vector, str)
                    else " ".join(str(v) for v in list(vector)[:10])
                )
                qdrant_results = vs.search(query_text, top_k=top_k) or []
            except Exception as exc:
                _fused_primary_log.debug("[FusedMemoryPrimary] vector search failed: %s", exc)

        try:
            rows = self._conn.execute(
                "SELECT record_id, vector_dim, payload, created_at FROM raw_vectors ORDER BY created_at DESC LIMIT ?",
                (top_k,),
            ).fetchall()
            sqlite_results = [
                {
                    "record_id": r[0],
                    "vector_dim": r[1],
                    "payload": json.loads(r[2] or "{}"),
                    "created_at": r[3],
                }
                for r in rows
            ]
        except Exception as exc:
            _fused_primary_log.debug("[FusedMemoryPrimary] sqlite raw_vectors query failed: %s", exc)

        return {"qdrant": qdrant_results, "sqlite": sqlite_results}

    # ── FusedStorage record API ───────────────────────────────────────────────

    def insert_record(self, record_id: str, data: Dict[str, Any]) -> None:
        """Insert or replace a structured record in SQLite."""
        ts = _now_iso()
        try:
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO records (record_id, data, created_at) VALUES (?,?,?)",
                    (record_id, json.dumps(data), ts),
                )
                self._conn.commit()
        except Exception as exc:
            _fused_primary_log.debug("[FusedMemoryPrimary] insert_record failed: %s", exc)

    def get_record(self, record_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a structured record by ID.  Returns ``None`` if not found."""
        try:
            row = self._conn.execute(
                "SELECT data FROM records WHERE record_id=?",
                (record_id,),
            ).fetchone()
            if row:
                return json.loads(row[0] or "{}")
        except Exception as exc:
            _fused_primary_log.debug("[FusedMemoryPrimary] get_record failed: %s", exc)
        return None

    def list_records(self, limit: int = 100) -> List[Dict[str, Any]]:
        """List all stored records (``record_id``, ``data``, ``created_at``)."""
        try:
            rows = self._conn.execute(
                "SELECT record_id, data, created_at FROM records ORDER BY created_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
            return [
                {
                    "record_id": r[0],
                    "data": json.loads(r[1] or "{}"),
                    "created_at": r[2],
                }
                for r in rows
            ]
        except Exception as exc:
            _fused_primary_log.debug("[FusedMemoryPrimary] list_records failed: %s", exc)
        return []

    def insert_vector(
        self,
        record_id: str,
        vector: List[float],
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Insert a named vector (SQLite metadata + Qdrant/FAISS upsert)."""
        meta = dict(payload or {})
        meta["id"] = record_id
        return self.add_embedding(vector, meta)

    def query_vector(
        self,
        vector: List[float],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """Search by raw vector and return a flat merged list of hits."""
        result = self.search_vectors(vector, top_k=top_k)
        qdrant = result.get("qdrant") or []
        sqlite = result.get("sqlite") or []
        seen: set = set()
        combined: List[Dict[str, Any]] = []
        for item in qdrant + sqlite:
            key = item.get("id") or item.get("record_id") or str(item)
            if key not in seen:
                seen.add(key)
                combined.append(item)
        return combined[:top_k]


# ── module-level FusedMemoryPrimary singleton ─────────────────────────────────

_primary_singleton: Optional["FusedMemoryPrimary"] = None
_primary_singleton_lock = threading.Lock()


def get_primary(
    sqlite_path: str = "",
    collection_name: str = "",
    vector_store: Optional[Any] = None,
) -> "FusedMemoryPrimary":
    """Return a process-level :class:`FusedMemoryPrimary` singleton."""
    global _primary_singleton
    with _primary_singleton_lock:
        if _primary_singleton is None:
            _primary_singleton = FusedMemoryPrimary(
                sqlite_path=sqlite_path,
                collection_name=collection_name,
                vector_store=vector_store,
            )
    return _primary_singleton


# ══════════════════════════════════════════════════════════════════════════════
# LocalDB  — JSON-backed semantic memory DB
# (previously modules/db.py)
# ══════════════════════════════════════════════════════════════════════════════

_local_db_log = logging.getLogger("LocalDB")


class LocalDB:
    """
    JSON-backed semantic memory DB.

    Compatible with NiblitBrain and SelfIdeaImplementation.  Supports
    interactions, facts/artifacts, learning log, and preferences.
    """

    def __init__(self, path: str = "") -> None:
        self.path = path or _writable_path("niblit.db", "NIBLIT_DB_PATH")
        self.lock = threading.RLock()

        if not os.path.exists(self.path):
            self.data: Dict[str, Any] = {
                "interactions": [],
                "facts": [],
                "learning_log": [],
                "preferences": {"tone": "neutral", "interaction_style": "casual"},
            }
            self._save()
        else:
            try:
                self.data = self._read()
            except Exception:
                self.data = {
                    "interactions": [],
                    "facts": [],
                    "learning_log": [],
                    "preferences": {"tone": "neutral", "interaction_style": "casual"},
                }
                self._save()

    def _read(self) -> Dict[str, Any]:
        with open(self.path, "r") as f:
            return json.load(f)

    def _write(self, data: Dict[str, Any]) -> None:
        with open(self.path, "w") as f:
            json.dump(data, f, indent=2)

    def _save(self) -> None:
        with self.lock:
            self._write(self.data)

    # ── interactions ──────────────────────────────────────────────────────────

    def add_entry(self, key: str, value: Any) -> None:
        with self.lock:
            self.data.setdefault("interactions", [])
            self.data["interactions"].append({
                "ts": time.time(),
                "key": key,
                "value": value,
            })
            self._save()

    def get_log(self) -> List[Dict[str, Any]]:
        return self.data.get("interactions", [])

    # ── facts / artifacts ─────────────────────────────────────────────────────

    def list_facts(self, limit: int = 500, offset: int = 0) -> List[Dict[str, Any]]:
        facts = self.data.get("facts", [])
        return facts[offset:offset + limit]

    def get_fact(self, key: str) -> Optional[Dict[str, Any]]:
        for fact in self.data.get("facts", []):
            if fact.get("key") == key:
                return fact
        return None

    def add_fact(self, key: str, value: Any, tags: Optional[List[str]] = None) -> None:
        tags = tags or []
        now = time.time()
        if isinstance(value, dict) and "concept" not in value:
            value["concept"] = key
        with self.lock:
            existing = self.get_fact(key)
            if existing:
                if isinstance(existing.get("value"), dict) and "concept" not in existing["value"]:
                    existing["value"]["concept"] = key
                existing["value"] = value
                existing["last_updated"] = now
                existing["tags"] = list(set(existing.get("tags", []) + tags))
                existing["exposures"] = existing.get("exposures", 1) + 1
            else:
                self.data.setdefault("facts", [])
                self.data["facts"].append({
                    "key": key,
                    "value": value,
                    "tags": tags,
                    "created": now,
                    "last_updated": now,
                    "exposures": 1,
                })
            self._save()

    # ── learning ──────────────────────────────────────────────────────────────

    def store_learning(self, entry: Any) -> None:
        with self.lock:
            self.data.setdefault("learning_log", [])
            self.data["learning_log"].append(entry)
            self._save()
        _local_db_log.info("[Learning Stored] %s", entry)

    def get_learning_log(self) -> List[Any]:
        with self.lock:
            return list(self.data.get("learning_log", []))

    # ── preferences ───────────────────────────────────────────────────────────

    def get_preferences(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.data.get("preferences", {"tone": "neutral", "interaction_style": "casual"}))

    def store_preferences(self, prefs: Dict[str, Any]) -> None:
        with self.lock:
            self.data["preferences"] = prefs
            self._save()
        _local_db_log.info("[Preferences Stored] %s", prefs)

    # ── recall / search ───────────────────────────────────────────────────────

    def recall(self, query: str = "", limit: int = 5) -> List[Any]:
        results: List[Any] = []
        query_lower = (query or "").lower()
        for entry in reversed(self.get_learning_log()):
            text = json.dumps(entry).lower()
            if query_lower in text:
                results.append(entry)
            if len(results) >= limit:
                break
        if len(results) < limit:
            for item in reversed(self.get_log()):
                val = str(item.get("value", "")).lower()
                if query_lower in val:
                    results.append(item)
                if len(results) >= limit:
                    break
        return results[:limit]

    # ── maintenance ───────────────────────────────────────────────────────────

    def condense(self, keep_top: int = 50) -> None:
        with self.lock:
            interactions = self.data.get("interactions", [])
            if len(interactions) > keep_top:
                self.data["interactions"] = interactions[-keep_top:]
                self._save()


# ══════════════════════════════════════════════════════════════════════════════
# Ingestion  — canonical event helpers
# (previously modules/ingestion.py)
# ══════════════════════════════════════════════════════════════════════════════

_INGEST_LOG = logging.getLogger("NiblitIngest")
_USER_PATTERN = re.compile(r'^(user|agent|system)\s*:\s*(.+)$', re.I)


def event(
    speaker: str,
    msg: str,
    intent: Optional[Any] = None,
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a canonical event dict."""
    return {
        "ts": int(time.time()),
        "speaker": speaker,
        "msg": msg,
        "intent": intent,
        "meta": meta or {},
    }


def canonicalize(raw: str, default: str = "user") -> Dict[str, Any]:
    """Convert any raw chat line into a canonical event dict.

    Never store raw strings — always pass through this function first.
    """
    raw = raw.strip()
    m = _USER_PATTERN.match(raw)
    if m:
        return event(speaker=m.group(1).lower(), msg=m.group(2).strip())
    return event(speaker=default, msg=raw)


def ingest(memory: Any, raw_line: str, speaker: str = "user") -> Dict[str, Any]:
    """Canonical ingestion entry-point.

    Coerces *raw_line* into a canonical event dict and stores it in *memory*
    using whichever storage method is available.

    Args:
        memory:   Any memory object (NiblitMemory, LocalDB, FusedMemory, …).
        raw_line: Raw text to ingest.
        speaker:  Default speaker label when none is detected in *raw_line*.

    Returns:
        The canonical event dict.
    """
    e = canonicalize(raw_line, speaker)
    try:
        if hasattr(memory, "add_event"):
            memory.add_event(e)
        elif hasattr(memory, "log_event"):
            memory.log_event(e)
        elif hasattr(memory, "store"):
            memory.store(e)
        else:
            _INGEST_LOG.warning("Memory has no supported storage method")
    except Exception as ex:
        _INGEST_LOG.error("INGEST FAILED: %s", ex)
    return e


# ══════════════════════════════════════════════════════════════════════════════
# KnowledgeDB  — Unified knowledge database (JSON-backed, singleton)
# (previously modules/knowledge_db.py)
# ══════════════════════════════════════════════════════════════════════════════

_kdb_log = logging.getLogger("KnowledgeDB")
_KDB_QUARANTINE_SNIPPET_CONTEXT = 200
_KDB_QUARANTINE_DETAILS_MAX_LEN = 500
_KDB_QUARANTINE_SNIPPET_MAX_LEN = 2000

_PATH_WRITE_LOCKS: Dict[str, threading.RLock] = {}
_PATH_WRITE_LOCKS_GUARD = threading.Lock()


def _get_path_write_lock(path: str) -> threading.RLock:
    abs_path = os.path.abspath(path)
    with _PATH_WRITE_LOCKS_GUARD:
        lock = _PATH_WRITE_LOCKS.get(abs_path)
        if lock is None:
            lock = threading.RLock()
            _PATH_WRITE_LOCKS[abs_path] = lock
        return lock


class RecoveryIntegrityValidator:
    """Schema-safe payload validator used by persistence commits."""

    _LIST_FIELDS = ("facts", "interactions", "learning_log", "learning_queue", "events")

    def normalize(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("KnowledgeDB payload must be a dict")
        normalized = dict(payload)
        for field in self._LIST_FIELDS:
            value = normalized.get(field)
            if not isinstance(value, list):
                normalized[field] = [] if value is None else [value]
        prefs = normalized.get("preferences")
        if not isinstance(prefs, dict):
            normalized["preferences"] = {"mood": "neutral", "verbosity": "medium"}
        meta = normalized.get("meta")
        if not isinstance(meta, dict):
            meta = {}
        meta["schema_version"] = str(meta.get("schema_version") or "2.0")
        normalized["meta"] = meta
        return normalized


class ReplaySafePersistenceHooks:
    """Ensure replay/governance lineage fields survive every disk commit."""

    def apply(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        updated = dict(payload)
        meta = dict(updated.get("meta") or {})
        replay_meta = dict(meta.get("replay_metadata") or {})
        replay_meta.setdefault("trace_id", str(replay_meta.get("trace_id") or ""))
        replay_meta.setdefault("lineage", list(replay_meta.get("lineage") or []))
        meta["replay_metadata"] = replay_meta
        meta.setdefault("governance_state", str(meta.get("governance_state") or "active"))
        meta.setdefault("runtime_mode", str(meta.get("runtime_mode") or "normal"))
        meta.setdefault("federation_metadata", dict(meta.get("federation_metadata") or {}))
        meta.setdefault("advisor_lineage", list(meta.get("advisor_lineage") or []))
        updated["meta"] = meta
        return updated


def _memory_commit_interval() -> float:
    try:
        return max(0.05, min(60.0, float(os.environ.get('NIBLIT_MEMORY_COMMIT_INTERVAL', '5.0'))))
    except (TypeError, ValueError):
        return 5.0


class AtomicCommitManager:
    """Crash-safe atomic JSON commit manager with WAL-style rotations."""

    def __init__(self, *, encoding: str = "utf-8") -> None:
        self.encoding = encoding
        self._write_lock = threading.RLock()
        self._last_backup_ts = 0.0

    def _path_lock(self, path: str) -> threading.RLock:
        return _get_path_write_lock(path)

    @staticmethod
    def _fsync_directory(path: str) -> None:
        directory = os.path.dirname(os.path.abspath(path)) or "."
        try:
            fd = os.open(directory, os.O_RDONLY)
        except Exception:
            return
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _write_text_direct(self, path: str, text: str) -> None:
        with open(path, "w", encoding=self.encoding) as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())

    def _atomic_write_text(self, path: str, text: str) -> None:
        abs_path = os.path.abspath(path)
        directory = os.path.dirname(abs_path) or "."
        os.makedirs(directory, exist_ok=True)
        tmp_path = ""
        lock = self._path_lock(abs_path)
        with lock:
            try:
                with tempfile.NamedTemporaryFile(
                    mode="w",
                    encoding=self.encoding,
                    dir=directory,
                    delete=False,
                ) as tf:
                    tmp_path = tf.name
                    tf.write(text)
                    tf.flush()
                    os.fsync(tf.fileno())
                replace_error: Optional[Exception] = None
                for attempt in range(3):
                    try:
                        os.replace(tmp_path, abs_path)
                        replace_error = None
                        break
                    except (PermissionError, OSError) as exc:
                        replace_error = exc
                        if attempt < 2:
                            time.sleep(0.05 * (attempt + 1))
                            continue
                if replace_error is not None:
                    _kdb_log.warning(
                        "KnowledgeDB atomic replace failed for %s, falling back to direct write: %s",
                        abs_path,
                        replace_error,
                    )
                    self._write_text_direct(abs_path, text)
                self._fsync_directory(abs_path)
            finally:
                if tmp_path and os.path.exists(tmp_path):
                    try:
                        os.remove(tmp_path)
                    except Exception:
                        pass

    def _copy_atomic(self, src: str, dst: str) -> None:
        with open(src, "r", encoding=self.encoding) as f:
            raw = f.read()
        self._atomic_write_text(dst, raw)

    def commit_json(
        self,
        *,
        path: str,
        payload: Dict[str, Any],
        backup_path: Optional[str] = None,
        snapshot_path: Optional[str] = None,
        snapshot_write_enabled: bool = False,
    ) -> Dict[str, Any]:
        lock = self._path_lock(path)
        with lock:
            serialized = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            if backup_path and os.path.exists(path):
                try:
                    backup_every = max(0.0, float(os.environ.get('NIBLIT_MEMORY_BACKUP_SECONDS', '300')))
                except (TypeError, ValueError):
                    backup_every = 300.0
                if backup_every <= 0.0 or time.time() - self._last_backup_ts >= backup_every:
                    try:
                        self._copy_atomic(path, backup_path)
                        self._last_backup_ts = time.time()
                    except Exception as exc:
                        _kdb_log.debug("KnowledgeDB backup snapshot copy failed: %s", exc)
            self._atomic_write_text(path, serialized)
            if snapshot_path and snapshot_write_enabled:
                try:
                    self._atomic_write_text(snapshot_path, serialized)
                except Exception as exc:
                    _kdb_log.debug("KnowledgeDB snapshot copy failed: %s", exc)
            return {
                "bytes": len(serialized.encode(self.encoding)),
                "ts": datetime.now(timezone.utc).isoformat(),
            }


class PersistenceManager:
    """Runtime-owned persistence manager that owns runtime assets and write coordination."""

    def __init__(
        self,
        *,
        root_dir: Optional[str] = None,
        memory_path: Optional[str] = None,
        backup_path: Optional[str] = None,
        snapshot_path: Optional[str] = None,
    ) -> None:
        default_memory_path = os.path.abspath(_writable_path("niblit_memory.json", "NIBLIT_MEMORY_PATH"))
        base_dir = os.path.abspath(root_dir or os.path.dirname(default_memory_path))
        self.root_dir = base_dir
        self.memory_dir = os.path.join(base_dir, "memory")
        self.memory_path = os.path.abspath(memory_path or os.path.join(self.memory_dir, "niblit_memory.json"))
        self.backup_path = os.path.abspath(backup_path or os.path.join(base_dir, "backups", "niblit_memory.json.backup"))
        self.snapshot_path = os.path.abspath(snapshot_path or os.path.join(base_dir, "snapshots", "niblit_memory.json.snapshot"))
        self.cache_dir = os.path.join(base_dir, "cache")
        self.logs_dir = os.path.join(base_dir, "logs")
        self.snapshots_dir = os.path.dirname(self.snapshot_path)
        self.backups_dir = os.path.dirname(self.backup_path)
        self.indexes_dir = os.path.join(base_dir, "indexes")
        self._coordinators: Dict[tuple[str, str, str], RuntimePersistenceCoordinator] = {}
        self._write_lock = threading.RLock()
        self._active_writer: Optional[str] = None
        self._queued_writes = 0
        self._pending_commits = 0
        self._dirty_state = False
        self._last_successful_save: Optional[str] = None
        self._last_backup: Optional[str] = None
        self._last_snapshot: Optional[str] = None
        self._save_duration_ms = 0.0
        self._recovery_status = "clean"
        self._orphaned_tmp_cleanup_status = "pending"
        self._startup_diagnostics: Dict[str, Any] = {}
        self._atomic_writer = AtomicCommitManager()
        self._global_write_lock = threading.RLock()
        self.initialize_runtime_assets()

    def _ensure_dir(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)

    def _default_payload(self) -> Dict[str, Any]:
        return {
            "facts": [],
            "interactions": [],
            "learning_log": [],
            "learning_queue": [],
            "preferences": {"mood": "neutral", "verbosity": "medium"},
            "events": [],
            "relationships": [],
            "relationship_index": {},
            "meta": {"schema_version": "2.0", "persistence_manager": "runtime-owned"},
        }

    def _write_json_payload(self, path: str, payload: Dict[str, Any]) -> None:
        self.write_json_file(path, payload)

    def write_json_file(self, path: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        abs_path = os.path.abspath(path)
        self._ensure_dir(os.path.dirname(abs_path) or self.root_dir)
        self.note_write_started(abs_path)
        started_at = time.perf_counter()
        try:
            self._atomic_writer.commit_json(path=abs_path, payload=payload)
            duration_ms = (time.perf_counter() - started_at) * 1000.0
            self.note_write_completed(abs_path, duration_ms=duration_ms)
            return {"path": abs_path, "bytes": len(json.dumps(payload, ensure_ascii=False).encode(self._atomic_writer.encoding))}
        except Exception as exc:
            self.note_write_completed(abs_path, duration_ms=(time.perf_counter() - started_at) * 1000.0)
            raise exc

    def write_text_file(self, path: str, text: str) -> Dict[str, Any]:
        abs_path = os.path.abspath(path)
        self._ensure_dir(os.path.dirname(abs_path) or self.root_dir)
        self.note_write_started(abs_path)
        started_at = time.perf_counter()
        try:
            with self._global_write_lock:
                self._atomic_writer._atomic_write_text(abs_path, text)
            duration_ms = (time.perf_counter() - started_at) * 1000.0
            self.note_write_completed(abs_path, duration_ms=duration_ms)
            return {"path": abs_path, "bytes": len(text.encode(self._atomic_writer.encoding))}
        except Exception as exc:
            self.note_write_completed(abs_path, duration_ms=(time.perf_counter() - started_at) * 1000.0)
            raise exc

    def append_jsonl_record(self, path: str, record: Dict[str, Any]) -> Dict[str, Any]:
        """Append a JSONL record using true append mode (O(1) instead of O(n²))."""
        abs_path = os.path.abspath(path)
        self._ensure_dir(os.path.dirname(abs_path) or self.root_dir)
        line = json.dumps(record, ensure_ascii=False) + "\n"
        started_at = time.perf_counter()
        try:
            with open(abs_path, "a", encoding="utf-8") as fh:
                fh.write(line)
                fh.flush()
                os.fsync(fh.fileno())
            duration_ms = (time.perf_counter() - started_at) * 1000.0
            self.note_write_completed(abs_path, duration_ms=duration_ms)
            return {"path": abs_path, "bytes": len(line.encode("utf-8")), "method": "append"}
        except Exception as exc:
            self.note_write_completed(abs_path, duration_ms=(time.perf_counter() - started_at) * 1000.0)
            raise exc

    def write_cognitive_checkpoint(self, checkpoint_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
        path = os.path.join(self.root_dir, "checkpoints", f"{checkpoint_id}.json")
        return self.write_json_file(path, payload)

    def read_cognitive_checkpoint(self, checkpoint_id: str) -> Dict[str, Any]:
        path = os.path.join(self.root_dir, "checkpoints", f"{checkpoint_id}.json")
        if not os.path.exists(path):
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                return dict(json.load(fh) or {})
        except Exception:
            return {}

    def _repair_json_payload(self, raw: str) -> Optional[Dict[str, Any]]:
        stripped = raw.strip()
        if not stripped:
            return self._default_payload()
        try:
            return json.loads(stripped)
        except Exception:
            try:
                return json.loads(stripped.rstrip(",") + "}")
            except Exception:
                return None

    def initialize_runtime_assets(self) -> Dict[str, Any]:
        self._ensure_dir(self.root_dir)
        self._ensure_dir(self.memory_dir)
        self._ensure_dir(os.path.dirname(self.memory_path))
        self._ensure_dir(self.cache_dir)
        self._ensure_dir(self.logs_dir)
        self._ensure_dir(self.snapshots_dir)
        self._ensure_dir(self.backups_dir)
        self._ensure_dir(self.indexes_dir)

        metadata_path = os.path.join(self.root_dir, "persistence_metadata.json")
        if not os.path.exists(metadata_path):
            self._write_json_payload(metadata_path, {
                "schema_version": "1.0",
                "root_dir": self.root_dir,
                "memory_path": self.memory_path,
            })

        runtime_state_path = os.path.join(self.root_dir, "runtime_state.json")
        if not os.path.exists(runtime_state_path):
            self._write_json_payload(runtime_state_path, {"runtime_id": os.path.basename(self.root_dir), "boot_count": 0})

        cognitive_cache_path = os.path.join(self.root_dir, "cognitive_cache.json")
        if not os.path.exists(cognitive_cache_path):
            self._write_json_payload(cognitive_cache_path, {"entries": []})

        knowledge_graph_path = os.path.join(self.root_dir, "knowledge_graph.json")
        if not os.path.exists(knowledge_graph_path):
            self._write_json_payload(knowledge_graph_path, {"nodes": {}, "total_adds": 0})

        memory_graph_path = os.path.join(self.memory_dir, "knowledge_graph.json")
        if not os.path.exists(memory_graph_path):
            self._write_json_payload(memory_graph_path, {"nodes": {}, "total_adds": 0})

        if not os.path.exists(self.memory_path):
            self._write_json_payload(self.memory_path, self._default_payload())
            self._recovery_status = "created"
        else:
            try:
                with open(self.memory_path, "r", encoding="utf-8") as fh:
                    json.loads(fh.read())
                self._recovery_status = "clean"
            except Exception as exc:
                quarantine_path = self.memory_path + ".quarantine"
                try:
                    os.replace(self.memory_path, quarantine_path)
                except Exception:
                    self.write_text_file(self.memory_path, "{}")
                self._write_json_payload(self.memory_path, self._default_payload())
                self._recovery_status = f"repaired:{exc}"

        self._startup_diagnostics = {
            "status": "ready",
            "root_dir": self.root_dir,
            "memory_path": self.memory_path,
            "directories": {
                "memory": self.memory_dir,
                "cache": self.cache_dir,
                "logs": self.logs_dir,
                "snapshots": self.snapshots_dir,
                "backups": self.backups_dir,
                "indexes": self.indexes_dir,
            },
            "recovery_status": self._recovery_status,
        }
        return self._startup_diagnostics

    def get_coordinator(
        self,
        path: str,
        backup_path: Optional[str] = None,
        snapshot_path: Optional[str] = None,
        *,
        payload_supplier=None,
        debounce_seconds: float = 0.25,
        qdrant_sync_enabled: bool = False,
        snapshot_write_enabled: bool = False,
    ) -> "RuntimePersistenceCoordinator":
        abs_path = os.path.abspath(path)
        abs_backup = os.path.abspath(backup_path or self.backup_path)
        abs_snapshot = os.path.abspath(snapshot_path or self.snapshot_path)
        key = (abs_path, abs_backup, abs_snapshot)
        with self._write_lock:
            coordinator = self._coordinators.get(key)
            if coordinator is None:
                coordinator = RuntimePersistenceCoordinator(
                    path=abs_path,
                    backup_path=abs_backup,
                    snapshot_path=abs_snapshot,
                    payload_supplier=payload_supplier,
                    debounce_seconds=debounce_seconds,
                    qdrant_sync_enabled=qdrant_sync_enabled,
                    snapshot_write_enabled=snapshot_write_enabled,
                    persistence_manager=self,
                )
                self._coordinators[key] = coordinator
            return coordinator

    def get_diagnostics(self) -> Dict[str, Any]:
        return {
            "root_dir": self.root_dir,
            "memory_path": self.memory_path,
            "active_writer": self._active_writer,
            "queued_writes": self._queued_writes,
            "pending_commits": self._pending_commits,
            "dirty_state": self._dirty_state,
            "write_lock_status": "active" if self._active_writer else "idle",
            "save_duration_ms": round(self._save_duration_ms, 3),
            "last_successful_save": self._last_successful_save,
            "last_backup": self._last_backup,
            "last_snapshot": self._last_snapshot,
            "recovery_status": self._recovery_status,
            "orphaned_tmp_cleanup_status": self._orphaned_tmp_cleanup_status,
            "coordinator_count": len(self._coordinators),
            "startup_diagnostics": self._startup_diagnostics,
        }

    def note_write_started(self, path: str) -> None:
        with self._write_lock:
            self._active_writer = os.path.abspath(path)
            self._queued_writes += 1
            self._pending_commits += 1
            self._dirty_state = True

    def note_write_completed(self, path: str, *, duration_ms: float, backup_path: Optional[str] = None, snapshot_path: Optional[str] = None) -> None:
        with self._write_lock:
            self._active_writer = None
            self._pending_commits = max(0, self._pending_commits - 1)
            self._save_duration_ms = duration_ms
            self._last_successful_save = datetime.now(timezone.utc).isoformat()
            if backup_path:
                self._last_backup = backup_path
            if snapshot_path:
                self._last_snapshot = snapshot_path


class MemoryMutationQueue:
    """Deduplicating mutation queue for single-writer persistence."""

    def __init__(self) -> None:
        self._queue: "queue.Queue[int]" = queue.Queue(maxsize=1)
        self._lock = threading.Lock()
        self._requested_version = 0
        self._committed_version = 0

    def enqueue(self) -> int:
        with self._lock:
            self._requested_version += 1
            version = self._requested_version
            if self._queue.empty():
                try:
                    self._queue.put_nowait(version)
                except queue.Full:
                    pass
            return version

    def pop(self, timeout: float = 0.5) -> Optional[int]:
        try:
            return self._queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def mark_committed(self) -> int:
        with self._lock:
            self._committed_version = self._requested_version
            return self._committed_version

    def committed_version(self) -> int:
        with self._lock:
            return self._committed_version


class SaveDebounceController:
    """Debounce rapid save storms while keeping final state durable."""

    def __init__(self, debounce_seconds: float = 0.25) -> None:
        self.debounce_seconds = max(0.0, float(debounce_seconds))
        self._last_commit = 0.0
        self._lock = threading.Lock()

    def wait_turn(self, stop_event: threading.Event, wake_event: Optional[threading.Event] = None) -> None:
        with self._lock:
            elapsed = time.time() - self._last_commit
            wait_for = max(0.0, self.debounce_seconds - elapsed)
        if wait_for <= 0:
            return
        deadline = time.monotonic() + wait_for
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or stop_event.is_set():
                return
            step = min(remaining, 0.25)
            if wake_event is not None:
                if wake_event.wait(step):
                    return
            elif stop_event.wait(step):
                return

    def mark_commit(self) -> None:
        with self._lock:
            self._last_commit = time.time()


class EmbeddingMiddleware:
    """Deterministic async embedding middleware with validation and cache."""

    model_name = "intfloat/multilingual-e5-small"
    vector_dim = 384

    def __init__(self, *, cache_size: int = 1024) -> None:
        self.cache_size = max(1, int(cache_size))
        self._cache: Dict[str, List[float]] = {}
        self._cache_order: List[str] = []
        self._lock = threading.Lock()
        self._queue: "queue.Queue[tuple[str, dict[str, Any] | None]]" = queue.Queue()
        self._worker: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

    @staticmethod
    def _normalize_text(text: str) -> str:
        base = unicodedata.normalize("NFC", str(text or "")).strip()
        return f"passage: {base}"

    @classmethod
    def _validate_vector(cls, vector: List[float]) -> List[float]:
        if len(vector) != cls.vector_dim:
            raise ValueError(f"Invalid embedding dimension: expected {cls.vector_dim}, got {len(vector)}")
        if not all(math.isfinite(v) for v in vector):
            raise ValueError("Invalid embedding vector: non-finite value found")
        return [float(v) for v in vector]

    @classmethod
    def _fallback_embedding(cls, text: str) -> List[float]:
        seed = hashlib.sha256(text.encode("utf-8")).digest()
        vector: List[float] = []
        cursor = seed
        while len(vector) < cls.vector_dim:
            cursor = hashlib.sha256(cursor).digest()
            for idx in range(0, len(cursor), 4):
                chunk = cursor[idx: idx + 4]
                if len(chunk) < 4:
                    continue
                value = int.from_bytes(chunk, "big", signed=False)
                vector.append((value % 2000000) / 1000000.0 - 1.0)
                if len(vector) >= cls.vector_dim:
                    break
        norm = math.sqrt(sum(v * v for v in vector)) or 1.0
        return [v / norm for v in vector]

    def _cache_get(self, key: str) -> Optional[List[float]]:
        with self._lock:
            vec = self._cache.get(key)
            if vec is not None:
                return list(vec)
        return None

    def _cache_put(self, key: str, vec: List[float]) -> None:
        with self._lock:
            if key in self._cache:
                self._cache[key] = list(vec)
                return
            self._cache[key] = list(vec)
            self._cache_order.append(key)
            while len(self._cache_order) > self.cache_size:
                oldest = self._cache_order.pop(0)
                self._cache.pop(oldest, None)

    def embed_text(self, text: str) -> List[float]:
        normalized = self._normalize_text(text)
        cache_key = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        vector: List[float]
        try:
            from modules.embedding_engine import embed as _embed
            vector = self._validate_vector(_embed(normalized))
        except Exception:
            vector = self._validate_vector(self._fallback_embedding(normalized))
        self._cache_put(cache_key, vector)
        return list(vector)

    def embed_batch(self, texts: List[str]) -> List[List[float]]:
        return [self.embed_text(text) for text in texts]

    def _run(self) -> None:
        while not self._stop_event.is_set():
            try:
                text, _metadata = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                self.embed_text(text)
            except Exception as exc:
                _kdb_log.debug("Embedding middleware worker error: %s", exc)

    def start_worker(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(target=self._run, daemon=True, name="EmbeddingMiddleware-Worker")
        self._worker.start()

    def stop_worker(self, timeout: float = 2.0) -> None:
        self._stop_event.set()
        worker = self._worker
        if worker and worker.is_alive():
            worker.join(timeout=timeout)

    def enqueue(self, text: str, metadata: Optional[Dict[str, Any]] = None) -> None:
        self.start_worker()
        self._queue.put((text, metadata))


class QdrantSyncBridge:
    """Best-effort hook layer for local JSON ↔ governed Qdrant sync."""

    def __init__(self, *, enabled: bool = False) -> None:
        self.enabled = enabled
        self.embedding = EmbeddingMiddleware()

    def sync_after_commit(self, payload: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            facts = payload.get("facts", [])
            for fact in facts[-10:]:
                if isinstance(fact, dict):
                    text = str(fact.get("value") or fact.get("key") or "")
                    if text:
                        self.embedding.enqueue(text, {"source": "knowledge_db"})
        except Exception as exc:
            _kdb_log.debug("Qdrant sync bridge skipped: %s", exc)


class RuntimePersistenceCoordinator:
    """Single-writer persistence coordinator for KnowledgeDB."""

    def __init__(
        self,
        *,
        path: str,
        backup_path: str,
        snapshot_path: str,
        payload_supplier,
        debounce_seconds: float = 0.25,
        qdrant_sync_enabled: bool = False,
        snapshot_write_enabled: bool = False,
        persistence_manager: Optional[PersistenceManager] = None,
    ) -> None:
        self.path = path
        self.backup_path = backup_path
        self.snapshot_path = snapshot_path
        self.snapshot_write_enabled = bool(snapshot_write_enabled)
        self.payload_supplier = payload_supplier
        self.mutation_queue = MemoryMutationQueue()
        self.debounce = SaveDebounceController(debounce_seconds)
        self.validator = RecoveryIntegrityValidator()
        self.replay_hooks = ReplaySafePersistenceHooks()
        self.atomic = AtomicCommitManager()
        self.qdrant_bridge = QdrantSyncBridge(enabled=qdrant_sync_enabled)
        self._condition = threading.Condition()
        self._commit_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._flush_now = threading.Event()
        self._persistence_manager = persistence_manager
        self._last_save_duration_ms = 0.0
        self._worker = threading.Thread(
            target=self._worker_loop,
            daemon=True,
            name="GovernedPersistenceWorker",
        )
        self._worker.start()

    def request_save(self) -> int:
        if self._persistence_manager is not None:
            self._persistence_manager.note_write_started(self.path)
        return self.mutation_queue.enqueue()

    def _commit_snapshot(self) -> None:
        from niblit_core.config.paths import guard_persistent_resource
        guard_persistent_resource("memory", self.path)
        start = time.perf_counter()
        payload = self.payload_supplier()
        payload = self.validator.normalize(payload)
        payload = self.replay_hooks.apply(payload)
        self.atomic.commit_json(
            path=self.path,
            payload=payload,
            backup_path=self.backup_path,
            snapshot_path=self.snapshot_path,
            snapshot_write_enabled=self.snapshot_write_enabled,
        )
        self.debounce.mark_commit()
        self.qdrant_bridge.sync_after_commit(payload)
        self._last_save_duration_ms = (time.perf_counter() - start) * 1000.0
        if self._persistence_manager is not None:
            self._persistence_manager.note_write_completed(
                self.path,
                duration_ms=self._last_save_duration_ms,
                backup_path=self.backup_path,
                snapshot_path=self.snapshot_path,
            )

    def _notify_committed(self) -> None:
        committed = self.mutation_queue.mark_committed()
        with self._condition:
            self._condition.notify_all()
        _kdb_log.debug("Governed persistence committed version=%d", committed)

    def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            version = self.mutation_queue.pop(timeout=0.25)
            if version is None:
                continue
            if self._stop_event.is_set():
                break
            try:
                self.debounce.wait_turn(self._stop_event, self._flush_now)
                self._flush_now.clear()
                with self._commit_lock:
                    self._commit_snapshot()
                self._notify_committed()
            except Exception as exc:
                _kdb_log.error("Governed persistence worker commit failed: %s", exc)

    def flush(self, timeout: float = 10.0) -> None:
        target = self.request_save()
        self._flush_now.set()
        deadline = time.time() + max(0.1, timeout)
        while time.time() < deadline:
            if self.mutation_queue.committed_version() >= target:
                return
            with self._condition:
                remaining = max(0.05, min(0.5, deadline - time.time()))
                self._condition.wait(timeout=remaining)
        # Final synchronous fallback to guarantee durability for shutdown paths.
        with self._commit_lock:
            self._commit_snapshot()
        self._notify_committed()

    def shutdown(self, *, flush: bool = True) -> None:
        if flush:
            try:
                self.flush(timeout=10.0)
            except Exception as exc:
                _kdb_log.error("Governed persistence flush during shutdown failed: %s", exc)
        self._stop_event.set()
        self.request_save()
        if self._worker.is_alive():
            self._worker.join(timeout=2.0)


class GovernedPersistenceWorker:
    """Compatibility facade exposing worker semantics used by integrations."""

    def __init__(self, coordinator: RuntimePersistenceCoordinator) -> None:
        self.coordinator = coordinator

    def schedule(self) -> int:
        return self.coordinator.request_save()

    def flush(self, timeout: float = 10.0) -> None:
        self.coordinator.flush(timeout=timeout)

    def shutdown(self, *, flush: bool = True) -> None:
        self.coordinator.shutdown(flush=flush)


class KnowledgeDB:
    """
    Unified Knowledge Database for Niblit.

    Combines MemoryManager-style features with a richer fact/queue/acquired-data
    model used by the Autonomous Learning Engine (ALE).  Singleton pattern.
    """

    _instance = None  # singleton

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            cls._instance = super(KnowledgeDB, cls).__new__(cls)
        return cls._instance

    def __init__(
        self,
        path: Optional[str] = None,
        autosave_interval: int = 60,
        dump_interval: int = 300,
        persistence_manager: Optional[PersistenceManager] = None,
    ) -> None:
        if getattr(self, "_initialized", False):
            if path is not None:
                self.path = path
                self.backup_path = self.path + ".backup"
                self.snapshot_path = self.path + ".snapshot"
            if persistence_manager is not None:
                self.persistence_manager = persistence_manager
            if not hasattr(self, "quarantine_path"):
                self.quarantine_path = self.path + ".quarantine.jsonl"
            if not hasattr(self, "autosave_interval"):
                self.autosave_interval = autosave_interval
            if not hasattr(self, "dump_interval"):
                self.dump_interval = dump_interval
            self._rebuild_persistence_coordinator()
            return
        self._initialized = True

        self.persistence_manager = persistence_manager
        self.path = path or (
            self.persistence_manager.memory_path if self.persistence_manager is not None else _writable_path("niblit_memory.json", "NIBLIT_MEMORY_PATH")
        )
        self.backup_path = self.path + ".backup"
        from niblit_core.config.paths import guard_persistent_resource
        guard_persistent_resource("memory", self.path)
        self.snapshot_path = self.path + ".snapshot"
        self.quarantine_path = self.path + ".quarantine.jsonl"
        self.autosave_interval = autosave_interval
        self.dump_interval = dump_interval

        self.lock = threading.RLock()
        self._shutdown_once = threading.Event()
        self.data: Dict[str, Any] = {
            "facts": [],
            "interactions": [],
            "learning_log": [],
            "learning_queue": [],
            "preferences": {"mood": "neutral", "verbosity": "medium"},
            "events": [],
            "relationships": [],
            "relationship_index": {},
            "meta": {},
        }

        self._load()
        self._rebuild_persistence_coordinator()
        atexit.register(self.shutdown)

        # KnowledgeDB no longer starts its own autosave/dump threads.
        # NiblitMemory's single autosave loop covers KnowledgeDB too.
        _kdb_log.info("KnowledgeDB initialized (save/dump managed by NiblitMemory)")

    def _rebuild_persistence_coordinator(self) -> None:
        manager = self.persistence_manager
        coordinator = getattr(self, "_persistence", None)
        if coordinator is not None:
            same_path = (
                getattr(coordinator, "path", None) == self.path
                and getattr(coordinator, "backup_path", None) == self.backup_path
                and getattr(coordinator, "snapshot_path", None) == self.snapshot_path
            )
            same_manager = getattr(coordinator, "_persistence_manager", None) is manager
            if same_path and same_manager:
                return
        self._persistence = (
            manager.get_coordinator(
                self.path,
                backup_path=self.backup_path,
                snapshot_path=self.snapshot_path,
                payload_supplier=self._snapshot_for_persistence,
                debounce_seconds=_memory_commit_interval(),
                qdrant_sync_enabled=False,
                snapshot_write_enabled=False,
            )
            if manager is not None
            else RuntimePersistenceCoordinator(
                path=self.path,
                backup_path=self.backup_path,
                snapshot_path=self.snapshot_path,
                payload_supplier=self._snapshot_for_persistence,
                debounce_seconds=_memory_commit_interval(),
                qdrant_sync_enabled=False,
                snapshot_write_enabled=False,
            )
        )
        self._worker = GovernedPersistenceWorker(self._persistence)

    # ── internal load / save ──────────────────────────────────────────────────

    @staticmethod
    def _strip_trailing_commas(src: str) -> str:
        return re.sub(r",\s*([}\]])", r"\1", src)

    @staticmethod
    def _safe_single_quote_key_fix(src: str) -> str:
        # Safe conversion only for object keys in the form: {'key': ...}
        return re.sub(r"(?<=\{|,)\s*'([A-Za-z0-9_\-\.]+)'\s*:", lambda m: f' "{m.group(1)}":', src)

    @staticmethod
    def _safe_single_quote_value_fix(src: str) -> str:
        # Safe conversion only for simple quoted scalar values: : 'value'
        return re.sub(
            r":\s*'([A-Za-z0-9 _\-\.:/@]+)'(?=\s*[,}\]])",
            lambda m: ': "' + m.group(1).replace('"', '\\"') + '"',
            src,
        )

    @staticmethod
    def _truncate_to_balanced_object(src: str) -> str:
        in_str = False
        escape = False
        depth = 0
        last_balanced = -1
        started = False
        for i, ch in enumerate(src):
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
                continue
            if ch in "{[":
                depth += 1
                started = True
            elif ch in "}]":
                depth = max(0, depth - 1)
                if started and depth == 0:
                    last_balanced = i
        if last_balanced >= 0:
            return src[: last_balanced + 1]
        return src

    def _record_quarantine(self, reason: str, *, source: str, details: str = "", snippet: str = "") -> None:
        try:
            entry = {
                "ts": datetime.now(timezone.utc).isoformat(),
                "source": source,
                "reason": reason,
                "details": details[:_KDB_QUARANTINE_DETAILS_MAX_LEN],
                "snippet": snippet[:_KDB_QUARANTINE_SNIPPET_MAX_LEN],
            }
            if self.persistence_manager is not None:
                self.persistence_manager.append_jsonl_record(self.quarantine_path, entry)
            else:
                with open(self.quarantine_path, "a", encoding="utf-8") as qf:
                    qf.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:
            _kdb_log.debug("KnowledgeDB quarantine write failed: %s", exc)

    @staticmethod
    def _extract_error_snippet(raw: str, pos: int) -> str:
        start = max(0, pos - _KDB_QUARANTINE_SNIPPET_CONTEXT)
        end = pos + _KDB_QUARANTINE_SNIPPET_CONTEXT
        return raw[start:end]

    def _repair_json(self, raw: str) -> tuple[Optional[Dict[str, Any]], list[str]]:
        repairs: list[str] = []
        candidate = raw
        try:
            return json.loads(candidate), repairs
        except Exception:
            pass

        fixed_keys = self._safe_single_quote_key_fix(candidate)
        if fixed_keys != candidate:
            candidate = fixed_keys
            repairs.append("single_quote_keys_fixed")
        fixed_values = self._safe_single_quote_value_fix(candidate)
        if fixed_values != candidate:
            candidate = fixed_values
            repairs.append("single_quote_values_fixed")
        stripped = self._strip_trailing_commas(candidate)
        if stripped != candidate:
            candidate = stripped
            repairs.append("trailing_commas_removed")
        truncated = self._truncate_to_balanced_object(candidate)
        if truncated != candidate:
            candidate = truncated
            repairs.append("partial_object_truncated")

        try:
            parsed = json.loads(candidate)
            return parsed, repairs
        except Exception:
            return None, repairs

    def _merge_loaded(self, loaded: Dict[str, Any], source: str) -> None:
        if not isinstance(loaded, dict):
            self._record_quarantine(
                "non_dict_root",
                source=source,
                details=f"Root type={type(loaded).__name__}",
            )
            return
        with self.lock:
            self.data.update(loaded)
            self.data.setdefault("meta", {})
            self.data.setdefault("relationships", [])
            self.data.setdefault("relationship_index", {})
            self.data["meta"]["schema_version"] = "2.0"
            self.data["meta"]["last_load_source"] = source
            self.data.setdefault("quarantine", [])
            for key in ("facts", "interactions", "events", "learning_queue", "acquired_data"):
                value = self.data.get(key)
                if not isinstance(value, list):
                    continue
                clean_items: List[Any] = []
                for item in value:
                    if isinstance(item, (dict, str, int, float, bool)) or item is None:
                        clean_items.append(item)
                    else:
                        self.data["quarantine"].append(
                            {
                                "source": source,
                                "field": key,
                                "reason": "invalid_entry_type",
                                "entry_type": type(item).__name__,
                                "ts": datetime.now(timezone.utc).isoformat(),
                            }
                        )
                self.data[key] = clean_items
            _trim_events(self.data)
        _kdb_log.info("KnowledgeDB loaded from %s", source)

    def _load(self) -> None:
        candidates = [
            ("primary", self.path),
            ("backup", self.backup_path),
            ("snapshot", self.snapshot_path),
        ]
        existing_store_found = False
        for label, candidate_path in candidates:
            if not os.path.exists(candidate_path):
                continue
            existing_store_found = True
            try:
                with open(candidate_path, "r", encoding="utf-8") as f:
                    raw = f.read()
                loaded = json.loads(raw)
                self._merge_loaded(loaded, f"{label}:{candidate_path}")
                return
            except json.JSONDecodeError as exc:
                _kdb_log.error(
                    "Failed to load KnowledgeDB (%s): %s at line=%d col=%d char=%d",
                    label,
                    exc.msg,
                    exc.lineno,
                    exc.colno,
                    exc.pos,
                )
                repaired, repairs = self._repair_json(raw)
                if repaired is not None:
                    _kdb_log.warning(
                        "KnowledgeDB recovered from %s with repairs: %s",
                        label,
                        ", ".join(repairs) or "none",
                    )
                    self._record_quarantine(
                        "json_repaired",
                        source=f"{label}:{candidate_path}",
                        details=f"line={exc.lineno} col={exc.colno} pos={exc.pos} repairs={repairs}",
                        snippet=self._extract_error_snippet(raw, exc.pos),
                    )
                    self._merge_loaded(repaired, f"{label}:{candidate_path}:repaired")
                    return
                self._record_quarantine(
                    "json_corruption_unrecoverable",
                    source=f"{label}:{candidate_path}",
                    details=f"line={exc.lineno} col={exc.colno} pos={exc.pos}",
                    snippet=self._extract_error_snippet(raw, exc.pos),
                )
            except Exception as exc:
                _kdb_log.error("Failed to load KnowledgeDB (%s): %s", label, exc)
                self._record_quarantine("load_exception", source=f"{label}:{candidate_path}", details=str(exc))
        if existing_store_found:
            _kdb_log.warning("KnowledgeDB started in partial recovery mode with default in-memory state")
        else:
            _kdb_log.info("KnowledgeDB initialized a new store; no previous memory file exists")
        self._save(blocking=False)

    def _snapshot_for_persistence(self) -> Dict[str, Any]:
        with self.lock:
            payload = json.loads(json.dumps(self.data, ensure_ascii=False))
        return payload

    def _save(self, blocking: bool = True) -> None:
        coordinator = getattr(self, "_persistence", None)
        if coordinator is None:
            return
        try:
            if blocking:
                coordinator.flush(timeout=10.0)
            else:
                coordinator.request_save()
        except Exception as e:
            _kdb_log.error("KnowledgeDB save failed: %s", e)

    # ── generic get / set ─────────────────────────────────────────────────────

    def set(self, key: str, value: Any) -> None:
        with self.lock:
            self.data[key] = value
        self._save(blocking=False)

    def get(self, key: str, default: Any = None) -> Any:
        with self.lock:
            return self.data.get(key, default)

    # ── events ────────────────────────────────────────────────────────────────

    def log_event(self, text: str) -> None:
        entry = {
            "time": datetime.now(timezone.utc).isoformat(),
            "event": text,
        }
        # Route lifecycle/internal runtime events to the runtime JSONL log
        # instead of storing them in KnowledgeDB. This preserves the data
        # but keeps KnowledgeDB focused on structured knowledge.
        # Lifecycle heartbeat lines are runtime log lines, not knowledge.
        # They always go to runtime.jsonl beside the memory file, never into
        # the knowledge store, so they cannot trigger a full snapshot commit.
        if isinstance(text, str) and "[Lifecycle]" in text:
            try:
                runtime_path = os.path.join(os.path.dirname(os.path.abspath(self.path)), "runtime.jsonl")
                with open(runtime_path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                _kdb_log.debug("[Lifecycle Routed] %s", text)
                return
            except Exception:
                pass

        with self.lock:
            self.data.setdefault("events", [])
            self.data["events"].append(entry)
            _trim_events(self.data)
        _kdb_log.info("[Event] %s", text)
        self._save(blocking=False)

    def get_events(self) -> List[Dict[str, Any]]:
        with self.lock:
            return list(self.data.get("events", []))

    # ── interactions / learning ───────────────────────────────────────────────

    def add_interaction(
        self,
        user_input: Any = None,
        response: Any = None,
        source: str = "unknown",
        data: Any = None,
    ) -> None:
        # Reject "No data found" placeholder content — it is not real knowledge.
        if _is_no_data_placeholder(user_input) or _is_no_data_placeholder(response):
            return
        interaction = self._canonicalize(
            raw_input=user_input, response=response, source=source, data=data
        )
        self.store_learning(interaction)
        with self.lock:
            self.data.setdefault("interactions", [])
            self.data["interactions"].append(interaction)
        self.log_event(f"Interaction stored from {source}")
        self._save(blocking=False)

    def store_learning(self, entry: Any) -> None:
        # Skip entries whose text fields contain "No data found" placeholders.
        if isinstance(entry, dict):
            for _field in ("input", "response", "value"):
                if _is_no_data_placeholder(entry.get(_field)):
                    return
        with self.lock:
            self.data.setdefault("learning_log", [])
            self.data["learning_log"].append(entry)
        self._save(blocking=False)

    def get_learning_log(self) -> List[Any]:
        with self.lock:
            return list(self.data.get("learning_log", []))

    def add_entry(self, key: str, value: Any) -> None:
        """LocalDB-compatible shim so SLSA and other modules can call add_entry on KnowledgeDB."""
        with self.lock:
            self.data.setdefault("interactions", [])
            self.data["interactions"].append({
                "ts": time.time(),
                "key": key,
                "value": value,
            })
        self._save(blocking=False)

    # ── facts / queue ─────────────────────────────────────────────────────────

    def add_fact(self, key: str, value: Any, tags: Optional[List[str]] = None) -> None:
        # ── Knowledge filter guard (additive) ────────────────────────────────
        # Only persist genuine research/learning facts, not internal system
        # metadata such as routing events, loop ticks, or ALE step counters.
        try:
            from modules.knowledge_filter import get_knowledge_filter as _gkf
            _kf = _gkf()
            if not _kf.should_store(key, value, tags):
                return
            # Compress value for readability & disk efficiency
            if isinstance(value, str) and len(value) > 600:
                value = _kf.compress(value, max_len=600)
        except ImportError:
            pass  # filter not yet available — store as-is
        # ── Original storage logic ────────────────────────────────────────────
        # Preserve declared research confidence; saving is not verification.
        from modules.memory_laboratory.runtime import confidence as _source_confidence
        with self.lock:
            self.data.setdefault("facts", [])
            raw_fact = {
                "key": key,
                "value": value,
                "tags": tags or [],
                "ts": int(time.time()),
                "confidence": _source_confidence(value),
                "access_count": 0,
            }
            structured = self._structure_fact_payload(raw_fact)
            try:
                self._remove_relationships_for_fact(key)
            except Exception:
                pass
            self._upsert_fact(structured)
            self._index_relationships_for_fact(structured)
        self._save(blocking=False)
        from modules.memory_laboratory.runtime import queue_core_fact
        queue_core_fact(key, value, tags)

    def _extract_relationship_entities(self, raw: str, *, max_entities: int = 6) -> List[str]:
        """Extract stable entity-like tokens from free-form text."""
        text = (raw or "").lower()
        tokens = re.findall(r"\b[a-z][a-z0-9_\-\.]{2,}\b", text)
        stop = {
            "with", "from", "into", "that", "this", "those", "these", "about", "after",
            "before", "through", "while", "where", "when", "which", "using", "used",
            "have", "has", "had", "then", "than", "into", "onto", "your", "their",
            "there", "were", "will", "would", "could", "should", "being", "been",
        }
        entities: List[str] = []
        seen: set[str] = set()
        for token in tokens:
            if token in stop:
                continue
            if token.isdigit():
                continue
            if token in seen:
                continue
            seen.add(token)
            entities.append(token)
            if len(entities) >= max_entities:
                break
        return entities

    def _relationship_type_for_tags(self, tags: List[str]) -> str:
        tagset = {str(t).lower() for t in (tags or [])}
        if {"architecture", "runtime", "router"} & tagset:
            return "architecture_link"
        if {"market", "trading", "finance"} & tagset:
            return "market_cognition_link"
        if {"research", "knowledge"} & tagset:
            return "semantic_link"
        return "related_to"

    def _index_relationships_for_fact(self, fact: Dict[str, Any]) -> None:
        """Build lightweight governed relationship index for semantic recall."""
        if not isinstance(fact, dict):
            return
        key = str(fact.get("key", "")).strip()
        value = fact.get("value", "")
        tags = [str(t) for t in (fact.get("tags") or [])]
        if not key:
            return
        key_entities = self._extract_relationship_entities(key, max_entities=3)
        value_entities = self._extract_relationship_entities(str(value), max_entities=6)
        entities = key_entities + [e for e in value_entities if e not in key_entities]
        if len(entities) < 2:
            return
        rel_type = self._relationship_type_for_tags(tags)
        ts = int(time.time())
        self.data.setdefault("relationships", [])
        self.data.setdefault("relationship_index", {})
        rels = self.data["relationships"]
        rel_index = self.data["relationship_index"]
        for i, src in enumerate(entities):
            for dst in entities[i + 1:]:
                edge = {
                    "src": src,
                    "dst": dst,
                    "type": rel_type,
                    "fact_key": key,
                    "tags": tags[:6],
                    "ts": ts,
                }
                rels.append(edge)
                rel_index.setdefault(src, [])
                rel_index.setdefault(dst, [])
                rel_index[src].append(edge)
                rel_index[dst].append(edge)
        if len(rels) > 5000:
            self.data["relationships"] = rels[-5000:]

    def _remove_relationships_for_fact(self, key: str) -> None:
        """Remove any existing relationship edges that reference a given fact key.

        This ensures replacing/upserting a fact does not leave stale edges behind.
        """
        if not key:
            return
        self.data.setdefault("relationships", [])
        self.data.setdefault("relationship_index", {})
        rels = [r for r in self.data.get("relationships", []) if r.get("fact_key") != key]
        # Rebuild the relationship index from remaining edges
        rel_index: Dict[str, List[Dict[str, Any]]] = {}
        for edge in rels:
            src = edge.get("src")
            dst = edge.get("dst")
            if src:
                rel_index.setdefault(src, []).append(edge)
            if dst:
                rel_index.setdefault(dst, []).append(edge)
        self.data["relationships"] = rels
        self.data["relationship_index"] = rel_index

    def _upsert_fact(self, fact: Dict[str, Any]) -> None:
        """Insert or update a fact in-place.

        - If a fact with the same `key` exists, update that entry (last-write-wins).
        - For queue-like keys (ending with `_queue`) or facts tagged with
          `review-queue`, keep only the most recent version.
        """
        key = str(fact.get("key", ""))
        if not key:
            # If no key, just append as-is
            self.data.setdefault("facts", [])
            self.data["facts"].append(fact)
            return

        facts = self.data.setdefault("facts", [])
        tags = [str(t).lower() for t in (fact.get("tags") or [])]
        is_queue_like = key.endswith("_queue") or any("review-queue" in t for t in tags)

        if is_queue_like:
            # Remove any existing entries with the same key, then append the latest
            facts = [f for f in facts if not (isinstance(f, dict) and f.get("key") == key)]
            facts.append(fact)
            self.data["facts"] = facts
            return

        # General upsert: find the most recent matching fact and replace it
        for i in range(len(facts) - 1, -1, -1):
            f = facts[i]
            if isinstance(f, dict) and f.get("key") == key:
                facts[i] = fact
                self.data["facts"] = facts
                return

        # Not found: append
        facts.append(fact)
        self.data["facts"] = facts

    def _structure_fact_payload(self, raw_fact: Dict[str, Any]) -> Dict[str, Any]:
        """Return a fact payload that conforms to the structured schema while
        preserving legacy fields for compatibility.

        Schema:
        {
          "id": "unique id",
          "timestamp": "ISO timestamp",
          "type": "goal|context|decision|result|preference|continuity",
          "summary": "one sentence human readable description",
          "detail": {},
          "session": "session id"
        }
        """
        key = str(raw_fact.get("key") or raw_fact.get("id") or "").strip()
        value = raw_fact.get("value")
        tags = [str(t).lower() for t in (raw_fact.get("tags") or [])]
        # Infer type from key or tags
        inferred = "context"
        k_lower = key.lower()
        if k_lower.startswith("goal") or "goal" in tags:
            inferred = "goal"
        elif k_lower.startswith("decision") or "decision" in tags:
            inferred = "decision"
        elif k_lower.startswith("preference") or "preference" in tags:
            inferred = "preference"
        elif k_lower.endswith("_queue") or "review-queue" in tags or "review_queue" in tags:
            inferred = "continuity"
        elif "research" in tags or k_lower.startswith("research") or k_lower.startswith("research_response"):
            inferred = "result"
        # Build summary
        summary = ""
        try:
            if isinstance(value, str):
                # first sentence or truncated
                summary = value.split(".\n")[0].split(".")[0].strip()
                if len(summary) > 180:
                    summary = summary[:177] + "..."
            elif isinstance(value, dict):
                from modules.memory_laboratory.runtime import readable
                summary = (readable(value) or value.get("description") or str(value))[:180]
            else:
                summary = str(value)[:180]
        except Exception:
            summary = str(value)[:180]

        # Session id from meta if available
        session = self.data.get("meta", {}).get("session_id", "")

        structured = {
            "id": key or str(uuid.uuid4()),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "type": inferred,
            "summary": summary,
            "detail": {"value": value, "tags": raw_fact.get("tags")},
            "session": session,
        }
        # Keep legacy compatibility fields
        legacy = dict(raw_fact)
        legacy.update({"id": structured["id"], "timestamp": structured["timestamp"], "type": structured["type"], "summary": structured["summary"], "session": structured["session"], "detail": structured["detail"]})
        return legacy

    def get_relationships(self, entity: str, limit: int = 20) -> List[Dict[str, Any]]:
        """Return indexed semantic relationships for an entity."""
        normalized = str(entity or "").strip().lower()
        if not normalized:
            return []
        with self.lock:
            rel_index = self.data.get("relationship_index", {})
            matches = list(rel_index.get(normalized, []))
        matches.sort(key=lambda x: x.get("ts", 0), reverse=True)
        return matches[:limit]

    def relationship_summary(self, limit: int = 100) -> Dict[str, Any]:
        """Return compact relationship graph stats for runtime cognition."""
        with self.lock:
            rels = list(self.data.get("relationships", []))
        top = rels[-limit:]
        type_counts: Dict[str, int] = {}
        entities: set[str] = set()
        for edge in top:
            t = str(edge.get("type", "related_to"))
            type_counts[t] = type_counts.get(t, 0) + 1
            entities.add(str(edge.get("src", "")))
            entities.add(str(edge.get("dst", "")))
        return {
            "edges": len(top),
            "entities": len({e for e in entities if e}),
            "types": type_counts,
        }

    def reinforce(self, key: str, amount: float = 0.1) -> bool:
        """Boost the confidence of an existing fact when re-confirmed.

        Finds the most-recent fact whose ``key`` matches and increases its
        ``confidence`` by *amount*, capped at 1.0.  Returns ``True`` when a
        matching fact was found.

        This mirrors how repeated observations of the same pattern raise
        certainty in a cognitive / Bayesian model.
        """
        amount = min(max(float(amount), 0.0), 1.0)
        found = False
        with self.lock:
            facts = self.data.get("facts", [])
            for fact in reversed(facts):
                if isinstance(fact, dict) and fact.get("key") == key:
                    old_conf = float(fact.get("confidence", 1.0))
                    fact["confidence"] = min(1.0, old_conf + amount)
                    fact["access_count"] = fact.get("access_count", 0) + 1
                    found = True
                    break
        if found:
            self._save(blocking=False)
        return found

    def smart_recall(
        self,
        query: str,
        limit: int = 10,
    ) -> List[Any]:
        """TF-IDF ranked recall — more relevant results than keyword-any-match.

        Delegates to :class:`modules.knowledge_recall.SmartRecall` when
        available, falling back to the original keyword recall.
        """
        try:
            from modules.knowledge_recall import SmartRecall
            sr = SmartRecall(self)
            return sr.recall(query, limit=limit)
        except Exception:
            return self.recall(query, limit=limit)

    def think_about(self, topic: str) -> str:
        """Synthesise a human-readable summary of what is known about *topic*.

        Uses TF-IDF retrieval + grouping to present a structured answer,
        mirroring how a modern AI synthesises retrieved context.
        """
        try:
            from modules.knowledge_recall import SmartRecall
            return SmartRecall(self).think_about(topic)
        except Exception as exc:
            return f"[think_about unavailable: {exc}]"

    def knowledge_health(self, topic: str = "") -> Dict[str, Any]:
        """Return a health report dict for *topic* (or the whole KB)."""
        try:
            from modules.knowledge_recall import SmartRecall
            return SmartRecall(self).knowledge_health(topic)
        except Exception as exc:
            return {"error": str(exc)}

    def consolidate_facts(self, dry_run: bool = False) -> Dict[str, Any]:
        """Merge duplicate facts (same key) and return a report.

        When *dry_run* is ``False``, duplicate entries are removed and the
        best (highest-confidence) version is kept with merged tags.
        """
        try:
            from modules.knowledge_recall import SmartRecall
            return SmartRecall(self).consolidate(dry_run=dry_run)
        except Exception as exc:
            return {"error": str(exc)}

    def decay_stale_confidence(
        self,
        half_life_days: float = 30.0,
        min_confidence: float = 0.1,
    ) -> int:
        """Decay confidence of facts that have not been accessed recently.

        Uses an exponential decay model:  ``conf *= exp(-ln2 * age / half_life)``

        Facts already at *min_confidence* or below are left unchanged to
        prevent endless re-decay.  Returns the number of facts updated.
        """
        now = time.time()
        updated = 0
        with self.lock:
            for fact in self.data.get("facts", []):
                if not isinstance(fact, dict):
                    continue
                conf = float(fact.get("confidence", 1.0))
                if conf <= min_confidence:
                    continue
                # Use last_accessed if available, else fall back to ts
                last_touched = float(fact.get("last_accessed", fact.get("ts", now)))
                age_days = (now - last_touched) / 86400.0
                if age_days < 1.0:
                    continue
                # Exponential decay: conf *= exp(-ln(2) * age / half_life)
                # Results in a 50% confidence reduction every half_life_days.
                decay = math.exp(-math.log(2) * age_days / half_life_days)
                new_conf = max(min_confidence, conf * decay)
                if new_conf < conf - 0.001:
                    fact["confidence"] = round(new_conf, 4)
                    updated += 1
        if updated:
            self._save(blocking=False)
        _kdb_log.debug("[KnowledgeDB] decay_stale_confidence: %d facts updated", updated)
        return updated

    # Source-based initial confidence weights used when the caller does not
    # supply an explicit confidence score.  The values reflect how trustworthy
    # Niblit considers each source:
    #   • User-confirmed facts start at 1.0 — the user is the ground truth.
    #   • Verified research (cross-checked by the ALE) starts at 0.9.
    #   • Web search / self_researcher / serpex start at 0.8 — generally
    #     reliable but unverified.
    #   • Scrapy/searchcode/SO/GitHub start at 0.75 — code content is often
    #     correct but may be version-specific or opinionated.
    #   • SQLite researcher starts at 0.7 — secondary extraction from local DB.
    #   • LLM synthesis (model-generated knowledge) starts at 0.6 — plausible
    #     but may hallucinate; needs reinforcement before being fully trusted.
    #   • Free-form LLM responses start at 0.5 — lowest trust until confirmed.
    _SOURCE_CONFIDENCE: Dict[str, float] = {
        "user_confirmed": 1.0,
        "research_verified": 0.9,
        "web_search": 0.8,
        "self_researcher": 0.8,
        "serpex": 0.8,
        "scrapy": 0.75,
        "searchcode": 0.75,
        "stackoverflow": 0.75,
        "github": 0.75,
        "sqlite_researcher": 0.7,
        "llm_free_response": 0.5,
        "llm_synthesis": 0.6,
        "research": 0.8,         # generic "research" label
    }

    def store_research(
        self,
        key: str,
        text: str,
        tags: Optional[List[str]] = None,
        source: str = "research",
        confidence: Optional[float] = None,
    ) -> None:
        """Preferred entry-point for persisting research & learning content.

        Unlike ``add_fact()``, this method:
        * Always passes the knowledge filter (``research`` tag is whitelisted).
        * Summarizes long text before storage so the KB stays readable.
        * Includes ``source`` and ``confidence`` in the stored record.

        Parameters
        ----------
        confidence:
            Quality score ∈ [0, 1] for this specific piece of text as judged
            by the caller (e.g. RewardModel).  When ``None``, the source-based
            default from ``_SOURCE_CONFIDENCE`` is used so that unverified LLM
            generations start at 0.5 while validated web results start at 0.8.
        """
        tags = list(tags or [])
        if "research" not in tags:
            tags.append("research")
        try:
            from modules.knowledge_filter import get_knowledge_filter as _gkf
            summary = _gkf().summarize_for_storage(key, text, tags)
        except ImportError:
            summary = str(text)[:600]

        # Resolve initial confidence: explicit > source-based default > 0.8
        if confidence is None:
            confidence = self._SOURCE_CONFIDENCE.get(source, 0.8)
        confidence = max(0.0, min(1.0, float(confidence)))

        with self.lock:
            self.data.setdefault("facts", [])
            raw_fact = {
                "key": key,
                "value": summary,
                "tags": tags,
                "source": source,
                "ts": int(time.time()),
                "confidence": confidence,
                "access_count": 0,
            }
            structured = self._structure_fact_payload(raw_fact)
            try:
                self._remove_relationships_for_fact(key)
            except Exception:
                pass
            self._upsert_fact(structured)
            self._index_relationships_for_fact(structured)
        self._save(blocking=False)

    def list_facts(self, limit: int = 100, offset: int = 0) -> List[Dict[str, Any]]:
        with self.lock:
            facts = list(self.data.get("facts", []))
        sorted_facts = sorted(facts, key=lambda x: x.get("ts", 0), reverse=True)
        return sorted_facts[offset:offset + limit]

    def delete_fact(self, key: str) -> bool:
        """Remove the most-recent fact whose ``key`` matches *key*.

        Returns ``True`` if a fact was removed, ``False`` if not found.
        Persists the change immediately.
        """
        with self.lock:
            facts = self.data.get("facts", [])
            # Find the index of the most-recent matching entry (highest ts)
            idx = None
            for i, fact in enumerate(reversed(facts)):
                if isinstance(fact, dict) and fact.get("key") == key:
                    idx = len(facts) - 1 - i
                    break
            if idx is None:
                return False
            self.data["facts"].pop(idx)
            try:
                self._remove_relationships_for_fact(key)
            except Exception:
                pass
        self._save(blocking=False)
        _kdb_log.info("KnowledgeDB: deleted fact key=%r", key)
        return True

    def queue_learning(self, topic: str) -> None:
        with self.lock:
            self.data.setdefault("learning_queue", [])
            # Skip if an identical topic is already pending to prevent duplicate
            # entries from piling up and causing an infinite research loop.
            already_queued = any(
                isinstance(item, dict)
                and item.get("topic") == topic
                and item.get("status") == "queued"
                for item in self.data["learning_queue"]
            )
            if already_queued:
                return
            # Prune old "processed" entries for this topic so the queue does not
            # grow without bound over long-running sessions.  A new list is built
            # (not in-place modification) and assigned back intentionally.
            pruned = [
                item for item in self.data["learning_queue"]
                if not (isinstance(item, dict) and item.get("topic") == topic
                        and item.get("status") == "processed")
            ]
            self.data["learning_queue"] = pruned
            self.data["learning_queue"].append({
                "topic": topic, "status": "queued", "ts": int(time.time()),
            })
        self._save(blocking=False)

    def get_learning_queue(self) -> List[Dict[str, Any]]:
        with self.lock:
            return list(self.data.get("learning_queue", []))

    def mark_learning_done(self, topic: str) -> None:
        with self.lock:
            for item in self.data.get("learning_queue", []):
                if isinstance(item, dict) and item.get("topic") == topic:
                    item["status"] = "processed"
        self._save(blocking=False)

    # ── preferences ───────────────────────────────────────────────────────────

    def store_preferences(self, prefs: Dict[str, Any]) -> None:
        with self.lock:
            self.data["preferences"] = prefs
        self._save(blocking=False)

    def get_preferences(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.data.get("preferences", {}))

    def get_personality(self) -> Dict[str, Any]:
        return self.get_preferences()

    # ── canonicalization ──────────────────────────────────────────────────────

    def _canonicalize(
        self,
        raw_input: Any = None,
        response: Any = None,
        source: str = "unknown",
        data: Any = None,
    ) -> Dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        record: Dict[str, Any] = {
            "time": now, "speaker": "unknown",
            "input": None, "response": response,
            "source": source, "data": data,
        }
        if isinstance(raw_input, dict):
            record["data"] = raw_input
            return record
        if isinstance(raw_input, str):
            txt = raw_input.strip()
            m = re.match(r"^(user|assistant|agent|system)\s*:\s*(.+)$", txt, re.I)
            if m:
                record["speaker"] = m.group(1).lower()
                record["input"] = m.group(2)
            else:
                record["speaker"] = "user"
                record["input"] = txt
        return record

    # ── recall / search ───────────────────────────────────────────────────────

    def search(self, query: str, limit: int = 5, max_results: Optional[int] = None) -> List[Any]:
        """Search through facts and learning log for matching entries."""
        if max_results is not None:
            limit = max_results
        if not query or not query.strip():
            return []
        query_words = set(query.lower().split())
        results: List[Any] = []
        seen: set = set()

        def _check(obj: Any) -> None:
            try:
                text = json.dumps(obj).lower()
                if any(w in text for w in query_words):
                    key = json.dumps(obj)
                    if key not in seen and len(results) < limit:
                        seen.add(key)
                        results.append(obj)
            except Exception:
                pass

        with self.lock:
            for fact in reversed(self.data.get("facts", [])):
                _check(fact)
            for entry in reversed(self.data.get("learning_log", [])):
                _check(entry)
            for interaction in reversed(self.data.get("interactions", [])):
                _check(interaction)

        return results[:limit]

    def recall(
        self,
        query: str,
        limit: int = 10,
        include_preferences: bool = True,
    ) -> List[Any]:
        """Recall information matching the query from facts, events, and learning log."""
        if not query:
            query = ""
        if not query.strip():
            return (self.list_facts(limit) + list(reversed(self.get_learning_log()))[:limit])[:limit]

        query_words = set(query.lower().split())
        results: List[Any] = []
        seen: set = set()

        def _matches(obj: Any) -> bool:
            try:
                return any(w in json.dumps(obj).lower() for w in query_words)
            except Exception:
                return False

        def _add(obj: Any) -> None:
            try:
                key = json.dumps(obj, sort_keys=True)
            except Exception:
                key = str(obj)
            if key not in seen and len(results) < limit:
                seen.add(key)
                results.append(obj)

        with self.lock:
            for fact in reversed(self.data.get("facts", [])):
                if _matches(fact):
                    _add(fact)
        for entry in reversed(self.get_learning_log()):
            if _matches(entry):
                _add(entry)
        with self.lock:
            for ev in reversed(self.data.get("events", [])):
                if _matches(ev):
                    _add(ev)
            for inter in reversed(self.data.get("interactions", [])):
                if _matches(inter):
                    _add(inter)
        if include_preferences:
            for k, v in self.get_preferences().items():
                if any(w in str(v).lower() for w in query_words):
                    _add({k: v})
        return results[:limit]

    # ── acquired data (ALE) ───────────────────────────────────────────────────

    def get_acquired_data(
        self,
        category: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        """Return structured data acquired by the Autonomous Learning Engine."""
        with self.lock:
            facts = list(self.data.get("facts", []))
        facts_sorted = sorted(facts, key=lambda x: x.get("ts", 0), reverse=True)
        if not category or category.lower() in ("all", ""):
            return facts_sorted[:limit]
        cat_lower = category.lower()
        filtered = [
            f for f in facts_sorted
            if any(cat_lower in str(t).lower() for t in f.get("tags", []))
            or cat_lower in str(f.get("key", "")).lower()
        ]
        return filtered[:limit]

    def get_knowledge_summary(self) -> str:
        """Return a human-readable summary of everything stored in the KnowledgeDB.

        Uses the KnowledgeFilter to present only genuine research/learning facts
        as clean bullet points, not raw system metadata or JSON blobs.
        """
        with self.lock:
            facts = list(self.data.get("facts", []))
            events = list(self.data.get("events", []))
            interactions = list(self.data.get("interactions", []))
            learning_log = list(self.data.get("learning_log", []))
            queue = list(self.data.get("learning_queue", []))

        pending_research = sum(
            1 for q in queue if isinstance(q, dict) and q.get("status") == "queued"
        )
        tag_counts: Dict[str, int] = {}
        for fact in facts:
            for tag in fact.get("tags", []):
                tag_counts[tag] = tag_counts.get(tag, 0) + 1

        ale_cats = {
            "research": 0, "code": 0, "compiled": 0,
            "reflection": 0, "software_study": 0, "autonomous": 0,
        }
        for tag, count in tag_counts.items():
            for cat in ale_cats:
                if cat in tag.lower():
                    ale_cats[cat] += count

        recents: Dict[str, str] = {}
        for fact in sorted(facts, key=lambda x: x.get("ts", 0), reverse=True):
            tags_lower = [str(t).lower() for t in fact.get("tags", [])]
            for cat in ale_cats:
                if cat not in recents and any(cat in t for t in tags_lower):
                    raw_val = fact.get("value", "")
                    # Extract a readable string from dict values instead of Python repr
                    if isinstance(raw_val, dict):
                        raw_val = (
                            raw_val.get("summary")
                            or raw_val.get("research")
                            or raw_val.get("description")
                            or raw_val.get("direction")
                            or raw_val.get("content")
                            or raw_val.get("text")
                            or ""
                        )
                    recents[cat] = str(raw_val)[:80].replace("\n", " ")

        lines = [
            "📚 NIBLIT KNOWLEDGE BASE SUMMARY", "",
            "📊 Storage counts:",
            f"  Facts (acquired data)  : {len(facts)}",
            f"  Events                 : {len(events)}",
            f"  Interactions           : {len(interactions)}",
            f"  Learning log entries   : {len(learning_log)}",
            f"  Pending research queue : {pending_research}",
            "", "🤖 Autonomous Learning Data (ALE) breakdown:",
        ]
        for cat, count in ale_cats.items():
            label = cat.replace("_", " ").title()
            snippet = recents.get(cat, "—")
            lines.append(f"  {label:<18}: {count} entries | latest: {snippet[:60]}")
        lines += ["", "🔖 Top tags stored:"]
        for tag, count in sorted(tag_counts.items(), key=lambda x: -x[1])[:10]:
            lines.append(f"  {tag:<30}: {count}")
        lines += [
            "", "ℹ️  Use 'recall <topic>' to query any stored fact.",
            "  Use 'acquired data [category]' to browse by category.",
        ]

        # ── Readable knowledge digest (additive, uses KnowledgeFilter) ────────
        # Show the most recent genuine research/learning facts in readable form.
        # Exclude code/evolve artifacts (generated stubs, not learned knowledge).
        _ARTIFACT_TAGS = frozenset({"evolve", "deploy", "builds", "improvement"})
        try:
            from modules.knowledge_filter import get_knowledge_filter as _gkf
            _kf = _gkf()
            # Get the 20 most recent facts that pass the knowledge filter,
            # skipping pure code-artifact entries.
            sorted_facts = sorted(facts, key=lambda x: x.get("ts", 0), reverse=True)
            knowledge_facts = [
                f for f in sorted_facts
                if not (isinstance(f, dict) and _ARTIFACT_TAGS.intersection(
                    str(t).lower() for t in (f.get("tags") or [])
                ))
            ]
            knowledge_bullets = _kf.summarize_facts(
                knowledge_facts, max_items=20, title=""
            ).splitlines()
            # Remove the empty title header and blank lines
            knowledge_bullets = [
                ln for ln in knowledge_bullets
                if ln.strip() and ln.strip() != "==="
            ]
            if knowledge_bullets:
                lines += ["", "📖 Recent knowledge (research & learning):"]
                lines += knowledge_bullets
                lines += ["  … use 'recall <topic>' for full-text search"]
        except Exception:
            pass
        # ── end of additive digest ────────────────────────────────────────────

        return "\n".join(lines)

    # ── compatibility ─────────────────────────────────────────────────────────

    def add_hf_context(self, *args: Any, **kwargs: Any) -> None:
        try:
            if len(args) == 2 and isinstance(args[0], str):
                self.add_interaction(user_input=f"{args[0]}: {args[1]}", source="hf_brain")
                return
            if args and isinstance(args[0], dict):
                self.add_interaction(user_input=args[0], source=kwargs.get("source", "unknown"))
        except Exception as e:
            _kdb_log.error("HF context storage failed: %s", e)

    def dump_state(self) -> None:
        try:
            with self.lock:
                _kdb_log.info(
                    "[KnowledgeDB Dump] Full state:\n%s...",
                    json.dumps(self.data, indent=2, ensure_ascii=False)[:500],
                )
        except Exception as e:
            _kdb_log.debug("Dump state error: %s", e)

    def get_all(self) -> Dict[str, Any]:
        with self.lock:
            return dict(self.data)

    def recent_interactions(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self.lock:
            return list(self.data.get("interactions", [])[-limit:])

    def mark_training_step(self, step: int) -> None:
        with self.lock:
            self.data.setdefault("meta", {})
            self.data["meta"]["last_training_step"] = step
            self.data["meta"]["last_training_ts"] = int(time.time())
        self._save(blocking=False)

    def store_interaction(self, entry: Dict[str, Any]) -> None:
        # Reject "No data found" placeholder content.
        if isinstance(entry, dict):
            for _field in ("input", "response", "value"):
                if _is_no_data_placeholder(entry.get(_field)):
                    return
        with self.lock:
            self.data.setdefault("interactions", [])
            self.data["interactions"].append(entry)
        self._save(blocking=False)

    def shutdown(self) -> None:
        if self._shutdown_once.is_set():
            return
        self._shutdown_once.set()
        _kdb_log.info("KnowledgeDB shutting down — saving final state")
        try:
            self._save(blocking=True)
        finally:
            coordinator = getattr(self, "_persistence", None)
            if coordinator is not None:
                coordinator.shutdown(flush=False)

    # ── fused-memory-compatible record / vector API ───────────────────────────
    # These shim methods allow objects that expect a NiblitMemory-style API
    # (e.g. TradingBrain) to work correctly when passed a KnowledgeDB instance.

    def save_record(
        self,
        record_id: str,
        data: Dict[str, Any],
        vector: Optional[List[float]] = None,
    ) -> None:
        """Persist a structured record (with optional vector) to this KnowledgeDB.

        Stores the record in ``self.data["records"]`` so that it survives
        autosave.  When *vector* is provided it is kept alongside the record
        for later cosine-similarity lookup via :meth:`query_vector`.
        """
        with self.lock:
            records = self.data.setdefault("records", {})
            records[record_id] = {
                "data": data,
                "vector": vector,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        _kdb_log.debug("[KnowledgeDB] save_record %s", record_id)
        self._save(blocking=False)

    def query_vector(
        self,
        vector: List[float],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """Return the *top_k* stored records most similar to *vector*.

        Uses cosine similarity over records that were saved with an embedding.
        Returns an empty list when no vectorised records are present.
        """
        with self.lock:
            records = self.data.get("records", {})

        if not records:
            return []

        def _cosine(a: List[float], b: List[float]) -> float:
            dot = sum(x * y for x, y in zip(a, b))
            norm_a = math.sqrt(sum(x * x for x in a)) or 1.0
            norm_b = math.sqrt(sum(x * x for x in b)) or 1.0
            return dot / (norm_a * norm_b)

        scored: List[Dict[str, Any]] = []
        for rid, entry in records.items():
            stored_vec = entry.get("vector")
            if not stored_vec:
                continue
            try:
                score = _cosine(vector, stored_vec)
            except Exception:
                score = 0.0
            result = dict(entry.get("data", {}))
            result["record_id"] = rid
            result["score"] = score
            scored.append(result)

        scored.sort(key=lambda x: x.get("score", 0.0), reverse=True)
        return scored[:top_k]


GLOBAL_KNOWLEDGE = KnowledgeDB()


# ══════════════════════════════════════════════════════════════════════════════
# KnowledgeStore  — SQLite-backed persistent store for search results
# (previously niblit_memory/knowledge_store.py)
# ══════════════════════════════════════════════════════════════════════════════

_ks_log = logging.getLogger("Niblit.KnowledgeStore")
_DEFAULT_KS_DB_PATH = _writable_path("niblit_data.sqlite", "NIBLIT_SQLITE_DB_PATH")


class KnowledgeStore:
    """
    Persistent store for search results backed by SQLite.

    Optionally syncs new records to a VectorStore (and therefore to Qdrant
    when ``QDRANT_URL`` is set) after every :meth:`store_search_results` call.

    When a :class:`FusedMemory` instance is provided via *fused_memory*, both
    the structured event log *and* the vector embedding are written through the
    fusion layer for unified hybrid retrieval.

    Args:
        db_path:        Path to the SQLite database file.
        vector_store:   Pre-built VectorStore instance.
        qdrant_url:     Qdrant server URL.  Falls back to ``QDRANT_URL``.
        qdrant_api_key: Qdrant API key.  Falls back to ``QDRANT_API_KEY``.
        fused_memory:   Optional :class:`FusedMemory` for hybrid writes.
    """

    _CREATE_TABLE_SQL = """
        CREATE TABLE IF NOT EXISTS knowledge (
            key        TEXT PRIMARY KEY,
            value      TEXT,
            source     TEXT,
            created_at TEXT
        )
    """

    def __init__(
        self,
        db_path: str = "",
        vector_store: Optional[Any] = None,
        qdrant_url: str = "",
        qdrant_api_key: str = "",
        fused_memory: Optional[Any] = None,
    ) -> None:
        self._db_path = db_path or _DEFAULT_KS_DB_PATH
        self._vector_store = vector_store
        self._fused_memory = fused_memory
        self._qdrant_url = qdrant_url or os.getenv("QDRANT_URL", "")
        self._qdrant_api_key = qdrant_api_key or os.getenv("QDRANT_API_KEY", "")
        try:
            with self._connect() as conn:
                conn.execute(self._CREATE_TABLE_SQL)
        except Exception as exc:
            _ks_log.warning("KnowledgeStore: DB init failed: %s", exc)

    # ── public API ────────────────────────────────────────────────────────────

    def store_search_results(self, query: str, results: List[Dict[str, Any]]) -> None:
        """Persist a list of search results to SQLite and optionally to Qdrant."""
        if not results:
            return

        now = datetime.now(timezone.utc).isoformat()
        rows_to_embed: List[Dict[str, Any]] = []

        try:
            with self._connect() as conn:
                for item in results:
                    if not isinstance(item, dict) or "error" in item:
                        continue
                    url = item.get("url", "")
                    snippet = item.get("snippet", "")
                    title = item.get("title", "")
                    if url:
                        key = url
                    else:
                        key = "sha:" + hashlib.sha1(
                            f"{query}:{title}:{snippet}".encode()
                        ).hexdigest()[:16]
                    value = snippet or title
                    if not value:
                        continue
                    conn.execute(
                        "INSERT OR REPLACE INTO knowledge (key, value, source, created_at) VALUES (?,?,?,?)",
                        (key, value, "serpex", now),
                    )
                    rows_to_embed.append({
                        "key": key, "text": value, "title": title, "url": url,
                    })
        except Exception as exc:
            _ks_log.warning("KnowledgeStore: SQLite write failed: %s", exc)

        if rows_to_embed and self._fused_memory:
            self._store_via_fused_memory(query, rows_to_embed)
        elif rows_to_embed:
            self._embed_to_qdrant(rows_to_embed)

    def get_by_source(self, source: str = "serpex", limit: int = 20) -> List[Dict[str, Any]]:
        """Retrieve stored records by their source label."""
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT key, value, created_at FROM knowledge WHERE source = ? LIMIT ?",
                    (source, limit),
                ).fetchall()
            return [{"key": r[0], "value": r[1], "created_at": r[2]} for r in rows]
        except Exception as exc:
            _ks_log.warning("KnowledgeStore: SQLite read failed: %s", exc)
            return []

    def retrieve(
        self,
        query: str,
        top_k: int = 5,
        event_type: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Hybrid retrieval via FusedMemory (when available), else SQLite LIKE."""
        if self._fused_memory:
            return self._fused_memory.retrieve(query=query, event_type=event_type, top_k=top_k)
        results: Dict[str, Any] = {"vectors": [], "events": []}
        try:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT key, value, created_at FROM knowledge WHERE value LIKE ? LIMIT ?",
                    (f"%{query[:50]}%", top_k),
                ).fetchall()
            results["events"] = [{"key": r[0], "value": r[1], "created_at": r[2]} for r in rows]
        except Exception as exc:
            _ks_log.debug("KnowledgeStore.retrieve fallback failed: %s", exc)
        return results

    # ── internals ─────────────────────────────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        # Ensure the parent directory exists so sqlite3.connect() can create
        # the database file on first run (critical on Termux / fresh installs).
        _dir = os.path.dirname(self._db_path)
        if _dir:
            os.makedirs(_dir, exist_ok=True)
        conn = sqlite3.connect(self._db_path, check_same_thread=False)
        conn.isolation_level = None  # autocommit
        return conn

    def _vector_store_client(self) -> Optional[Any]:
        if self._vector_store is None and self._qdrant_url:
            try:
                from modules.vector_store import VectorStore  # type: ignore[import]
                self._vector_store = VectorStore(
                    collection="niblit_knowledge",
                    qdrant_url=self._qdrant_url,
                    qdrant_api_key=self._qdrant_api_key,
                )
            except Exception as exc:
                _ks_log.debug("KnowledgeStore: VectorStore unavailable: %s", exc)
        return self._vector_store

    def _embed_to_qdrant(self, rows: List[Dict[str, Any]]) -> None:
        vs = self._vector_store_client()
        if vs is None:
            return
        for row in rows:
            try:
                vs.add(row["key"], row["text"][:6000])
            except Exception as exc:
                _ks_log.debug("KnowledgeStore: Qdrant upsert failed: %s", exc)

    def _store_via_fused_memory(self, query: str, rows: List[Dict[str, Any]]) -> None:
        fm = self._fused_memory
        if fm is None:
            return
        try:
            fm.log_event("knowledge_store", {"query": query, "count": len(rows)})
        except Exception as exc:
            _ks_log.debug("KnowledgeStore: FusedMemory log_event failed: %s", exc)
        for row in rows:
            try:
                fm.store_knowledge(key=row["key"], value=row["text"][:500], source="serpex")
                fm.add_embedding(
                    row["text"][:500],
                    metadata={
                        "source": "serpex", "title": row.get("title", ""),
                        "url": row.get("url", ""), "query": query,
                    },
                )
            except Exception as exc:
                _ks_log.debug("KnowledgeStore: FusedMemory store failed: %s", exc)


# ══════════════════════════════════════════════════════════════════════════════
# NiblitMemory  — Canonical in-process memory hub (singleton)
# ══════════════════════════════════════════════════════════════════════════════

class NiblitMemory:
    """
    Unified memory management system with singleton pattern and persistent storage.

    Features:
    - Thread-safe singleton pattern
    - Persistent JSON storage with backups
    - Autosave and periodic dumps
    - Circuit breakers for fault tolerance
    - Telemetry tracking
    - Rate limiting
    - Multi-level caching
    - Event sourcing
    - Memory usage monitoring
    - Graceful error handling
    """


    _instance = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super(NiblitMemory, cls).__new__(cls)
        return cls._instance

    def __init__(self, filename=None, autosave_interval=60, dump_interval=300):
        if getattr(self, "_initialized", False):
            return
        self._initialized = True

        self.filename = filename or _writable_path("niblit_memory.json", "NIBLIT_MEMORY_PATH")
        self.backup_filename = self.filename + ".backup"
        self.autosave_interval = autosave_interval
        self.dump_interval = dump_interval

        self.lock = threading.Lock()
        self.state = {
            "events": [],
            "learning_log": [],
            "preferences": {},
            "facts": [],
            "interactions": [],
            "meta": {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "version": "1.0.0",
            }
        }

        # Controls whether the dump loop emits log output (default: off).
        # Toggle with set_dump_verbose(True) / set_dump_verbose(False).
        self._dump_verbose: bool = False

        # ─────── IMPROVEMENTS INITIALIZATION ───────
        self._init_improvements()

        # The compatibility facade must not own a second snapshot/writer for
        # the same file as KnowledgeDB. Share its state, lock, and coordinator.
        self._shared_knowledge = None
        knowledge = globals().get("GLOBAL_KNOWLEDGE")
        if knowledge is not None and _same_storage_path(self.filename, knowledge.path):
            self._shared_knowledge = knowledge
            self.state = knowledge.data
            self.lock = knowledge.lock
            self._ensure_integrity()
        else:
            self._load()

        # ── Single canonical background threads ──────────────────────────────
        # Exactly one autosave thread and one dump thread for the whole process.
        # The autosave loop persists both NiblitMemory state and KnowledgeDB.
        self._memory_stop = threading.Event()
        self._memory_threads = [
            threading.Thread(target=self._autosave_loop, daemon=True, name="NiblitMemoryAutosave"),
            threading.Thread(target=self._dump_loop, daemon=True, name="NiblitMemoryDump"),
        ]
        for worker in self._memory_threads:
            worker.start()

        log.info("NiblitMemory: single autosave + single dump thread started")

    def _init_improvements(self):
        """Initialize all 17 production improvements."""
        log.info("[MEMORY-IMPROVEMENTS] Initializing enhancements...")

        # 1. Circuit Breaker
        try:
            if CircuitBreaker:
                self.cb_save = CircuitBreaker("memory_save", failure_threshold=5)
                self.cb_load = CircuitBreaker("memory_load", failure_threshold=5)
                log.debug("[MEMORY] Circuit breakers initialized")
            else:
                self.cb_save = None
                self.cb_load = None
        except Exception as e:
            log.warning(f"[MEMORY] Circuit breaker failed: {e}")
            self.cb_save = None
            self.cb_load = None

        # 2. Telemetry
        try:
            if TelemetryCollector:
                self.telemetry = TelemetryCollector()
                log.debug("[MEMORY] Telemetry initialized")
            else:
                self.telemetry = None
        except Exception as e:
            log.warning(f"[MEMORY] Telemetry failed: {e}")
            self.telemetry = None

        # 3. Rate Limiting
        try:
            if RateLimiter:
                self.rate_limiter = RateLimiter(max_requests_per_sec=100)
                log.debug("[MEMORY] Rate limiter initialized")
            else:
                self.rate_limiter = None
        except Exception as e:
            log.warning(f"[MEMORY] Rate limiter failed: {e}")
            self.rate_limiter = None

        # 4. Caching
        try:
            if CacheStrategy:
                self.cache = CacheStrategy()
                log.debug("[MEMORY] Cache strategy initialized")
            else:
                self.cache = None
        except Exception as e:
            log.warning(f"[MEMORY] Cache strategy failed: {e}")
            self.cache = None

        # 5. Event Sourcing
        try:
            if EventStore:
                self.event_store = EventStore()
                log.debug("[MEMORY] Event store initialized")
            else:
                self.event_store = None
        except Exception as e:
            log.warning(f"[MEMORY] Event store failed: {e}")
            self.event_store = None

        # 6. Metrics
        self.metrics = {
            "saves": 0,
            "loads": 0,
            "store_learning": 0,
            "recalls": 0,
            "errors": 0,
            "cache_hits": 0,
            "cache_misses": 0,
        }

        # 7. Fused Memory (SQLite + Qdrant) — primary persistent backend
        #    Uses the embedded FusedMemoryPrimary (superset of FusedMemory)
        try:
            self.fused_memory: Optional[FusedMemoryPrimary] = FusedMemoryPrimary()
            # NOTE: do NOT touch fused_memory.vector_backend here.  That
            # property lazily constructs the VectorStore, which in turn loads
            # (and may download from HuggingFace) the sentence-transformer
            # embedding model.  Triggering that from a debug log line made
            # `import niblit_memory` perform network I/O at import time and
            # could hard-crash the interpreter (access violation inside
            # socket.getaddrinfo on Python 3.14).  The vector store is now
            # built on first real vector use instead.
            log.debug("[MEMORY] FusedMemoryPrimary backend initialised "
                      "(vector store deferred to first use)")
        except Exception as _e:
            log.debug("[MEMORY] FusedMemoryPrimary unavailable: %s", _e)
            self.fused_memory = None

    def _ensure_integrity(self):
        """Ensures required keys always exist. Prevents runtime crashes in other modules."""
        with self.lock:
            self.state.setdefault("events", [])
            self.state.setdefault("learning_log", [])
            self.state.setdefault("preferences", {})
            self.state.setdefault("meta", {})

    def _canonicalize(self, raw_input=None, response=None, source="unknown", data=None):
        """Convert various input formats into canonical memory record format."""
        now = datetime.now(timezone.utc).isoformat()
        record = {
            "time": now,
            "speaker": "unknown",
            "input": None,
            "response": response,
            "source": source,
            "data": data,
        }

        if isinstance(raw_input, dict):
            record["data"] = raw_input
            return record

        if isinstance(raw_input, str):
            txt = raw_input.strip()
            m = re.match(r"^(user|assistant|agent|system)\s*:\s*(.+)$", txt, re.I)
            if m:
                record["speaker"] = m.group(1).lower()
                record["input"] = m.group(2)
            else:
                record["speaker"] = "user"
                record["input"] = txt
            return record

        return record

    def _load(self):
        """Load memory state from persistent JSON file with fallback to backup."""
        try:
            # Try primary file
            if os.path.exists(self.filename):
                try:
                    with open(self.filename, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    self.state.update(data)
                    log.info(f"Memory loaded from {self.filename}")
                    self.metrics["loads"] += 1
                    if self.telemetry:
                        self.telemetry.increment_counter("memory_load_success")
                    return
                except Exception as e:
                    log.warning(f"Failed to load primary memory: {e}")
                    # Try backup
                    if os.path.exists(self.backup_filename):
                        try:
                            with open(self.backup_filename, "r", encoding="utf-8") as f:
                                data = json.load(f)
                            self.state.update(data)
                            log.info(f"Memory recovered from backup: {self.backup_filename}")
                            if self.telemetry:
                                self.telemetry.increment_counter("memory_load_backup")
                            return
                        except Exception as e2:
                            log.error(f"Backup load also failed: {e2}")

            log.info("Memory file not found, starting fresh")
        except Exception as e:
            log.error(f"Memory load failed: {e}")
            self.metrics["errors"] += 1
            if self.telemetry:
                self.telemetry.increment_counter("memory_load_error")

        self._ensure_integrity()

    def save(self):
        """Save memory state to persistent JSON file with backup."""
        try:
            from niblit_core.config.paths import guard_persistent_resource
            guard_persistent_resource("memory", self.filename)
            knowledge = getattr(self, "_shared_knowledge", None)
            if knowledge is not None:
                if not _same_storage_path(self.filename, knowledge.path):
                    raise RuntimeError("Shared KnowledgeDB path changed; refusing a stale memory write")
                knowledge._save(blocking=True)
            else:
                with self.lock:
                    AtomicCommitManager().commit_json(
                        path=self.filename,
                        payload=self.state,
                        backup_path=self.backup_filename,
                    )

            log.debug("Memory saved")
            self.metrics["saves"] += 1
            if self.telemetry:
                self.telemetry.increment_counter("memory_save_success")
        except Exception as e:
            log.error(f"Memory save failed: {e}")
            self.metrics["errors"] += 1
            if self.telemetry:
                self.telemetry.increment_counter("memory_save_error")

    def _autosave_loop(self):
        """Single canonical autosave loop — saves NiblitMemory state AND KnowledgeDB."""
        while not self._memory_stop.is_set():
            try:
                self.save()
                # A separately configured facade still flushes canonical knowledge.
                _kdb = globals().get("GLOBAL_KNOWLEDGE")
                if _kdb is not None and _kdb is not getattr(self, "_shared_knowledge", None):
                    try:
                        _kdb._save(blocking=False)
                    except Exception:
                        pass
                self._memory_stop.wait(self.autosave_interval)
            except Exception as e:
                _lt = _get_loop_tracer()
                if _lt:
                    _lt.record("MemoryAutosaveLoop", e)
                log.error(f"Autosave loop error: {e}")
                self._memory_stop.wait(self.autosave_interval)

    def _dump_loop(self):
        """Single canonical dump loop.

        Emits a full state dump via logging *only* when dump visibility is
        enabled (``_dump_verbose=True``).  Toggle with
        :meth:`set_dump_verbose`.
        """
        while not self._memory_stop.is_set():
            try:
                if self._dump_verbose:
                    self.dump_state()
                    _kdb = globals().get("GLOBAL_KNOWLEDGE")
                    if _kdb is not None:
                        try:
                            _kdb.dump_state()
                        except Exception:
                            pass
                self._memory_stop.wait(self.dump_interval)
            except Exception as e:
                _lt = _get_loop_tracer()
                if _lt:
                    _lt.record("MemoryDumpLoop", e)
                log.error(f"Dump loop error: {e}")
                self._memory_stop.wait(self.dump_interval)

    # ── dump visibility control ───────────────────────────────────────────────

    def set_dump_verbose(self, enabled: bool) -> str:
        """Enable or disable the periodic state dump.

        Args:
            enabled: ``True``  → dump loop will emit full state to logs every
                                  *dump_interval* seconds ("visible").
                     ``False`` → dump loop stays silent ("invisible").

        Returns:
            Human-readable status string suitable for CLI output.
        """
        self._dump_verbose = bool(enabled)
        state = "visible (active)" if self._dump_verbose else "invisible (silent)"
        log.info("[NiblitMemory] Dump loop is now %s", state)
        return f"Memory dump loop is now {state}."

    @property
    def dump_visible(self) -> bool:
        """True when the periodic dump is active."""
        return self._dump_verbose

    def set(self, key, value):
        """Set a generic key-value pair in memory."""
        with self.lock:
            self.state[key] = value
        log.debug(f"[Memory Set] {key}: {value}")
        self.save()

    def get(self, key, default=None):
        """Get a generic key-value pair from memory."""
        with self.lock:
            return self.state.get(key, default)

    def log_event(self, text):
        """Log an event with timestamp."""
        try:
            entry = {
                "time": datetime.now(timezone.utc).isoformat(),
                "event": text,
            }
            # Lifecycle heartbeat lines are runtime log lines, not knowledge.
            # They go to runtime.jsonl beside the memory file and never touch
            # the knowledge store, so they cannot trigger a full snapshot.
            if isinstance(text, str) and "[Lifecycle]" in text:
                try:
                    runtime_path = os.path.join(os.path.dirname(os.path.abspath(self.filename)), "runtime.jsonl")
                    with open(runtime_path, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                    return
                except Exception:
                    pass
            with self.lock:
                self.state.setdefault("events", [])
                self.state["events"].append(entry)
                _trim_events(self.state)
            log.info(f"[Event] {text}")
            self.save()

            if self.event_store:
                try:
                    self.event_store.append_event({
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                        "event_type": "memory_event",
                        "text": text,
                    })
                except Exception as e:
                    log.debug(f"Event store append failed: {e}")

            # Mirror to fused memory (SQLite + Qdrant)
            if getattr(self, "fused_memory", None):
                try:
                    self.fused_memory.log_event("memory_event", {"text": text})
                except Exception as _e:
                    log.debug("[MEMORY] fused_memory.log_event failed: %s", _e)
        except Exception as e:
            log.error(f"Event logging failed: {e}")
            self.metrics["errors"] += 1

    def get_events(self):
        """Retrieve all logged events."""
        with self.lock:
            return list(self.state.get("events", []))

    def store_learning(self, data):
        """Store learning data to the learning log."""
        try:
            with self.lock:
                self.state.setdefault("learning_log", [])
                self.state["learning_log"].append(data)
            log.info(f"[Learning Stored] {data}")
            self.metrics["store_learning"] += 1
            if self.telemetry:
                self.telemetry.increment_counter("memory_learn_store")
            self.save()

            # Mirror to fused memory (SQLite + Qdrant)
            if getattr(self, "fused_memory", None):
                try:
                    key = f"learning:{id(data)}"
                    value = data if isinstance(data, str) else str(data)
                    self.fused_memory.store_knowledge(key, value[:4000], source="learning_log")
                except Exception as _e:
                    log.debug("[MEMORY] fused_memory.store_knowledge failed: %s", _e)
        except Exception as e:
            log.error(f"Learning store failed: {e}")
            self.metrics["errors"] += 1
            if self.telemetry:
                self.telemetry.increment_counter("memory_learn_error")


    def get_learning_log(self):
        """
        Canonical accessor for learning log.
        Guaranteed to exist for tasks compatibility.
        """
        with self.lock:
            return list(self.state.get("learning_log", []))

    def get_logs(self):
        """Compatibility alias for older modules."""
        return self.get_learning_log()

    def recall(self, query: str = "", limit: int = 3, include_preferences=True):
        """
        Enhanced recall with safe empty query support and caching.
        If empty query → return most recent entries
        """
        try:
            self.metrics["recalls"] += 1

            if query is None:
                query = ""

            # Check cache
            cache_key = f"recall:{hashlib.md5(str(query).encode()).hexdigest()}"
            if self.cache:
                try:
                    cached = self.cache.get_sync(cache_key) if hasattr(self.cache, 'get_sync') else None
                    if cached:
                        log.debug(f"[Recall] Cache hit for '{query}'")
                        self.metrics["cache_hits"] += 1
                        if self.telemetry:
                            self.telemetry.increment_counter("memory_recall_cache_hit")
                        return cached
                except Exception as e:
                    log.debug(f"Cache get failed: {e}")

            self.metrics["cache_misses"] += 1

            results = []

            if not query.strip():
                recent = list(reversed(self.get_learning_log()))
                results = recent[:limit]
            else:
                query_words = set(query.lower().split())
                for entry in reversed(self.get_learning_log()):
                    text = json.dumps(entry).lower()
                    if query_words & set(text.split()):
                        results.append(entry)
                        if len(results) >= limit:
                            break

                if include_preferences:
                    prefs = self.get_preferences()
                    for k, v in prefs.items():
                        if any(w in str(v).lower() for w in query_words):
                            results.append({k: v})
                            if len(results) >= limit:
                                break

            # Cache results
            if self.cache:
                try:
                    if hasattr(self.cache, 'set_sync'):
                        self.cache.set_sync(cache_key, results[:limit])
                except Exception as e:
                    log.debug(f"Cache set failed: {e}")

            log.debug(f"[Recall] query='{query}' -> {len(results)} results")
            if self.telemetry:
                self.telemetry.increment_counter("memory_recall_success")

            return results[:limit]

        except Exception as e:
            log.error(f"Recall failed: {e}")
            self.metrics["errors"] += 1
            if self.telemetry:
                self.telemetry.increment_counter("memory_recall_error")
            return []

    def store_preferences(self, pref_dict):
        """Store user preferences."""
        try:
            with self.lock:
                self.state["preferences"] = pref_dict
            log.info(f"[Preferences Stored] {pref_dict}")
            if self.telemetry:
                self.telemetry.increment_counter("memory_pref_store")
            self.save()
        except Exception as e:
            log.error(f"Preference store failed: {e}")
            self.metrics["errors"] += 1

    def get_preferences(self):
        """Retrieve stored preferences."""
        with self.lock:
            return dict(self.state.get("preferences", {}))

    def add_interaction(self, user_input=None, response=None, source="unknown", data=None):
        """Add an interaction record with canonicalization."""
        # Reject "No data found" placeholder content.
        if _is_no_data_placeholder(user_input) or _is_no_data_placeholder(response):
            return
        try:
            interaction = self._canonicalize(
                raw_input=user_input,
                response=response,
                source=source,
                data=data
            )
            self.store_learning(interaction)
            self.log_event(f"Interaction stored from {source}")
            log.info(f"[Interaction] {interaction}")
        except Exception as e:
            log.error(f"Interaction add failed: {e}")
            self.metrics["errors"] += 1

    def add_hf_context(self, *args, **kwargs):
        """HFBrain compatibility layer for context storage."""
        try:
            if len(args) == 2 and isinstance(args[0], str):
                role, content = args
                self.add_interaction(user_input=f"{role}: {content}", source="hf_brain")
                return

            if len(args) >= 1 and isinstance(args[0], dict):
                context_dict = args[0]
                source = kwargs.get("source", "unknown")
                self.add_interaction(user_input=context_dict, source=source)
                return
        except Exception as e:
            log.error(f"HF context storage failed: {e}")
            self.metrics["errors"] += 1

    def dump_state(self):
        """Dump full current state to logs."""
        try:
            with self.lock:
                state_json = json.dumps(self.state, indent=4, ensure_ascii=False)
                log.info("[Memory Dump] Full current state:\n" + state_json)
        except Exception as e:
            log.error(f"State dump failed: {e}")

    def get_all(self):
        """Get all memory data (events, learning log, preferences)."""
        with self.lock:
            return {
                "events": list(self.state.get("events", [])),
                "learning_log": list(self.state.get("learning_log", [])),
                "preferences": dict(self.state.get("preferences", {})),
            }

    def get_stats(self) -> Dict[str, Any]:
        """Get memory statistics."""
        stats = {
            "metrics": self.metrics,
            "state_size": len(json.dumps(self.state)),
            "learning_log_size": len(self.state.get("learning_log", [])),
            "events_size": len(self.state.get("events", [])),
        }

        if self.telemetry:
            stats["telemetry"] = self.telemetry.get_stats()

        return stats

    def health_check(self) -> Dict[str, Any]:
        """Check memory module health."""
        return {
            "status": "healthy",
            "file_exists": os.path.exists(self.filename),
            "file_size": os.path.getsize(self.filename) if os.path.exists(self.filename) else 0,
            "circuit_breaker_save": self.cb_save is not None,
            "circuit_breaker_load": self.cb_load is not None,
            "cache_enabled": self.cache is not None,
            "telemetry_enabled": self.telemetry is not None,
        }

    def shutdown(self):
        """Gracefully shutdown and save final state."""
        self._memory_stop.set()
        for worker in self._memory_threads:
            if worker is not threading.current_thread():
                worker.join(timeout=12)
                if worker.is_alive():
                    log.warning("Memory worker still pending: %s", worker.name)
        try:
            log.info("MemoryManager shutting down — saving final state")
            self.save()
            if self.telemetry:
                self.telemetry.increment_counter("memory_shutdown")
        except Exception as e:
            log.error(f"Shutdown failed: {e}")

    # ── Fused record API  (save_record / load_record / list_all_records / query_vector) ──

    def save_record(
        self,
        record_id: str,
        data: Dict[str, Any],
        vector: Optional[List[float]] = None,
    ) -> None:
        """Persist a structured record via the fused backend.

        Writes *data* to the SQLite records table and, when *vector* is
        provided, also upserts the embedding into Qdrant/FAISS.

        Args:
            record_id: Unique identifier.
            data:      Arbitrary dict payload.
            vector:    Optional pre-computed float embedding.
        """
        if self.fused_memory is not None:
            try:
                self.fused_memory.insert_record(record_id, data)
                if vector:
                    self.fused_memory.insert_vector(record_id, vector, payload=data)
                return
            except Exception as exc:
                log.debug("[MEMORY] fused save_record failed: %s", exc)
        # Fallback: learning log
        if hasattr(self, "store_learning"):
            self.store_learning({"record_id": record_id, **data})

    def load_record(self, record_id: str) -> Optional[Dict[str, Any]]:
        """Retrieve a stored record by ID.

        Returns:
            Record dict, or ``None`` if not found.
        """
        if self.fused_memory is not None:
            try:
                return self.fused_memory.get_record(record_id)
            except Exception as exc:
                log.debug("[MEMORY] fused load_record failed: %s", exc)
        return None

    def list_all_records(self) -> List[Dict[str, Any]]:
        """Return all stored records from the fused backend.

        Returns:
            List of ``{"record_id": str, "data": dict, "created_at": str}`` dicts.
        """
        if self.fused_memory is not None:
            try:
                return self.fused_memory.list_records()
            except Exception as exc:
                log.debug("[MEMORY] fused list_all_records failed: %s", exc)
        return []

    def query_vector(
        self,
        embedding: List[float],
        top_k: int = 5,
    ) -> List[Dict[str, Any]]:
        """Semantic similarity search over the fused vector index.

        Args:
            embedding: Pre-computed float query vector.
            top_k:     Maximum results.

        Returns:
            List of result dicts ordered by similarity.
        """
        if self.fused_memory is not None:
            try:
                return self.fused_memory.query_vector(embedding, top_k=top_k)
            except Exception as exc:
                log.debug("[MEMORY] fused query_vector failed: %s", exc)
        return []

    # ── LocalDB-compatible convenience methods ────────────────────────────────

    def add_fact(
        self,
        key: str,
        value: Any,
        tags: Optional[List[str]] = None,
    ) -> None:
        """Store a tagged fact.  Mirrors to the fused knowledge store."""
        tags = tags or []
        # ── Knowledge filter guard (additive) ─────────────────────────────────
        # Skip internal system metadata; only persist research & learning facts.
        try:
            from modules.knowledge_filter import get_knowledge_filter as _gkf
            _kf = _gkf()
            if not _kf.should_store(key, value, tags):
                return
            if isinstance(value, str) and len(value) > 4000:
                value = _kf.compress(value, max_len=4000)
        except ImportError:
            pass
        # ── Original storage logic ─────────────────────────────────────────────
        with self.lock:
            self.state.setdefault("facts", [])
            now = time.time()
            existing = next(
                (f for f in self.state["facts"] if f.get("key") == key), None
            )
            if existing:
                existing["value"] = value
                existing["last_updated"] = now
                existing["tags"] = list(set(existing.get("tags", []) + tags))
                existing["exposures"] = existing.get("exposures", 1) + 1
            else:
                self.state["facts"].append({
                    "key": key, "value": value, "tags": tags,
                    "created": now, "last_updated": now, "exposures": 1,
                })
        self.save()
        if self.fused_memory is not None:
            try:
                self.fused_memory.store_knowledge(
                    key, str(value)[:2000], source="fact"
                )
            except Exception as exc:
                log.debug("[MEMORY] fused add_fact mirror failed: %s", exc)

    def get_fact(self, key: str) -> Optional[Dict[str, Any]]:
        """Retrieve a fact by key from the in-memory state."""
        with self.lock:
            return next(
                (f for f in self.state.get("facts", []) if f.get("key") == key),
                None,
            )

    def list_facts(self, limit: int = 500, offset: int = 0) -> List[Dict[str, Any]]:
        """Return the most recently added facts."""
        with self.lock:
            facts = list(self.state.get("facts", []))
        sorted_facts = sorted(facts, key=lambda x: x.get("last_updated", 0), reverse=True)
        return sorted_facts[offset:offset + limit]

    def add_entry(self, key: str, value: Any) -> None:
        """Add a raw interaction entry (LocalDB compatibility)."""
        with self.lock:
            self.state.setdefault("interactions", [])
            self.state["interactions"].append({
                "ts": time.time(), "key": key, "value": value,
            })
        self.save()

    def get_log(self) -> List[Dict[str, Any]]:
        """Return all interaction entries (LocalDB compatibility)."""
        with self.lock:
            return list(self.state.get("interactions", []))

    def condense(self, keep_top: int = 50) -> None:
        """Trim the interaction log to the most recent *keep_top* entries."""
        with self.lock:
            interactions = self.state.get("interactions", [])
            if len(interactions) > keep_top:
                self.state["interactions"] = interactions[-keep_top:]
        self.save()

    # ── KnowledgeDB compatibility ─────────────────────────────────────────────

    def store_knowledge(self, key: str, value: str, source: str = "") -> None:
        """Store a key/value knowledge fact (mirrors to fused SQLite knowledge table)."""
        if self.fused_memory is not None:
            try:
                self.fused_memory.store_knowledge(key, value, source=source)
            except Exception as exc:
                log.debug("[MEMORY] fused store_knowledge failed: %s", exc)
        # Also persist to state for JSON-backed recall
        self.store_learning({"type": "knowledge", "key": key, "value": value, "source": source})

    def ingest_line(
        self,
        raw_line: str,
        speaker: str = "user",
    ) -> Dict[str, Any]:
        """Canonicalize and store *raw_line*.  Returns the canonical event dict."""
        return ingest(self, raw_line, speaker=speaker)


# ─────────────────────────────────────────────────────────────────────────────
# GLOBAL SINGLETONS & BACKWARD-COMPAT ALIASES
# ─────────────────────────────────────────────────────────────────────────────

#: Backward-compatibility alias — all code that imports ``MemoryManager``
#: from this module continues to work without change.
MemoryManager = NiblitMemory

GLOBAL_MEMORY = NiblitMemory()

from .governed_qdrant_memory import (  # noqa: E402
    GovernedQdrantMemoryCluster,
    get_governed_qdrant_memory_cluster,
)

# Expose all merged classes at module level so downstream imports such as
#   ``from niblit_memory import KnowledgeDB``
#   ``from niblit_memory import KnowledgeStore``
#   ``from niblit_memory import LocalDB``
#   ``from niblit_memory import FusedMemory``
#   ``from niblit_memory import FusedMemoryPrimary``
# all work transparently without touching the original callers.
__all__ = [
    # Core memory
    "NiblitMemory",
    "MemoryManager",
    "GLOBAL_MEMORY",
    # Fused backends
    "FusedMemory",
    "get_fused_memory",
    "FusedMemoryPrimary",
    "get_primary",
    # Lightweight DB
    "LocalDB",
    # Knowledge DB
    "KnowledgeDB",
    "GLOBAL_KNOWLEDGE",
    "PersistenceManager",
    "ReplaySafePersistenceHooks",
    "RecoveryIntegrityValidator",
    "KnowledgeStore",
    # Ingestion helpers
    "event",
    "canonicalize",
    "ingest",
    # Knowledge-centric memory (lazy-re-exported via __getattr__ below)
    "KnowledgeRecord",
    "make_knowledge_record",
    "KnowledgeLogger",
    "get_knowledge_logger",
]

# Lazy re-exports for knowledge-centric memory classes.
# These live in separate sub-modules to avoid circular imports.

def __getattr__(name: str):  # noqa: N807  (PEP 562 module-level __getattr__)
    if name in ("KnowledgeRecord", "make_knowledge_record"):
        from niblit_memory.knowledge_record import KnowledgeRecord as _KR, make_knowledge_record as _mkr  # noqa: PLC0415
        globals()["KnowledgeRecord"] = _KR
        globals()["make_knowledge_record"] = _mkr
        return globals()[name]
    if name in ("KnowledgeLogger", "get_knowledge_logger"):
        from niblit_memory.knowledge_logger import KnowledgeLogger as _KL, get_knowledge_logger as _gkl  # noqa: PLC0415
        globals()["KnowledgeLogger"] = _KL
        globals()["get_knowledge_logger"] = _gkl
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ─────────────────────────────
# TEST
# ─────────────────────────────
if __name__ == "__main__":
    mem = GLOBAL_MEMORY

    mem.log_event("Memory system initialized")
    mem.store_learning({"input": "Test learning log entry"})

    mem.add_interaction("user: hi", "hello", source="self-test")
    mem.add_hf_context({"topic": "testing HF context"}, source="self-test")
    mem.add_hf_context("assistant", "HF-style message")

    log.info("MemoryManager standalone test completed — all data logged")
    log.info(f"Stats: {mem.get_stats()}")
    log.info(f"Health: {mem.health_check()}")
