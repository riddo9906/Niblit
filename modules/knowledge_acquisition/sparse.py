"""Sparse keyword index for exact words and identifiers.

The dense index answers "what does this mean"; this index answers "which
passage contains this exact word, identifier or code token". It is a small
inverted table in the same SQLite memory file, weighted by term kind, and it
is rebuilt for a record when that record is ingested.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Iterable

_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+#/-]{1,60}")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:#/-]*\d[A-Za-z0-9_.:#/-]*")
_STOP = frozenset("""
a an and are as at be by for from has have in into is it its of on or that the
their this to was were will with without not no can could should would may
""".split())


def terms(text: str, *, keywords: Iterable[str] = (), entities: Iterable[str] = ()) -> dict[str, float]:
    """Weighted terms: identifiers 3.0, supplied keywords 2.0, body words 1.0."""
    weighted: dict[str, float] = {}
    for token in _TOKEN.findall(str(text or "")):
        lowered = token.casefold()
        if len(lowered) < 3 or lowered in _STOP:
            continue
        weight = 3.0 if _IDENTIFIER.fullmatch(token) else 1.0
        weighted[lowered] = max(weighted.get(lowered, 0.0), weight)
    for value in list(keywords) + list(entities):
        for token in _TOKEN.findall(str(value or "")):
            lowered = token.casefold()
            if len(lowered) >= 3:
                weighted[lowered] = max(weighted.get(lowered, 0.0), 2.0)
    return weighted


class SparseKeywordIndex:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._init()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    def _init(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS knowledge_terms(
                  record_id TEXT NOT NULL, namespace TEXT NOT NULL,
                  principal TEXT NOT NULL, term TEXT NOT NULL,
                  weight REAL NOT NULL, PRIMARY KEY(record_id, term));
                CREATE INDEX IF NOT EXISTS knowledge_terms_lookup
                  ON knowledge_terms(namespace, principal, term);
            """)

    def index(self, record_id: str, *, namespace: str, principal: str, text: str,
              keywords: Iterable[str] = (), entities: Iterable[str] = ()) -> int:
        weighted = terms(text, keywords=keywords, entities=entities)
        with self._connect() as db:
            db.execute("DELETE FROM knowledge_terms WHERE record_id=?", (record_id,))
            db.executemany(
                "INSERT OR REPLACE INTO knowledge_terms(record_id,namespace,principal,term,weight)"
                " VALUES(?,?,?,?,?)",
                [(record_id, namespace, principal, term, weight)
                 for term, weight in sorted(weighted.items())],
            )
        return len(weighted)

    def search(self, query: str, *, namespace: str, principal: str, limit: int = 16) -> dict[str, float]:
        wanted = [term for term in terms(query)]
        if not wanted:
            return {}
        placeholders = ",".join("?" for _ in wanted)
        with self._connect() as db:
            rows = db.execute(
                "SELECT record_id, SUM(weight) AS score FROM knowledge_terms"
                f" WHERE namespace=? AND principal=? AND term IN ({placeholders})"
                " GROUP BY record_id ORDER BY score DESC LIMIT ?",
                (namespace, principal, *wanted, max(1, min(limit, 100))),
            ).fetchall()
        return {row["record_id"]: float(row["score"]) for row in rows}

    def count(self, *, namespace: str, principal: str) -> int:
        with self._connect() as db:
            return int(db.execute(
                "SELECT COUNT(DISTINCT record_id) FROM knowledge_terms"
                " WHERE namespace=? AND principal=?", (namespace, principal)).fetchone()[0])


__all__ = ["SparseKeywordIndex", "terms"]
