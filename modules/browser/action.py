"""Approved browser actions waiting for the desktop renderer.

Core is the authority. A model or operator request is approved through the
existing single-use approval authority before it reaches this store. This store
only records the approved action, its canonical digest, and the observation the
renderer reports after running it. The Rust host is an effect adapter: it runs
the bounded action in the active child view and never authorizes anything.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from modules.data_paths import data_directory


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat().replace("+00:00", "Z")


class BrowserActionStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path) if path else data_directory() / "browser" / "actions.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS browser_actions ("
                "id TEXT PRIMARY KEY, session_id TEXT NOT NULL, tab_id TEXT NOT NULL,"
                "page_url TEXT NOT NULL DEFAULT '', action TEXT NOT NULL,"
                "arguments_json TEXT NOT NULL, status TEXT NOT NULL,"
                "approval_digest TEXT NOT NULL DEFAULT '', requested_by TEXT NOT NULL DEFAULT 'model',"
                "observation_json TEXT NOT NULL DEFAULT '', error TEXT NOT NULL DEFAULT '',"
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    def _row(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        if row is None:
            return None
        data = dict(row)
        data["arguments"] = json.loads(data.pop("arguments_json") or "{}")
        observation = data.pop("observation_json")
        data["observation"] = json.loads(observation) if observation else None
        return data

    def create(self, *, session_id: str, tab_id: str, page_url: str, action: str,
               arguments: dict[str, Any], approval_digest: str = "",
               requested_by: str = "model") -> dict[str, Any]:
        now = _iso()
        action_id = f"action-{int(time.time() * 1000):x}-{time.monotonic_ns() % 0xffff:04x}"
        with self._lock:
            db = self._connect()
            try:
                db.execute(
                    "INSERT INTO browser_actions(id,session_id,tab_id,page_url,action,arguments_json,"
                    "status,approval_digest,requested_by,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (action_id, session_id[:120], tab_id[:120], page_url[:2048], action[:40],
                     json.dumps(arguments, sort_keys=True)[:8000], "pending", approval_digest,
                     requested_by[:60], now, now),
                )
                db.commit()
                row = db.execute("SELECT * FROM browser_actions WHERE id=?", (action_id,)).fetchone()
                return self._row(row) or {}
            finally:
                db.close()

    def list(self, *, session_id: str | None = None, status: str | None = None,
             limit: int = 50) -> list[dict[str, Any]]:
        clauses, params = [], []
        if session_id:
            clauses.append("session_id=?")
            params.append(session_id[:120])
        if status:
            clauses.append("status=?")
            params.append(status[:20])
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        params.append(max(1, min(int(limit), 200)))
        with self._lock:
            db = self._connect()
            try:
                rows = db.execute(
                    f"SELECT * FROM browser_actions {where} ORDER BY created_at ASC LIMIT ?", params
                ).fetchall()
                return [self._row(row) or {} for row in rows]
            finally:
                db.close()

    def get(self, action_id: str) -> dict[str, Any] | None:
        with self._lock:
            db = self._connect()
            try:
                return self._row(db.execute("SELECT * FROM browser_actions WHERE id=?", (action_id,)).fetchone())
            finally:
                db.close()

    def complete(self, action_id: str, *, observation: dict[str, Any] | None = None,
                 error: str = "", status: str = "completed") -> dict[str, Any]:
        now = _iso()
        with self._lock:
            db = self._connect()
            try:
                current = db.execute("SELECT status FROM browser_actions WHERE id=?", (action_id,)).fetchone()
                if current is None:
                    raise KeyError(action_id)
                if current["status"] != "pending":
                    raise ValueError("action_already_resolved")
                db.execute(
                    "UPDATE browser_actions SET status=?, observation_json=?, error=?, updated_at=? WHERE id=?",
                    (status, json.dumps(observation or {}, default=str)[:8000], error[:500], now, action_id),
                )
                db.commit()
                row = db.execute("SELECT * FROM browser_actions WHERE id=?", (action_id,)).fetchone()
                return self._row(row) or {}
            finally:
                db.close()


def get_browser_action_store() -> BrowserActionStore:
    from modules.browser.history import _cached
    return _cached("actions", BrowserActionStore)
