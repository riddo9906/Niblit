"""Persistent browser history owned by Core.

Rows are stored in SQLite under the shared Niblit data directory. Only
http(s) visits are recorded. Consecutive visits to the same URL for one profile
collapse into one row, and the table is bounded so it cannot grow without end.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from modules.data_paths import data_directory
from modules.browser.session import BrowserError, validate_url

MAX_HISTORY_ROWS = 5000


def _browser_dir() -> Path:
    path = data_directory() / "browser"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat().replace("+00:00", "Z")


class BrowserHistoryStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else _browser_dir() / "history.sqlite3"
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS browser_history ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "url TEXT NOT NULL, title TEXT NOT NULL DEFAULT '',"
                "profile TEXT NOT NULL DEFAULT 'default',"
                "session_id TEXT NOT NULL DEFAULT '', tab_id TEXT NOT NULL DEFAULT '',"
                "visited_at TEXT NOT NULL)"
            )
            db.execute("CREATE INDEX IF NOT EXISTS idx_browser_history_visited ON browser_history(visited_at DESC)")

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def record(self, url: str, *, title: str = "", profile: str = "default",
               session_id: str = "", tab_id: str = "", at: float | None = None) -> dict[str, Any]:
        try:
            clean = validate_url(url)
        except BrowserError as exc:
            raise BrowserError("history_invalid_url", exc.detail) from exc
        profile = (profile or "default")[:32]
        title = str(title or "")[:200]
        visited = _iso(at)
        with self._lock:
            db = self._connect()
            try:
                last = db.execute(
                    "SELECT * FROM browser_history WHERE profile=? ORDER BY id DESC LIMIT 1",
                    (profile,),
                ).fetchone()
                if last is not None and last["url"] == clean:
                    db.execute(
                        "UPDATE browser_history SET title=?, visited_at=?, session_id=?, tab_id=? WHERE id=?",
                        (title or last["title"], visited, session_id[:120], tab_id[:120], last["id"]),
                    )
                    db.commit()
                    row = db.execute("SELECT * FROM browser_history WHERE id=?", (last["id"],)).fetchone()
                    return {**dict(row), "deduped": True}
                cursor = db.execute(
                    "INSERT INTO browser_history(url,title,profile,session_id,tab_id,visited_at) VALUES(?,?,?,?,?,?)",
                    (clean, title, profile, session_id[:120], tab_id[:120], visited),
                )
                db.execute(
                    "DELETE FROM browser_history WHERE id NOT IN "
                    "(SELECT id FROM browser_history ORDER BY id DESC LIMIT ?)",
                    (MAX_HISTORY_ROWS,),
                )
                db.commit()
                row = db.execute("SELECT * FROM browser_history WHERE id=?", (cursor.lastrowid,)).fetchone()
                return {**dict(row), "deduped": False}
            finally:
                db.close()

    def list(self, *, query: str = "", limit: int = 100, profile: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(int(limit), 500))
        clauses, params = [], []
        if query and query.strip():
            needle = "%" + query.strip().replace("%", "").replace("_", "")[:200] + "%"
            clauses.append("(url LIKE ? OR title LIKE ?)")
            params.extend([needle, needle])
        if profile:
            clauses.append("profile=?")
            params.append(profile[:32])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(limit)
        with self._lock:
            db = self._connect()
            try:
                rows = db.execute(
                    f"SELECT * FROM browser_history {where} ORDER BY id DESC LIMIT ?", params
                ).fetchall()
                return [dict(row) for row in rows]
            finally:
                db.close()

    def delete(self, entry_id: int) -> bool:
        with self._lock:
            db = self._connect()
            try:
                cursor = db.execute("DELETE FROM browser_history WHERE id=?", (int(entry_id),))
                db.commit()
                return cursor.rowcount > 0
            finally:
                db.close()

    def clear(self, *, profile: str | None = None) -> int:
        with self._lock:
            db = self._connect()
            try:
                if profile:
                    cursor = db.execute("DELETE FROM browser_history WHERE profile=?", (profile[:32],))
                else:
                    cursor = db.execute("DELETE FROM browser_history")
                db.commit()
                return cursor.rowcount
            finally:
                db.close()


def get_browser_history() -> BrowserHistoryStore:
    return _cached("history", BrowserHistoryStore)


_CACHE: dict[tuple[str, str], Any] = {}
_CACHE_LOCK = threading.RLock()


def _cached(kind: str, factory: Any) -> Any:
    from modules import data_paths
    key = (kind, str(data_paths.data_directory()))
    with _CACHE_LOCK:
        if key not in _CACHE:
            _CACHE[key] = factory()
        return _CACHE[key]
