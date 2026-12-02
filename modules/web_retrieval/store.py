"""SQLite-backed index and knowledge graph.

The store is the durable, inspectable half of retrieval.  Four structures, each
answering a different question:

``documents`` / ``chunks``
    What was ingested, from where, with which content digest, split into
    passages.  Every row keeps its provenance so a result can be traced to a
    URL and a byte range of text.
``postings``
    A positional inverted index: ``term -> (chunk, term frequency, positions)``.
    This is the standard inverted file of IR (Salton & McGill, 1983) and the
    only structure needed to compute BM25 and phrase matches.
``links``
    A typed directed graph between documents (``hyperlink``, ``citation``,
    ``same_origin``), which is what PageRank and spreading activation walk.
``entities`` / ``document_entities``
    A semantic layer: named phrases and where they occur.  Linking documents
    through shared entities is what lets a query about "rotary embeddings"
    reach a passage that only says "RoPE".

Concurrency: one connection per operation with WAL enabled, so a crawl can
ingest while a search reads.  Schema changes are versioned in ``meta``.
"""

from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    canonical_url TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    content_sha256 TEXT NOT NULL,
    fetched_at TEXT NOT NULL,
    content_type TEXT NOT NULL DEFAULT '',
    byte_size INTEGER NOT NULL DEFAULT 0,
    word_count INTEGER NOT NULL DEFAULT 0,
    source_kind TEXT NOT NULL DEFAULT 'web',
    crawl_run INTEGER
);

CREATE TABLE IF NOT EXISTS chunks (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    ordinal INTEGER NOT NULL,
    heading TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL,
    length INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_document ON chunks(document_id);

CREATE TABLE IF NOT EXISTS postings (
    term TEXT NOT NULL,
    chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,
    tf INTEGER NOT NULL,
    positions BLOB NOT NULL,
    PRIMARY KEY (term, chunk_id)
);
CREATE INDEX IF NOT EXISTS postings_term ON postings(term);

CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY,
    src_document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    dst_url TEXT NOT NULL,
    dst_document_id INTEGER REFERENCES documents(id) ON DELETE SET NULL,
    anchor TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT 'hyperlink'
);
CREATE INDEX IF NOT EXISTS links_src ON links(src_document_id);
CREATE INDEX IF NOT EXISTS links_dst ON links(dst_document_id);
CREATE INDEX IF NOT EXISTS links_dst_url ON links(dst_url);

CREATE TABLE IF NOT EXISTS entities (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'phrase'
);

CREATE TABLE IF NOT EXISTS document_entities (
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    entity_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (document_id, entity_id)
);

CREATE TABLE IF NOT EXISTS crawl_runs (
    id INTEGER PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    seed TEXT NOT NULL,
    policy TEXT NOT NULL DEFAULT '{}',
    documents INTEGER NOT NULL DEFAULT 0,
    errors INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(frozen=True)
class DocumentRecord:
    """One ingested document."""

    url: str
    canonical_url: str
    title: str
    description: str
    content_sha256: str
    fetched_at: str
    content_type: str = "text/html"
    byte_size: int = 0
    word_count: int = 0
    source_kind: str = "web"
    crawl_run: int | None = None


@dataclass(frozen=True)
class ChunkRecord:
    """One passage of a document, with its postings."""

    ordinal: int
    heading: str
    text: str
    term_frequencies: dict[str, int]
    positions: dict[str, list[int]]

    @property
    def length(self) -> int:
        return sum(self.term_frequencies.values())


class Store:
    """Thin, explicit data-access layer.  No retrieval logic lives here."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)
            connection.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    @classmethod
    def in_memory(cls) -> "Store":
        return cls(":memory:")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path))
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        if str(self.path) != ":memory:":
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = NORMAL")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    # -- ingestion ---------------------------------------------------------
    def upsert_document(self, record: DocumentRecord, chunks: Sequence[ChunkRecord]) -> tuple[int, bool]:
        """Insert or replace a document and its passages.

        Returns ``(document_id, changed)``.  A re-fetch whose normalised text
        digest is unchanged keeps the existing row and writes nothing, so a
        repeated crawl does not churn the index.
        """
        with self._connect() as connection:
            existing = connection.execute(
                "SELECT id, content_sha256 FROM documents WHERE url = ?", (record.url,)
            ).fetchone()
            if existing and existing["content_sha256"] == record.content_sha256:
                connection.execute(
                    "UPDATE documents SET fetched_at = ? WHERE id = ?", (record.fetched_at, existing["id"])
                )
                return int(existing["id"]), False
            if existing:
                document_id = int(existing["id"])
                connection.execute(
                    """
                    UPDATE documents SET canonical_url=?, title=?, description=?, content_sha256=?,
                        fetched_at=?, content_type=?, byte_size=?, word_count=?, source_kind=?, crawl_run=?
                    WHERE id=?
                    """,
                    (
                        record.canonical_url,
                        record.title,
                        record.description,
                        record.content_sha256,
                        record.fetched_at,
                        record.content_type,
                        record.byte_size,
                        record.word_count,
                        record.source_kind,
                        record.crawl_run,
                        document_id,
                    ),
                )
                connection.execute("DELETE FROM chunks WHERE document_id = ?", (document_id,))
                connection.execute("DELETE FROM document_entities WHERE document_id = ?", (document_id,))
            else:
                cursor = connection.execute(
                    """
                    INSERT INTO documents(url, canonical_url, title, description, content_sha256,
                        fetched_at, content_type, byte_size, word_count, source_kind, crawl_run)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.url,
                        record.canonical_url,
                        record.title,
                        record.description,
                        record.content_sha256,
                        record.fetched_at,
                        record.content_type,
                        record.byte_size,
                        record.word_count,
                        record.source_kind,
                        record.crawl_run,
                    ),
                )
                document_id = int(cursor.lastrowid)
            for chunk in chunks:
                cursor = connection.execute(
                    "INSERT INTO chunks(document_id, ordinal, heading, text, length) VALUES (?, ?, ?, ?, ?)",
                    (document_id, chunk.ordinal, chunk.heading, chunk.text, chunk.length),
                )
                chunk_id = int(cursor.lastrowid)
                connection.executemany(
                    "INSERT INTO postings(term, chunk_id, tf, positions) VALUES (?, ?, ?, ?)",
                    [
                        (term, chunk_id, frequency, json.dumps(chunk.positions.get(term, [])))
                        for term, frequency in chunk.term_frequencies.items()
                    ],
                )
            # Links that pointed at this URL but could not resolve earlier now can.
            connection.execute(
                "UPDATE links SET dst_document_id = ? WHERE dst_url = ?", (document_id, record.url)
            )
            return document_id, True

    def add_links(self, document_id: int, links: Iterable[tuple[str, str, str]]) -> int:
        """Record ``(dst_url, anchor, kind)`` edges from one document."""
        written = 0
        with self._connect() as connection:
            connection.execute("DELETE FROM links WHERE src_document_id = ?", (document_id,))
            for dst_url, anchor, kind in links:
                target = connection.execute("SELECT id FROM documents WHERE url = ?", (dst_url,)).fetchone()
                connection.execute(
                    "INSERT INTO links(src_document_id, dst_url, dst_document_id, anchor, kind) VALUES (?, ?, ?, ?, ?)",
                    (document_id, dst_url, target["id"] if target else None, anchor, kind),
                )
                written += 1
        return written

    def add_entities(self, document_id: int, entities: Iterable[tuple[str, str, int]]) -> None:
        with self._connect() as connection:
            for name, kind, count in entities:
                connection.execute(
                    "INSERT INTO entities(name, kind) VALUES (?, ?) ON CONFLICT(name) DO NOTHING", (name, kind)
                )
                entity = connection.execute("SELECT id FROM entities WHERE name = ?", (name,)).fetchone()
                connection.execute(
                    """
                    INSERT INTO document_entities(document_id, entity_id, count) VALUES (?, ?, ?)
                    ON CONFLICT(document_id, entity_id) DO UPDATE SET count = count + excluded.count
                    """,
                    (document_id, entity["id"], count),
                )

    # -- crawl bookkeeping -------------------------------------------------
    def start_run(self, seed: str, policy: dict[str, Any]) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "INSERT INTO crawl_runs(started_at, seed, policy) VALUES (?, ?, ?)",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), seed, json.dumps(policy, sort_keys=True)),
            )
            return int(cursor.lastrowid)

    def finish_run(self, run_id: int, *, documents: int, errors: int) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE crawl_runs SET finished_at=?, documents=?, errors=? WHERE id=?",
                (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), documents, errors, run_id),
            )

    # -- reads used by retrieval ------------------------------------------
    def document_count(self) -> int:
        with self._connect() as connection:
            return int(connection.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"])

    def document_ids(self) -> list[int]:
        """Every document id, ordered — the node set for graph ranking."""
        with self._connect() as connection:
            return [int(row[0]) for row in connection.execute("SELECT id FROM documents ORDER BY id").fetchall()]

    def corpus_statistics(self) -> dict[str, Any]:
        """Counts needed by BM25: documents, chunks, mean chunk length, terms."""
        with self._connect() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS chunks, COALESCE(AVG(length), 0) AS average FROM chunks"
            ).fetchone()
            terms = connection.execute("SELECT COUNT(DISTINCT term) AS c FROM postings").fetchone()["c"]
            documents = connection.execute("SELECT COUNT(*) AS c FROM documents").fetchone()["c"]
            links = connection.execute("SELECT COUNT(*) AS c FROM links").fetchone()["c"]
            entities = connection.execute("SELECT COUNT(*) AS c FROM entities").fetchone()["c"]
        return {
            "documents": int(documents),
            "chunks": int(row["chunks"]),
            "average_chunk_length": float(row["average"]),
            "terms": int(terms),
            "links": int(links),
            "entities": int(entities),
        }

    def postings(self, terms: Sequence[str]) -> dict[str, list[sqlite3.Row]]:
        if not terms:
            return {}
        placeholders = ",".join("?" for _ in terms)
        result: dict[str, list[sqlite3.Row]] = {term: [] for term in terms}
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT p.term, p.chunk_id, p.tf, p.positions, c.document_id, c.length, c.heading, c.text
                FROM postings p JOIN chunks c ON c.id = p.chunk_id
                WHERE p.term IN ({placeholders})
                """,
                tuple(terms),
            ).fetchall()
        for row in rows:
            result[row["term"]].append(row)
        return result

    def chunk(self, chunk_id: int) -> sqlite3.Row | None:
        with self._connect() as connection:
            return connection.execute(
                """
                SELECT c.*, d.url, d.title, d.canonical_url, d.fetched_at
                FROM chunks c JOIN documents d ON d.id = c.document_id WHERE c.id = ?
                """,
                (chunk_id,),
            ).fetchone()

    def link_edges(self) -> list[tuple[int, int]]:
        """Resolved document→document edges, for PageRank."""
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT src_document_id, dst_document_id FROM links WHERE dst_document_id IS NOT NULL"
            ).fetchall()
        return [(int(row[0]), int(row[1])) for row in rows]

    def document_terms(self, document_ids: Sequence[int], limit: int = 40) -> dict[int, dict[str, int]]:
        """Aggregate term counts per document (for expansion and MMR)."""
        if not document_ids:
            return {}
        placeholders = ",".join("?" for _ in document_ids)
        with self._connect() as connection:
            rows = connection.execute(
                f"""
                SELECT c.document_id AS document_id, p.term, SUM(p.tf) AS tf
                FROM postings p JOIN chunks c ON c.id = p.chunk_id
                WHERE c.document_id IN ({placeholders})
                GROUP BY c.document_id, p.term ORDER BY tf DESC
                """,
                tuple(document_ids),
            ).fetchall()
        aggregated: dict[int, dict[str, int]] = {}
        for row in rows:
            bucket = aggregated.setdefault(int(row["document_id"]), {})
            if len(bucket) < limit and row["term"] not in bucket:
                bucket[row["term"]] = int(row["tf"])
        return aggregated

    def document_frequency(self, terms: Sequence[str]) -> dict[str, int]:
        if not terms:
            return {}
        placeholders = ",".join("?" for _ in terms)
        with self._connect() as connection:
            rows = connection.execute(
                f"SELECT term, COUNT(*) AS df FROM postings WHERE term IN ({placeholders}) GROUP BY term",
                tuple(terms),
            ).fetchall()
        return {row["term"]: int(row["df"]) for row in rows}

    def stats(self) -> dict[str, Any]:
        """Everything the CLI and the HTTP surface report."""
        payload = self.corpus_statistics()
        with self._connect() as connection:
            runs = [
                dict(row)
                for row in connection.execute(
                    "SELECT * FROM crawl_runs ORDER BY id DESC LIMIT 5"
                ).fetchall()
            ]
            top_entities = [
                {"name": row["name"], "documents": int(row["documents"])}
                for row in connection.execute(
                    """
                    SELECT e.name, COUNT(de.document_id) AS documents
                    FROM entities e JOIN document_entities de ON de.entity_id = e.id
                    GROUP BY e.id ORDER BY documents DESC, e.name LIMIT 10
                    """
                ).fetchall()
            ]
        payload["schema_version"] = SCHEMA_VERSION
        payload["recent_runs"] = runs
        payload["top_entities"] = top_entities
        return payload


def open_store(path: str | Path) -> Store:
    """Open (and initialise if needed) a store."""
    return Store(path)


__all__ = ["ChunkRecord", "DocumentRecord", "SCHEMA_VERSION", "Store", "open_store"]
