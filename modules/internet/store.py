"""Persistence for the Internet Manager.

One SQLite database per subsystem, in the existing convention (WAL, foreign
keys, explicit transactions). Internet research and memory live in separate
files because they have different retention and deletion obligations: a
research record is evidence that may be retained indefinitely, while a memory
record can be corrected or superseded and has a lifecycle the research corpus
does not.

What this schema separates, deliberately:

* a **source** (a URL we retrieved) from a **document** (what a parser made of
  it) from a **passage** (a citable span). Extraction is lossy, so the retrieved
  bytes hash and the extracted text hash are both stored; neither is overwritten
  by a later parse of the same URL.
* a **claim** (something asserted) from its **evidence** (passages that support,
  contradict or contextualise it) and from **citations** (a claim's evidence
  resolved back to a stored passage). A claim without resolvable evidence keeps
  `verification_status='unverified'`.
* the research **event log** from the research **result**: every stage writes an
  event, so a partial result can say exactly which stage failed.

Lexical search uses SQLite FTS5 (built into the interpreter; verified at import).
Semantic vectors are not stored here — when Cloud embeddings are unavailable the
retriever reports `semantic.status='unavailable'` instead of silently degrading
to something that looks like hybrid search.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

SCHEMA_VERSION = 2
MAX_CACHED_BYTES = 512 * 1024


class InternetStoreError(Exception):
    """The store cannot serve the request."""


def default_path(base: str | Path | None = None) -> Path:
    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[2] / "outputs")
    return Path(base) / "internet.sqlite3"


def digest(*parts: Any) -> str:
    payload = json.dumps(parts, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def text_digest(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class InternetStore:
    def __init__(self, path: str | Path | None = None, *, clock=time.time) -> None:
        self.path = Path(path or default_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._initialise()

    # ── connection ────────────────────────────────────────────────────────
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
                connection.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts_probe USING fts5(x)")
                connection.execute("DROP TABLE IF EXISTS _fts_probe")
            except sqlite3.OperationalError as exc:  # pragma: no cover - interpreter property
                raise InternetStoreError(f"SQLite FTS5 is unavailable: {exc}") from exc
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS intel_schema (version INTEGER NOT NULL);

                CREATE TABLE IF NOT EXISTS research (
                    research_id TEXT PRIMARY KEY,
                    objective TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    trace_id TEXT,
                    request TEXT NOT NULL,
                    budget TEXT NOT NULL,
                    result TEXT,
                    error TEXT
                );

                CREATE TABLE IF NOT EXISTS research_queries (
                    query_id TEXT PRIMARY KEY,
                    research_id TEXT NOT NULL REFERENCES research(research_id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    text TEXT NOT NULL,
                    facet TEXT NOT NULL,
                    provider TEXT,
                    status TEXT NOT NULL,
                    result_count INTEGER NOT NULL DEFAULT 0,
                    detail TEXT,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sources (
                    source_id TEXT PRIMARY KEY,
                    research_id TEXT NOT NULL REFERENCES research(research_id) ON DELETE CASCADE,
                    url TEXT NOT NULL,
                    canonical_url TEXT NOT NULL,
                    domain TEXT NOT NULL,
                    retrieved_at REAL,
                    content_type TEXT,
                    http_status INTEGER,
                    sha256 TEXT,
                    bytes INTEGER,
                    status TEXT NOT NULL,
                    detail TEXT
                );
                CREATE INDEX IF NOT EXISTS sources_research ON sources(research_id);

                CREATE TABLE IF NOT EXISTS documents (
                    document_id TEXT PRIMARY KEY,
                    source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
                    mime TEXT NOT NULL,
                    parser TEXT NOT NULL,
                    parser_version TEXT NOT NULL,
                    title TEXT,
                    language TEXT,
                    text TEXT NOT NULL,
                    warnings TEXT NOT NULL,
                    extracted_sha256 TEXT NOT NULL,
                    version INTEGER NOT NULL DEFAULT 1,
                    retrieved_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS passages (
                    passage_id TEXT PRIMARY KEY,
                    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
                    ordinal INTEGER NOT NULL,
                    section TEXT,
                    page INTEGER,
                    text TEXT NOT NULL,
                    text_sha256 TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS passages_document ON passages(document_id);

                CREATE VIRTUAL TABLE IF NOT EXISTS passage_fts USING fts5(
                    passage_id UNINDEXED, document_id UNINDEXED, text, tokenize='unicode61'
                );

                CREATE TABLE IF NOT EXISTS claims (
                    claim_id TEXT PRIMARY KEY,
                    research_id TEXT NOT NULL REFERENCES research(research_id) ON DELETE CASCADE,
                    text TEXT NOT NULL,
                    claim_type TEXT NOT NULL,
                    verification_status TEXT NOT NULL,
                    assessment TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS evidence (
                    evidence_id TEXT PRIMARY KEY,
                    claim_id TEXT NOT NULL REFERENCES claims(claim_id) ON DELETE CASCADE,
                    source_id TEXT NOT NULL REFERENCES sources(source_id) ON DELETE CASCADE,
                    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
                    passage_id TEXT NOT NULL REFERENCES passages(passage_id) ON DELETE CASCADE,
                    relationship TEXT NOT NULL,
                    quote TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    location TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS citations (
                    citation_id TEXT PRIMARY KEY,
                    research_id TEXT NOT NULL REFERENCES research(research_id) ON DELETE CASCADE,
                    claim_id TEXT NOT NULL,
                    evidence_id TEXT NOT NULL,
                    resolved INTEGER NOT NULL,
                    detail TEXT NOT NULL,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS research_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    research_id TEXT NOT NULL REFERENCES research(research_id) ON DELETE CASCADE,
                    stage TEXT NOT NULL,
                    status TEXT NOT NULL,
                    detail TEXT,
                    at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS http_cache (
                    cache_key TEXT PRIMARY KEY,
                    url TEXT NOT NULL,
                    fetched_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    status INTEGER NOT NULL,
                    content_type TEXT,
                    sha256 TEXT NOT NULL,
                    body BLOB NOT NULL
                );

                -- R21 semantic index. A vector is keyed by the *model identity*
                -- that produced it (id + weights digest), because vectors from
                -- different models are not comparable and must never be mixed.
                CREATE TABLE IF NOT EXISTS passage_vectors (
                    passage_id TEXT NOT NULL REFERENCES passages(passage_id) ON DELETE CASCADE,
                    model_id TEXT NOT NULL,
                    model_version TEXT NOT NULL,
                    weights_sha256 TEXT NOT NULL,
                    dimensions INTEGER NOT NULL,
                    dtype TEXT NOT NULL,
                    vector BLOB NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (passage_id, model_id, weights_sha256)
                );
                """
            )
            row = connection.execute("SELECT version FROM intel_schema").fetchone()
            if row is None:
                connection.execute("INSERT INTO intel_schema(version) VALUES(?)", (SCHEMA_VERSION,))
            elif int(row["version"]) < SCHEMA_VERSION:
                # Additive migrations only: every table above is IF NOT EXISTS.
                connection.execute("UPDATE intel_schema SET version=?", (SCHEMA_VERSION,))
            elif int(row["version"]) > SCHEMA_VERSION:
                raise InternetStoreError(
                    f"internet schema {row['version']} is newer than this code ({SCHEMA_VERSION})"
                )

    # ── research ─────────────────────────────────────────────────────────
    def create_research(self, *, objective: str, request: Mapping[str, Any],
                        budget: Mapping[str, Any], trace_id: str | None = None) -> dict[str, Any]:
        research_id = new_id("research")
        now = self.clock()
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO research(research_id,objective,status,created_at,updated_at,"
                "trace_id,request,budget) VALUES(?,?,?,?,?,?,?,?)",
                (research_id, objective, "created", now, now, trace_id,
                 json.dumps(dict(request), sort_keys=True),
                 json.dumps(dict(budget), sort_keys=True)),
            )
        return self.get_research(research_id)

    def set_status(self, research_id: str, status: str, *, error: str | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE research SET status=?,updated_at=?,error=? WHERE research_id=?",
                (status, self.clock(), error, research_id),
            )

    def save_result(self, research_id: str, result: Mapping[str, Any], status: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE research SET result=?,status=?,updated_at=?,error=NULL WHERE research_id=?",
                (json.dumps(dict(result), sort_keys=True), status, self.clock(), research_id),
            )

    def set_trace_id(self, research_id: str, trace_id: str) -> None:
        """Attach the executing trace to a research record (first value wins)."""
        if not trace_id:
            return
        with self._connect() as connection:
            connection.execute(
                "UPDATE research SET trace_id=? WHERE research_id=? AND trace_id IS NULL",
                (trace_id, research_id))

    def get_research(self, research_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM research WHERE research_id=?", (research_id,)
            ).fetchone()
        if row is None:
            raise InternetStoreError(f"unknown research: {research_id}")
        record = dict(row)
        for key in ("request", "budget", "result"):
            record[key] = json.loads(record[key]) if record[key] else None
        return record

    def list_research(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT research_id,objective,status,created_at,updated_at,trace_id "
                "FROM research ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
        return [dict(row) for row in rows]

    def event(self, research_id: str, stage: str, status: str,
              detail: Mapping[str, Any] | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO research_events(research_id,stage,status,detail,at) VALUES(?,?,?,?,?)",
                (research_id, stage, status,
                 json.dumps(dict(detail), sort_keys=True) if detail else None, self.clock()),
            )

    def events(self, research_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT seq,stage,status,detail,at FROM research_events "
                "WHERE research_id=? ORDER BY seq", (research_id,),
            ).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None}
                for row in rows]

    # ── queries ──────────────────────────────────────────────────────────
    def add_query(self, research_id: str, ordinal: int, text: str, facet: str,
                  provider: str | None = None) -> dict[str, Any]:
        query_id = new_id("query")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO research_queries(query_id,research_id,ordinal,text,facet,provider,"
                "status,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (query_id, research_id, ordinal, text, facet, provider, "planned", self.clock()),
            )
        return {"query_id": query_id, "ordinal": ordinal, "text": text, "facet": facet,
                "provider": provider, "status": "planned", "result_count": 0}

    def finish_query(self, query_id: str, *, status: str, result_count: int,
                     detail: Mapping[str, Any] | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE research_queries SET status=?,result_count=?,detail=? WHERE query_id=?",
                (status, result_count,
                 json.dumps(dict(detail), sort_keys=True) if detail else None, query_id),
            )

    def queries(self, research_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM research_queries WHERE research_id=? ORDER BY ordinal",
                (research_id,),
            ).fetchall()
        return [{**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None}
                for row in rows]

    # ── sources, documents, passages ─────────────────────────────────────
    def add_source(self, *, research_id: str, url: str, canonical_url: str, domain: str,
                   status: str, detail: str = "", content_type: str | None = None,
                   http_status: int | None = None, sha256: str | None = None,
                   size: int | None = None) -> dict[str, Any]:
        source_id = new_id("source")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO sources(source_id,research_id,url,canonical_url,domain,retrieved_at,"
                "content_type,http_status,sha256,bytes,status,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (source_id, research_id, url, canonical_url, domain, self.clock(), content_type,
                 http_status, sha256, size, status, detail),
            )
        return {"source_id": source_id, "research_id": research_id, "url": url,
                "canonical_url": canonical_url, "domain": domain, "status": status,
                "detail": detail, "content_type": content_type, "http_status": http_status,
                "sha256": sha256, "bytes": size}

    def update_source(self, source_id: str, **fields: Any) -> None:
        """Persist the outcome of acquisition for a source row.

        The in-memory dict is not the record: without this, a restart would show
        every source as `pending` even though extraction succeeded.
        """
        allowed = {"status", "detail", "sha256", "bytes", "content_type", "http_status",
                   "retrieved_at"}
        updates = {key: value for key, value in fields.items() if key in allowed}
        if not updates:
            return
        assignments = ", ".join(f"{key}=?" for key in updates)
        with self._connect() as connection:
            connection.execute(f"UPDATE sources SET {assignments} WHERE source_id=?",
                               [*updates.values(), source_id])

    def add_document(self, *, source_id: str, mime: str, parser: str, parser_version: str,
                     title: str | None, language: str | None, text: str,
                     warnings: Sequence[str], retrieved_at: float | None = None) -> dict[str, Any]:
        document_id = new_id("document")
        extracted = text_digest(text)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO documents(document_id,source_id,mime,parser,parser_version,title,"
                "language,text,warnings,extracted_sha256,retrieved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (document_id, source_id, mime, parser, parser_version, title, language, text,
                 json.dumps(list(warnings)), extracted, self.clock() if retrieved_at is None
                 else retrieved_at),
            )
        return {"document_id": document_id, "source_id": source_id, "mime": mime,
                "parser": parser, "parser_version": parser_version, "title": title,
                "language": language, "extracted_sha256": extracted,
                "warnings": list(warnings), "chars": len(text)}

    def add_passages(self, document_id: str, passages: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
        stored: list[dict[str, Any]] = []
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            for ordinal, passage in enumerate(passages):
                passage_id = new_id("passage")
                text = str(passage["text"])
                digest_value = text_digest(text)
                connection.execute(
                    "INSERT INTO passages(passage_id,document_id,ordinal,section,page,text,"
                    "text_sha256) VALUES(?,?,?,?,?,?,?)",
                    (passage_id, document_id, ordinal, passage.get("section"),
                     passage.get("page"), text, digest_value),
                )
                connection.execute(
                    "INSERT INTO passage_fts(passage_id,document_id,text) VALUES(?,?,?)",
                    (passage_id, document_id, text),
                )
                stored.append({"passage_id": passage_id, "document_id": document_id,
                               "ordinal": ordinal, "section": passage.get("section"),
                               "page": passage.get("page"), "text": text,
                               "text_sha256": digest_value})
        return stored

    def document_for_source(self, source_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM documents WHERE source_id=? ORDER BY version DESC LIMIT 1",
                (source_id,),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        record["warnings"] = json.loads(record["warnings"])
        return record

    def passages_for_documents(self, document_ids: Sequence[str], *,
                               limit: int = 20) -> list[dict[str, Any]]:
        """Stored passages in document order, for an explicitly unranked view.

        Used only when a lexical query matches nothing but the fetched sources
        did yield passages; the caller labels the result as unranked instead of
        implying a relevance order that does not exist.
        """
        ids = [document_id for document_id in document_ids if document_id]
        if not ids:
            return []
        placeholders = ",".join("?" for _ in ids)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT passage_id,document_id,ordinal,section,page,text,text_sha256 "
                f"FROM passages WHERE document_id IN ({placeholders}) "
                f"ORDER BY document_id,ordinal LIMIT ?",
                (*ids, max(1, min(int(limit), 100))),
            ).fetchall()
        return [dict(row) for row in rows]

    def passage(self, passage_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT p.*, d.source_id, s.canonical_url, s.domain, s.retrieved_at "
                "FROM passages p JOIN documents d ON d.document_id=p.document_id "
                "JOIN sources s ON s.source_id=d.source_id WHERE p.passage_id=?",
                (passage_id,),
            ).fetchone()
        return dict(row) if row else None

    # ── lexical retrieval ────────────────────────────────────────────────
    def search_passages(self, query: str, *, research_id: str | None = None,
                        limit: int = 20) -> list[dict[str, Any]]:
        """FTS5 BM25 lexical search, optionally constrained to one research."""
        terms = _fts_query(query)
        if not terms:
            return []
        sql = (
            "SELECT p.passage_id, p.document_id, p.text, p.page, p.section, "
            "d.source_id, s.canonical_url, s.domain, "
            "bm25(passage_fts) AS rank "
            "FROM passage_fts JOIN passages p ON p.passage_id=passage_fts.passage_id "
            "JOIN documents d ON d.document_id=p.document_id "
            "JOIN sources s ON s.source_id=d.source_id "
            "WHERE passage_fts MATCH ?"
        )
        parameters: list[Any] = [terms]
        if research_id:
            sql += " AND s.research_id=?"
            parameters.append(research_id)
        sql += " ORDER BY rank LIMIT ?"
        parameters.append(max(1, min(int(limit), 100)))
        with self._connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        return [{**dict(row), "mode": "lexical"} for row in rows]

    # ── claims, evidence, citations ──────────────────────────────────────
    # ── vector index (R21 semantic retrieval) ───────────────────────────
    def put_vectors(self, rows: Sequence[Mapping[str, Any]], *, model_id: str,
                    model_version: str, weights_sha256: str, dimensions: int,
                    dtype: str = "float32") -> int:
        """Upsert passage vectors for one model identity.

        The vector is stored as packed float32 rather than JSON: it is an index
        structure, not a document, and packing keeps a page of 400 passages a few
        hundred kilobytes instead of several megabytes.
        """
        import array

        now = self.clock()
        written = 0
        with self._connect() as connection:
            for row in rows:
                vector = list(row.get("vector") or ())
                if len(vector) != dimensions:
                    continue
                packed = array.array("f", vector).tobytes()
                connection.execute(
                    "INSERT OR REPLACE INTO passage_vectors(passage_id,model_id,model_version,"
                    "weights_sha256,dimensions,dtype,vector,created_at) VALUES(?,?,?,?,?,?,?,?)",
                    (row["passage_id"], model_id, model_version, weights_sha256,
                     dimensions, dtype, packed, now))
                written += 1
        return written

    def vector_index_identity(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT model_id, model_version, weights_sha256, dimensions, dtype, "
                "COUNT(*) AS vectors FROM passage_vectors "
                "GROUP BY model_id, model_version, weights_sha256, dimensions, dtype"
            ).fetchall()
        return [dict(row) for row in rows]

    def semantic_search(self, query_vector: Sequence[float], *, model_id: str,
                        weights_sha256: str, dimensions: int,
                        research_id: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Cosine similarity over vectors from exactly one model identity.

        Rows indexed by a different model or weights digest are excluded rather
        than compared; a mixed index would return confident nonsense.
        """
        import array

        from modules.internet.embeddings import cosine

        sql = ("SELECT v.passage_id, v.vector, p.document_id, p.text, p.page, p.section, "
               "d.source_id, s.canonical_url, s.domain "
               "FROM passage_vectors v JOIN passages p ON p.passage_id=v.passage_id "
               "JOIN documents d ON d.document_id=p.document_id "
               "JOIN sources s ON s.source_id=d.source_id "
               "WHERE v.model_id=? AND v.weights_sha256=? AND v.dimensions=?")
        parameters: list[Any] = [model_id, weights_sha256, dimensions]
        if research_id:
            sql += " AND s.research_id=?"
            parameters.append(research_id)
        with self._connect() as connection:
            rows = connection.execute(sql, parameters).fetchall()
        scored: list[dict[str, Any]] = []
        for row in rows:
            packed = array.array("f")
            packed.frombytes(row["vector"])
            try:
                score = cosine(query_vector, list(packed))
            except ValueError:
                continue
            scored.append({**{key: row[key] for key in row.keys() if key != "vector"},
                           "score": round(score, 6), "mode": "semantic"})
        scored.sort(key=lambda item: (-item["score"], item["passage_id"]))
        return scored[:max(1, min(int(limit), 100))]

    def add_claim(self, *, research_id: str, text: str, claim_type: str,
                  verification_status: str, assessment: Mapping[str, Any]) -> dict[str, Any]:
        claim_id = new_id("claim")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO claims(claim_id,research_id,text,claim_type,verification_status,"
                "assessment,created_at) VALUES(?,?,?,?,?,?,?)",
                (claim_id, research_id, text, claim_type, verification_status,
                 json.dumps(dict(assessment), sort_keys=True), self.clock()),
            )
        return {"claim_id": claim_id, "research_id": research_id, "text": text,
                "claim_type": claim_type, "verification_status": verification_status,
                "assessment": dict(assessment)}

    def add_evidence(self, *, claim_id: str, source_id: str, document_id: str,
                     passage_id: str, relationship: str, quote: str,
                     location: Mapping[str, Any]) -> dict[str, Any]:
        evidence_id = new_id("evidence")
        content_sha = text_digest(quote)
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO evidence(evidence_id,claim_id,source_id,document_id,passage_id,"
                "relationship,quote,content_sha256,location,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (evidence_id, claim_id, source_id, document_id, passage_id, relationship, quote,
                 content_sha, json.dumps(dict(location), sort_keys=True), self.clock()),
            )
        return {"evidence_id": evidence_id, "claim_id": claim_id, "source_id": source_id,
                "document_id": document_id, "passage_id": passage_id,
                "relationship": relationship, "quote": quote, "content_sha256": content_sha,
                "location": dict(location)}

    def claims(self, research_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            claim_rows = connection.execute(
                "SELECT * FROM claims WHERE research_id=? ORDER BY created_at", (research_id,)
            ).fetchall()
            claims = []
            for row in claim_rows:
                evidence_rows = connection.execute(
                    "SELECT * FROM evidence WHERE claim_id=? ORDER BY created_at",
                    (row["claim_id"],),
                ).fetchall()
                claim = dict(row)
                claim["assessment"] = json.loads(claim["assessment"])
                claim["evidence"] = []
                for item in evidence_rows:
                    record = dict(item)
                    record["location"] = json.loads(record["location"])
                    claim["evidence"].append(record)
                claims.append(claim)
        return claims

    def add_citation(self, *, research_id: str, claim_id: str, evidence_id: str,
                     resolved: bool, detail: Mapping[str, Any]) -> dict[str, Any]:
        citation_id = new_id("citation")
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO citations(citation_id,research_id,claim_id,evidence_id,resolved,"
                "detail,created_at) VALUES(?,?,?,?,?,?,?)",
                (citation_id, research_id, claim_id, evidence_id, int(resolved),
                 json.dumps(dict(detail), sort_keys=True), self.clock()),
            )
        return {"citation_id": citation_id, "claim_id": claim_id, "evidence_id": evidence_id,
                "resolved": resolved, "detail": dict(detail)}

    def citations(self, research_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM citations WHERE research_id=? ORDER BY created_at",
                (research_id,),
            ).fetchall()
        return [{**dict(row), "resolved": bool(row["resolved"]),
                 "detail": json.loads(row["detail"])} for row in rows]

    def sources(self, research_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM sources WHERE research_id=? ORDER BY retrieved_at",
                (research_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def documents(self, research_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT d.* FROM documents d JOIN sources s ON s.source_id=d.source_id "
                "WHERE s.research_id=? ORDER BY d.retrieved_at", (research_id,),
            ).fetchall()
        records = []
        for row in rows:
            record = dict(row)
            record["warnings"] = json.loads(record["warnings"])
            record.pop("text", None)  # the API never ships whole documents by default
            records.append(record)
        return records

    # ── HTTP cache (RFC 9111 subset) ─────────────────────────────────────
    def cached(self, cache_key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM http_cache WHERE cache_key=?", (cache_key,)
            ).fetchone()
        if row is None:
            return None
        if float(row["expires_at"]) <= self.clock():
            with self._connect() as connection:
                connection.execute("DELETE FROM http_cache WHERE cache_key=?", (cache_key,))
            return None
        return {"status": row["status"], "content_type": row["content_type"],
                "sha256": row["sha256"], "body": row["body"], "fetched_at": row["fetched_at"]}

    def cache(self, cache_key: str, *, url: str, status: int, content_type: str | None,
              sha256: str, body: bytes, ttl_seconds: float) -> None:
        if len(body) > MAX_CACHED_BYTES:
            return  # large bodies are not cached; the source record keeps the hash
        now = self.clock()
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO http_cache(cache_key,url,fetched_at,expires_at,status,"
                "content_type,sha256,body) VALUES(?,?,?,?,?,?,?,?)",
                (cache_key, url, now, now + max(0.0, ttl_seconds), status, content_type,
                 sha256, body),
            )

    # ── deletion (research) ──────────────────────────────────────────────
    def delete_research(self, research_id: str) -> dict[str, Any]:
        """Delete a research record and everything derived from it.

        Cascades remove queries, sources, documents, passages, claims, evidence
        and citations. The FTS table has no foreign key, so its rows are removed
        explicitly here — a deletion that leaves searchable text behind is not a
        deletion.
        """
        with self._connect() as connection:
            passage_rows = connection.execute(
                "SELECT p.passage_id FROM passages p JOIN documents d ON d.document_id=p.document_id "
                "JOIN sources s ON s.source_id=d.source_id WHERE s.research_id=?",
                (research_id,),
            ).fetchall()
            connection.execute("BEGIN IMMEDIATE")
            for row in passage_rows:
                connection.execute("DELETE FROM passage_fts WHERE passage_id=?", (row["passage_id"],))
                connection.execute("DELETE FROM passage_vectors WHERE passage_id=?", (row["passage_id"],))
            connection.execute("DELETE FROM research WHERE research_id=?", (research_id,))
        return {"research_id": research_id, "passages_unindexed": len(passage_rows)}


def _fts_query(text: str) -> str:
    """Turn a user query into a safe FTS5 MATCH expression.

    FTS5 treats many characters as operators. Every token is quoted, so a query
    containing `OR`, `*` or a quote cannot become a syntax error or a different
    expression than the caller wrote.
    """
    import re

    tokens = [token for token in re.findall(r"[A-Za-z0-9_]{2,}", text or "")][:24]
    if not tokens:
        return ""
    return " OR ".join(f'"{token}"' for token in tokens)


def canonical_url(url: str) -> str:
    """RFC 3986-style normalisation for identity, not for fetching."""
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url.strip())
    scheme = (parts.scheme or "https").lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    # Fragments identify a place inside a document, not a different document.
    return urlunsplit((scheme, netloc, path, query, ""))


def domain_of(url: str) -> str:
    from urllib.parse import urlsplit

    return (urlsplit(url).hostname or "").lower()


__all__ = ["InternetStore", "InternetStoreError", "SCHEMA_VERSION", "canonical_url",
           "default_path", "digest", "domain_of", "new_id", "text_digest"]
