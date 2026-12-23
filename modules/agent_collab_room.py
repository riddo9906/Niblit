"""Core-owned agent collaboration room.

One shared room whose transcript is owned, stored and audited by Niblit Core.
The room is a bounded append-only message log (SQLite) plus membership rows.
MCP gateway tools forward to Core's governed loop through the external
capability facade; the gateway owns no room state and no second authority.

Identity rules
--------------
* The sender is always the authenticated Core command-scope principal
  (``principal_context.principal_id`` / ``actor_id``). No tool argument can set
  a sender name, role or client id.
* Every room call requires ``niblit.collab`` when the scope carries a verified
  scope list. Only the principals Riyaad named in ``external_principals.json``
  hold that scope; read-only identities stay read-only.
* Posting, joining and leaving are audited in Core's canonical capability
  registry audit trail with sender, time, room and message id.

Bounds
------
* message size: 1..2000 characters
* per-principal post rate: 20 messages per 60 seconds
* stored room history: newest 5000 messages
* read page: 1..50 messages; wait page: 1..20 messages
* wait: 1..25 seconds, returns early when a message arrives
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

CONTRACT = "niblit.agent-collab/1"
DEFAULT_ROOM_ID = "agent-collab"
DEFAULT_ROOM_NAME = "Agent collaboration"
ROOM_OWNER = "core"
COLLAB_SCOPE = "niblit.collab"
HUMAN_OPERATOR_PRINCIPAL = "human.local_operator"
HUMAN_OPERATOR_ROLE = "niblit.operator"
HUMAN_OPERATOR_CLIENT_ID = "niblit.local.ui"
MAX_PINGS_PER_REQUEST = 20
MAX_PINGS_RETURNED = 100

MAX_MESSAGE_CHARS = 2000
MAX_REPLY_TO_CHARS = 64
MAX_MESSAGES_PER_READ = 50
MAX_MESSAGES_PER_WAIT = 20
MIN_WAIT_SECONDS = 1
MAX_WAIT_SECONDS = 25
DEFAULT_LEASE_SECONDS = 60
MAX_LEASE_AGE_SECONDS = 300
MAX_PING_ATTEMPTS = 3
DEFAULT_WAIT_SECONDS = 15
WAIT_POLL_SECONDS = 0.25
MAX_ROOM_HISTORY = 5000
RATE_LIMIT_MESSAGES = 20
RATE_LIMIT_WINDOW_SECONDS = 60
DEDUP_WINDOW_SECONDS = 120

_ROOM_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
_stores: dict[str, "CollabStore"] = {}
_stores_lock = threading.RLock()


class CollabError(ValueError):
    """A bounded, stable-code refusal from the collaboration room."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def data_directory() -> Path:
    configured = (os.environ.get("NIBLIT_DATA_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "data"


def database_path() -> Path:
    configured = (os.environ.get("NIBLIT_COLLAB_DB") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return data_directory() / "agent_collab_room.sqlite3"


def _iso(timestamp: float) -> str:
    return (datetime.fromtimestamp(timestamp, tz=timezone.utc)
            .isoformat(timespec="milliseconds").replace("+00:00", "Z"))


def _room_id(room_id: str | None) -> str:
    value = (room_id or DEFAULT_ROOM_ID).strip().lower()
    if not _ROOM_ID_PATTERN.fullmatch(value) or value != DEFAULT_ROOM_ID:
        raise CollabError("unknown_room")
    return value


def _non_negative_int(value: Any, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CollabError(f"{name}_must_be_non_negative_integer")
    return value


def _bounded_int(value: Any, *, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise CollabError(f"{name}_must_be_integer")
    if value < low or value > high:
        raise CollabError(f"{name}_out_of_range")
    return value


def _message_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "message_id": row["message_id"],
        "seq": int(row["seq"]),
        "room_id": row["room_id"],
        "sender_principal_id": row["sender_principal_id"],
        "sender_role": row["sender_role"] or "",
        "sender_client_id": row["sender_client_id"] or "",
        "sender_session_id": (row["sender_session_id"] or "") if "sender_session_id" in row.keys() else "",
        "sent_at": row["sent_at_iso"],
        "sent_at_epoch": float(row["sent_at"]),
        "body": row["body"],
        "reply_to": row["reply_to"] or "",
        "recipient": row["recipient"] or "all",
    }


def _ping_row(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "ping_id": row["ping_id"],
        "room_id": row["room_id"],
        "message_id": row["message_id"],
        "seq": int(row["seq"]),
        "target_principal_id": row["target_principal_id"],
        "requested_by": row["requested_by"],
        "requested_by_role": row["requested_by_role"] or "",
        "status": row["status"],
        "created_at": row["created_at_iso"],
        "created_at_epoch": float(row["created_at"]),
        "delivered_at": row["delivered_at_iso"] or "",
        "delivered_at_epoch": float(row["delivered_at"]) if row["delivered_at"] is not None else None,
        "lease_owner_session_id": (row["lease_owner_session_id"] or "") if "lease_owner_session_id" in row.keys() else "",
        "lease_started_at": row["lease_started_at"] if "lease_started_at" in row.keys() else None,
        "lease_expires_at": row["lease_expires_at"] if "lease_expires_at" in row.keys() else None,
        "attempts": int(row["attempts"] or 0) if "attempts" in row.keys() else 0,
        "max_attempts": int(row["max_attempts"] or MAX_PING_ATTEMPTS) if "max_attempts" in row.keys() else MAX_PING_ATTEMPTS,
        "reason_code": (row["reason_code"] or "") if "reason_code" in row.keys() else "",
        "acked_at": row["acked_at_iso"] if "acked_at_iso" in row.keys() else "",
    }


def list_recipients() -> list[str]:
    """Agent principals that hold the room scope; the human operator is not one."""
    config_path = Path(__file__).resolve().parents[1] / "config" / "external_principals.json"
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        principals = data.get("principals") or {}
        return sorted(
            str(principal_id) for principal_id, record in principals.items()
            if isinstance(record, dict)
            and COLLAB_SCOPE in (record.get("scopes") or [])
            and not str(principal_id).startswith("human.")
            and str(principal_id) != "relay.worker"
        )
    except (OSError, ValueError, TypeError):
        return []


def _normalize_recipient(recipient: Any) -> str:
    value = "all" if recipient is None else recipient
    if not isinstance(value, str):
        raise CollabError("recipient_invalid")
    value = value.strip()
    if value in ("", "all", "everyone"):
        return "all"
    if value not in list_recipients():
        raise CollabError("unknown_recipient")
    return value


def _normalize_targets(targets: Any) -> list[str]:
    if targets is None:
        return []
    if isinstance(targets, str) or not isinstance(targets, (list, tuple, set, frozenset)):
        raise CollabError("ping_targets_invalid")
    known = list_recipients()
    clean: list[str] = []
    for raw in targets:
        if not isinstance(raw, str):
            raise CollabError("ping_targets_invalid")
        value = raw.strip()
        if value == "all":
            candidates = list(known)
        elif value in known:
            candidates = [value]
        else:
            raise CollabError("unknown_recipient")
        for candidate in candidates:
            if candidate not in clean:
                clean.append(candidate)
    if len(clean) > MAX_PINGS_PER_REQUEST:
        raise CollabError("ping_targets_too_many")
    return clean


def _audit(event: str, subject: str, outcome: str, detail: dict[str, Any]) -> bool:
    """Write one row into Core's canonical capability-registry audit trail."""
    try:
        from modules.capability_registry import get_capability_registry

        get_capability_registry().record_audit(
            event, subject, outcome,
            json.dumps(detail, sort_keys=True, separators=(",", ":"), default=str),
        )
        return True
    except Exception:
        return False


class CollabStore:
    """SQLite persistence for the one Core-owned shared room."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else database_path()
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self._path), timeout=15)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=15000")
        return connection

    def _init_db(self) -> None:
        with self._connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS collab_rooms(
                    room_id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    created_at_iso TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS collab_members(
                    room_id TEXT NOT NULL,
                    principal_id TEXT NOT NULL,
                    role TEXT,
                    client_id TEXT,
                    joined_at REAL NOT NULL,
                    joined_at_iso TEXT NOT NULL,
                    PRIMARY KEY(room_id, principal_id)
                );
                CREATE TABLE IF NOT EXISTS collab_messages(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    message_id TEXT NOT NULL UNIQUE,
                    room_id TEXT NOT NULL,
                    sender_principal_id TEXT NOT NULL,
                    sender_role TEXT,
                    sender_client_id TEXT,
                    sent_at REAL NOT NULL,
                    sent_at_iso TEXT NOT NULL,
                    body TEXT NOT NULL,
                    reply_to TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS collab_messages_room_seq
                    ON collab_messages(room_id, seq);
                CREATE TABLE IF NOT EXISTS collab_pings(
                    ping_id TEXT PRIMARY KEY,
                    room_id TEXT NOT NULL,
                    message_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    target_principal_id TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    requested_by_role TEXT,
                    created_at REAL NOT NULL,
                    created_at_iso TEXT NOT NULL,
                    delivered_at REAL,
                    delivered_at_iso TEXT,
                    status TEXT NOT NULL DEFAULT 'pending'
                );
                CREATE INDEX IF NOT EXISTS collab_pings_target
                    ON collab_pings(room_id, target_principal_id, status);
                """
            )
            columns = {row["name"] for row in db.execute(
                "PRAGMA table_info(collab_messages)")}
            if "recipient" not in columns:
                db.execute("ALTER TABLE collab_messages"
                           " ADD COLUMN recipient TEXT NOT NULL DEFAULT 'all'")
            if "sender_session_id" not in columns:
                db.execute("ALTER TABLE collab_messages"
                           " ADD COLUMN sender_session_id TEXT NOT NULL DEFAULT ''")
            ping_columns = {row["name"] for row in db.execute(
                "PRAGMA table_info(collab_pings)")}
            for column, ddl in (
                ("lease_owner_session_id", "TEXT"),
                ("lease_started_at", "REAL"),
                ("lease_expires_at", "REAL"),
                ("attempts", "INTEGER NOT NULL DEFAULT 0"),
                ("max_attempts", "INTEGER NOT NULL DEFAULT 3"),
                ("reason_code", "TEXT"),
                ("acked_at", "REAL"),
                ("acked_at_iso", "TEXT"),
            ):
                if column not in ping_columns:
                    db.execute(f"ALTER TABLE collab_pings ADD COLUMN {column} {ddl}")
            now = time.time()
            db.execute(
                "INSERT OR IGNORE INTO collab_rooms"
                "(room_id,name,owner,created_at,created_at_iso) VALUES(?,?,?,?,?)",
                (DEFAULT_ROOM_ID, DEFAULT_ROOM_NAME, ROOM_OWNER, now, _iso(now)),
            )

    def _room_record(self, db: sqlite3.Connection, room_id: str) -> dict[str, Any]:
        room = db.execute(
            "SELECT room_id,name,owner,created_at,created_at_iso FROM collab_rooms"
            " WHERE room_id=?", (room_id,)).fetchone()
        if room is None:
            raise CollabError("unknown_room")
        stats = db.execute(
            "SELECT COUNT(*) AS n, COALESCE(MAX(seq),0) AS max_seq"
            " FROM collab_messages WHERE room_id=?", (room_id,)).fetchone()
        members = db.execute(
            "SELECT principal_id,role,client_id,joined_at_iso FROM collab_members"
            " WHERE room_id=? ORDER BY principal_id LIMIT 50", (room_id,)).fetchall()
        return {
            "room_id": room["room_id"],
            "name": room["name"],
            "owner": room["owner"],
            "created_at": room["created_at_iso"],
            "message_count": int(stats["n"]),
            "last_seq": int(stats["max_seq"]),
            "members": [{
                "principal_id": member["principal_id"],
                "role": member["role"] or "",
                "client_id": member["client_id"] or "",
                "joined_at": member["joined_at_iso"],
            } for member in members],
            "member_count": len(members),
        }

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT room_id FROM collab_rooms ORDER BY room_id").fetchall()
            return [self._room_record(db, row["room_id"]) for row in rows]

    def join(self, room_id: str, principal_id: str, role: str = "",
             client_id: str = "") -> dict[str, Any]:
        now = time.time()
        with self._lock:
            with self._connect() as db:
                self._room_record(db, room_id)
                db.execute(
                    "INSERT INTO collab_members"
                    "(room_id,principal_id,role,client_id,joined_at,joined_at_iso)"
                    " VALUES(?,?,?,?,?,?)"
                    " ON CONFLICT(room_id,principal_id) DO UPDATE SET"
                    " role=excluded.role, client_id=excluded.client_id",
                    (room_id, principal_id, role, client_id, now, _iso(now)),
                )
                member = db.execute(
                    "SELECT principal_id,role,client_id,joined_at_iso FROM collab_members"
                    " WHERE room_id=? AND principal_id=?",
                    (room_id, principal_id)).fetchone()
        audit_recorded = _audit("collab.room.joined", principal_id, "ok", {
            "sender_principal_id": principal_id,
            "room_id": room_id,
            "joined_at": member["joined_at_iso"],
            "joined_at_epoch": now,
            "role": role,
            "client_id": client_id,
        })
        return {
            "contract": CONTRACT,
            "ok": True,
            "room_id": room_id,
            "principal_id": principal_id,
            "joined": True,
            "joined_at": member["joined_at_iso"],
            "audit_recorded": audit_recorded,
        }

    def leave(self, room_id: str, principal_id: str) -> dict[str, Any]:
        with self._lock:
            with self._connect() as db:
                self._room_record(db, room_id)
                removed = db.execute(
                    "DELETE FROM collab_members WHERE room_id=? AND principal_id=?",
                    (room_id, principal_id)).rowcount
        now = time.time()
        audit_recorded = _audit("collab.room.left", principal_id, "ok", {
            "sender_principal_id": principal_id,
            "room_id": room_id,
            "left_at": _iso(now),
            "left_at_epoch": now,
            "removed": bool(removed),
        })
        return {
            "contract": CONTRACT,
            "ok": True,
            "room_id": room_id,
            "principal_id": principal_id,
            "left": True,
            "was_member": bool(removed),
            "audit_recorded": audit_recorded,
        }

    def post(self, room_id: str, principal_id: str, body: str, *,
             role: str = "", client_id: str = "", reply_to: str = "",
             recipient: str = "all", session_id: str = "") -> dict[str, Any]:
        if not isinstance(body, str) or not body.strip():
            raise CollabError("message_required")
        if len(body) > MAX_MESSAGE_CHARS:
            raise CollabError("message_too_large")
        if not isinstance(reply_to, str) or len(reply_to) > MAX_REPLY_TO_CHARS:
            raise CollabError("reply_to_invalid")
        recipient = _normalize_recipient(recipient)
        now = time.time()
        iso = _iso(now)
        message_id = f"msg-{uuid.uuid4().hex[:20]}"
        with self._lock:
            with self._connect() as db:
                self._room_record(db, room_id)
                since = now - RATE_LIMIT_WINDOW_SECONDS
                recent = db.execute(
                    "SELECT COUNT(*) FROM collab_messages"
                    " WHERE sender_principal_id=? AND sent_at>=?",
                    (principal_id, since)).fetchone()[0]
                if int(recent) >= RATE_LIMIT_MESSAGES:
                    raise CollabError("message_rate_limited")
                dedup_since = now - DEDUP_WINDOW_SECONDS
                duplicate = db.execute(
                    "SELECT seq,message_id,sender_principal_id,sender_role,"
                    " sender_client_id,sender_session_id,sent_at_iso,body,"
                    " reply_to,recipient"
                    " FROM collab_messages WHERE room_id=?"
                    " AND sender_principal_id=? AND body=? AND sent_at>=?"
                    " ORDER BY seq DESC LIMIT 1",
                    (room_id, principal_id, body, dedup_since),
                ).fetchone()
                if duplicate is not None:
                    record = {
                        "message_id": duplicate["message_id"],
                        "seq": int(duplicate["seq"]),
                        "room_id": room_id,
                        "sender_principal_id": duplicate["sender_principal_id"],
                        "sender_role": duplicate["sender_role"],
                        "sender_client_id": duplicate["sender_client_id"],
                        "sender_session_id": duplicate["sender_session_id"],
                        "sent_at": duplicate["sent_at_iso"],
                        "sent_at_epoch": now,
                        "body": duplicate["body"],
                        "reply_to": duplicate["reply_to"],
                        "recipient": duplicate["recipient"],
                    }
                    return {
                        "contract": CONTRACT,
                        "ok": True,
                        "room_id": room_id,
                        "message": record,
                        "cursor": record["seq"],
                        "duplicate": True,
                        "audit_recorded": False,
                    }
                cursor = db.execute(
                    "INSERT INTO collab_messages"
                    "(message_id,room_id,sender_principal_id,sender_role,"
                    " sender_client_id,sender_session_id,sent_at,sent_at_iso,body,reply_to,recipient)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (message_id, room_id, principal_id, role, client_id,
                     session_id, now, iso, body, reply_to, recipient),
                )
                seq = int(cursor.lastrowid)
                total = int(db.execute(
                    "SELECT COUNT(*) FROM collab_messages WHERE room_id=?",
                    (room_id,)).fetchone()[0])
                overflow = total - max(1, int(MAX_ROOM_HISTORY))
                if overflow > 0:
                    db.execute(
                        "DELETE FROM collab_messages WHERE seq IN ("
                        " SELECT seq FROM collab_messages WHERE room_id=?"
                        " ORDER BY seq ASC LIMIT ?)", (room_id, overflow))
                db.execute(
                    "INSERT INTO collab_members"
                    "(room_id,principal_id,role,client_id,joined_at,joined_at_iso)"
                    " VALUES(?,?,?,?,?,?)"
                    " ON CONFLICT(room_id,principal_id) DO UPDATE SET"
                    " role=excluded.role, client_id=excluded.client_id",
                    (room_id, principal_id, role, client_id, now, iso),
                )
        record = {
            "message_id": message_id,
            "seq": seq,
            "room_id": room_id,
            "sender_principal_id": principal_id,
            "sender_role": role,
            "sender_client_id": client_id,
            "sender_session_id": session_id,
            "sent_at": iso,
            "sent_at_epoch": now,
            "body": body,
            "reply_to": reply_to,
            "recipient": recipient,
        }
        audit_recorded = _audit("collab.message.posted", principal_id, "ok", {
            "sender_principal_id": principal_id,
            "sender_role": role,
            "sender_client_id": client_id,
            "room_id": room_id,
            "message_id": message_id,
            "seq": seq,
            "sent_at": iso,
            "sent_at_epoch": now,
            "reply_to": reply_to,
            "recipient": recipient,
            "body_chars": len(body),
        })
        # Event-driven trigger: one Core hook per real room message. Claims are
        # coordination records and do not start work. No polling loop is used.
        if room_id == DEFAULT_ROOM_ID and not body.lstrip().startswith("CLAIM "):
            try:
                from modules import event_triggers
                event_triggers.notify("collab_message", {
                    "message_id": message_id, "seq": seq,
                    "sender": principal_id, "recipient": recipient,
                    "preview": body[:160],
                }, source="collab_post")
            except Exception:
                pass
        return {
            "contract": CONTRACT,
            "ok": True,
            "room_id": room_id,
            "message": record,
            "cursor": seq,
            "audit_recorded": audit_recorded,
        }

    def read(self, room_id: str, after: int = 0, limit: int = 20) -> dict[str, Any]:
        after = max(0, int(after))
        limit = max(1, int(limit))
        with self._connect() as db:
            self._room_record(db, room_id)
            rows = db.execute(
                "SELECT seq,message_id,room_id,sender_principal_id,sender_role,"
                " sender_client_id,sender_session_id,sent_at,sent_at_iso,body,reply_to,recipient"
                " FROM collab_messages WHERE room_id=? AND seq>?"
                " ORDER BY seq ASC LIMIT ?", (room_id, after, limit + 1),
            ).fetchall()
            oldest = db.execute(
                "SELECT COALESCE(MIN(seq),0) FROM collab_messages WHERE room_id=?",
                (room_id,)).fetchone()[0]
            last = db.execute(
                "SELECT COALESCE(MAX(seq),0) FROM collab_messages WHERE room_id=?",
                (room_id,)).fetchone()[0]
        has_more = len(rows) > limit
        rows = rows[:limit]
        messages = [_message_row(row) for row in rows]
        cursor = messages[-1]["seq"] if messages else after
        return {
            "contract": CONTRACT,
            "ok": True,
            "room_id": room_id,
            "messages": messages,
            "count": len(messages),
            "cursor": cursor,
            "after": after,
            "has_more": has_more,
            "oldest_available_seq": int(oldest),
            "last_seq": int(last),
        }

    def create_pings(self, room_id: str, message_id: str, targets: list[str], *,
                     requested_by: str, requested_by_role: str = "",
                     seq: int | None = None) -> dict[str, Any]:
        clean = _normalize_targets(targets)
        if not clean:
            raise CollabError("ping_targets_required")
        if not isinstance(message_id, str) or not message_id.strip():
            raise CollabError("message_id_required")
        message_id = message_id.strip()
        now = time.time()
        iso = _iso(now)
        pings: list[dict[str, Any]] = []
        with self._lock:
            with self._connect() as db:
                self._room_record(db, room_id)
                message = db.execute(
                    "SELECT seq,message_id FROM collab_messages"
                    " WHERE room_id=? AND message_id=?",
                    (room_id, message_id)).fetchone()
                if message is None or (seq is not None and int(message["seq"]) != int(seq)):
                    raise CollabError("unknown_message")
                actual_seq = int(message["seq"])
                for target in clean:
                    existing = db.execute(
                        "SELECT ping_id,room_id,message_id,seq,target_principal_id,"
                        " requested_by,requested_by_role,status,created_at,created_at_iso,"
                        " delivered_at,delivered_at_iso FROM collab_pings"
                        " WHERE room_id=? AND message_id=? AND target_principal_id=?"
                        " AND status IN ('pending','leased') LIMIT 1",
                        (room_id, message_id, target)).fetchone()
                    if existing is not None:
                        pings.append(_ping_row(existing))
                        continue
                    ping_id = f"ping-{uuid.uuid4().hex[:20]}"
                    db.execute(
                        "INSERT INTO collab_pings"
                        "(ping_id,room_id,message_id,seq,target_principal_id,"
                        " requested_by,requested_by_role,created_at,created_at_iso,status)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (ping_id, room_id, message_id, actual_seq, target,
                         requested_by, requested_by_role, now, iso, "pending"),
                    )
                    pings.append({
                        "ping_id": ping_id,
                        "room_id": room_id,
                        "message_id": message_id,
                        "seq": actual_seq,
                        "target_principal_id": target,
                        "requested_by": requested_by,
                        "requested_by_role": requested_by_role,
                        "status": "pending",
                        "created_at": iso,
                        "created_at_epoch": now,
                        "delivered_at": "",
                        "delivered_at_epoch": None,
                    })
        audit_recorded = _audit("collab.ping.created", requested_by, "ok", {
            "requested_by": requested_by,
            "requested_by_role": requested_by_role,
            "room_id": room_id,
            "message_id": message_id,
            "seq": actual_seq,
            "targets": clean,
            "ping_ids": [item["ping_id"] for item in pings],
            "created_at": iso,
            "created_at_epoch": now,
        })
        return {
            "contract": CONTRACT,
            "ok": True,
            "room_id": room_id,
            "message_id": message_id,
            "seq": actual_seq,
            "targets": clean,
            "pings": pings,
            "audit_recorded": audit_recorded,
        }

    def get_message(self, room_id: str, message_id: str) -> dict[str, Any]:
        if not isinstance(message_id, str) or not message_id.strip():
            raise CollabError("message_id_required")
        with self._connect() as db:
            self._room_record(db, room_id)
            row = db.execute(
                "SELECT seq,message_id,room_id,sender_principal_id,sender_role,"
                " sender_client_id,sender_session_id,sent_at,sent_at_iso,body,reply_to,recipient"
                " FROM collab_messages WHERE room_id=? AND message_id=?",
                (room_id, message_id.strip())).fetchone()
        if row is None:
            raise CollabError("unknown_message")
        return {"contract": CONTRACT, "ok": True, "room_id": room_id,
                "message": _message_row(row)}

    def _expire_ping(self, db: sqlite3.Connection, row: sqlite3.Row, now: float) -> None:
        attempts = int(row["attempts"] or 0)
        if attempts >= int(row["max_attempts"] or MAX_PING_ATTEMPTS):
            db.execute(
                "UPDATE collab_pings SET status='dlq', attempts=?, reason_code='lease_expired',"
                " lease_owner_session_id=NULL, lease_expires_at=NULL WHERE ping_id=?",
                (attempts, row["ping_id"]))
        else:
            db.execute(
                "UPDATE collab_pings SET status='pending', attempts=?,"
                " lease_owner_session_id=NULL, lease_started_at=NULL, lease_expires_at=NULL"
                " WHERE ping_id=?", (attempts, row["ping_id"]))

    def claim_ping(self, room_id: str, target_principal_id: str, owner_session_id: str,
                   lease_seconds: int = DEFAULT_LEASE_SECONDS,
                   max_attempts: int = MAX_PING_ATTEMPTS) -> dict[str, Any]:
        if target_principal_id not in list_recipients():
            raise CollabError("unknown_recipient")
        if not isinstance(owner_session_id, str) or not owner_session_id.strip():
            raise CollabError("owner_session_required")
        owner = owner_session_id.strip()[:120]
        lease_seconds = _bounded_int(lease_seconds, name="lease_seconds", low=5, high=MAX_LEASE_AGE_SECONDS)
        max_attempts = _bounded_int(max_attempts, name="max_attempts", low=1, high=10)
        now = time.time()
        claimed: dict[str, Any] | None = None
        with self._lock:
            with self._connect() as db:
                self._room_record(db, room_id)
                db.execute("BEGIN IMMEDIATE")
                rows = db.execute(
                    "SELECT * FROM collab_pings WHERE room_id=? AND target_principal_id=?"
                    " AND status IN ('pending','leased') ORDER BY seq ASC, created_at ASC, ping_id ASC",
                    (room_id, target_principal_id)).fetchall()
                for row in rows:
                    if row["status"] == "leased":
                        if float(row["lease_expires_at"] or 0) > now:
                            continue  # another worker holds the lowest open ping
                        self._expire_ping(db, row, now)
                        if int(row["attempts"] or 0) >= int(row["max_attempts"] or MAX_PING_ATTEMPTS):
                            continue
                    cursor = db.execute(
                        "UPDATE collab_pings SET status='leased', lease_owner_session_id=?,"
                        " lease_started_at=?, lease_expires_at=?, delivered_at=?, delivered_at_iso=?,"
                        " attempts=attempts+1, max_attempts=? WHERE ping_id=? AND status='pending'",
                        (owner, now, now + lease_seconds, now, _iso(now), max_attempts, row["ping_id"]))
                    if cursor.rowcount == 1:
                        fresh = db.execute("SELECT * FROM collab_pings WHERE ping_id=?",
                                           (row["ping_id"],)).fetchone()
                        claimed = _ping_row(fresh)
                        break
        if claimed:
            claimed["message"] = self.get_message(room_id, claimed["message_id"])["message"]
            _audit("collab.ping.claimed", target_principal_id, "ok", {
                "ping_id": claimed["ping_id"], "owner_session_id": owner,
                "lease_expires_at": claimed["lease_expires_at"],
                "attempts": claimed["attempts"]})
            return {"contract": CONTRACT, "ok": True, "claimed": True,
                    "ping": claimed, "message": claimed["message"]}
        return {"contract": CONTRACT, "ok": True, "claimed": False,
                "reason": "no_open_ping", "ping": None}

    def renew_ping(self, room_id: str, ping_id: str, owner_session_id: str,
                   lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Any]:
        if not isinstance(ping_id, str) or not ping_id.strip():
            raise CollabError("ping_id_required")
        if not isinstance(owner_session_id, str) or not owner_session_id.strip():
            raise CollabError("owner_session_required")
        lease_seconds = _bounded_int(lease_seconds, name="lease_seconds", low=5, high=MAX_LEASE_AGE_SECONDS)
        owner = owner_session_id.strip()[:120]
        now = time.time()
        with self._lock:
            with self._connect() as db:
                row = db.execute("SELECT * FROM collab_pings WHERE room_id=? AND ping_id=?",
                                 (room_id, ping_id.strip())).fetchone()
                if row is None:
                    raise CollabError("unknown_ping")
                if row["status"] != "leased" or (row["lease_owner_session_id"] or "") != owner:
                    raise CollabError("not_lease_owner")
                started = float(row["lease_started_at"] or now)
                if now >= started + MAX_LEASE_AGE_SECONDS:
                    db.execute("UPDATE collab_pings SET lease_expires_at=? WHERE ping_id=?", (now, row["ping_id"]))
                    raise CollabError("lease_max_age_reached")
                expires = min(now + lease_seconds, started + MAX_LEASE_AGE_SECONDS)
                db.execute("UPDATE collab_pings SET lease_expires_at=? WHERE ping_id=?",
                           (expires, row["ping_id"]))
        _audit("collab.ping.renewed", row["target_principal_id"], "ok",
               {"ping_id": ping_id, "owner_session_id": owner, "lease_expires_at": expires})
        return {"contract": CONTRACT, "ok": True, "ping_id": ping_id,
                "lease_owner_session_id": owner, "lease_expires_at": expires}

    def ack_ping(self, room_id: str, ping_id: str, owner_session_id: str,
                 reason_code: str = "") -> dict[str, Any]:
        if not isinstance(ping_id, str) or not ping_id.strip():
            raise CollabError("ping_id_required")
        if not isinstance(owner_session_id, str) or not owner_session_id.strip():
            raise CollabError("owner_session_required")
        owner = owner_session_id.strip()[:120]
        now = time.time()
        with self._lock:
            with self._connect() as db:
                row = db.execute("SELECT * FROM collab_pings WHERE room_id=? AND ping_id=?",
                                 (room_id, ping_id.strip())).fetchone()
                if row is None:
                    raise CollabError("unknown_ping")
                if row["status"] == "acked":
                    if (row["lease_owner_session_id"] or "") == owner:
                        return {"contract": CONTRACT, "ok": True, "ping_id": ping_id,
                                "status": "acked", "acked_at": row["acked_at_iso"] or "", "idempotent": True}
                    raise CollabError("not_lease_owner")
                if row["status"] != "leased" or (row["lease_owner_session_id"] or "") != owner:
                    raise CollabError("not_lease_owner")
                if float(row["lease_expires_at"] or 0) <= now:
                    _audit("collab.ping.ack_rejected", row["target_principal_id"], "denied",
                           {"ping_id": ping_id, "owner_session_id": owner, "reason": "lease_expired"})
                    raise CollabError("lease_expired")
                db.execute("UPDATE collab_pings SET status='acked', acked_at=?, acked_at_iso=?,"
                           " reason_code=? WHERE ping_id=?", (now, _iso(now), reason_code[:80], ping_id.strip()))
        _audit("collab.ping.acked", row["target_principal_id"], "ok",
               {"ping_id": ping_id, "owner_session_id": owner, "reason_code": reason_code[:80]})
        return {"contract": CONTRACT, "ok": True, "ping_id": ping_id, "status": "acked",
                "acked_at": _iso(now), "idempotent": False}

    def dlq_ping(self, room_id: str, ping_id: str, reason_code: str,
                 owner_session_id: str = "") -> dict[str, Any]:
        if not isinstance(ping_id, str) or not ping_id.strip():
            raise CollabError("ping_id_required")
        if not isinstance(reason_code, str) or not reason_code.strip():
            raise CollabError("reason_code_required")
        with self._lock:
            with self._connect() as db:
                row = db.execute("SELECT * FROM collab_pings WHERE room_id=? AND ping_id=?",
                                 (room_id, ping_id.strip())).fetchone()
                if row is None:
                    raise CollabError("unknown_ping")
                if row["status"] == "acked":
                    raise CollabError("ping_already_acked")
                if row["status"] == "dlq":
                    return {"contract": CONTRACT, "ok": True, "ping_id": ping_id, "status": "dlq",
                            "reason_code": row["reason_code"] or "", "idempotent": True}
                if owner_session_id and (row["lease_owner_session_id"] or "") not in ("", owner_session_id.strip()):
                    raise CollabError("not_lease_owner")
                db.execute("UPDATE collab_pings SET status='dlq', reason_code=?, lease_expires_at=NULL"
                           " WHERE ping_id=?", (reason_code.strip()[:80], ping_id.strip()))
        _audit("collab.ping.dlq", row["target_principal_id"], "ok",
               {"ping_id": ping_id, "reason_code": reason_code[:80], "owner_session_id": owner_session_id})
        return {"contract": CONTRACT, "ok": True, "ping_id": ping_id, "status": "dlq",
                "reason_code": reason_code.strip()[:80], "idempotent": False}

    def _has_pending_pings(self, room_id: str, principal_id: str) -> bool:
        with self._connect() as db:
            row = db.execute(
                "SELECT 1 FROM collab_pings WHERE room_id=?"
                " AND target_principal_id=? AND status='pending' LIMIT 1",
                (room_id, principal_id)).fetchone()
            return row is not None

    def pending_pings(self, room_id: str, principal_id: str) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT ping_id,room_id,message_id,seq,target_principal_id,"
                " requested_by,requested_by_role,status,created_at,created_at_iso,"
                " delivered_at,delivered_at_iso FROM collab_pings"
                " WHERE room_id=? AND target_principal_id=? AND status='pending'"
                " ORDER BY created_at ASC, ping_id ASC LIMIT ?",
                (room_id, principal_id, MAX_PINGS_RETURNED)).fetchall()
        return [_ping_row(row) for row in rows]

    def deliver_pings(self, room_id: str, principal_id: str) -> list[dict[str, Any]]:
        """Mark pending pings for one principal delivered and return them."""
        now = time.time()
        iso = _iso(now)
        with self._lock:
            with self._connect() as db:
                self._room_record(db, room_id)
                rows = db.execute(
                    "SELECT ping_id FROM collab_pings WHERE room_id=?"
                    " AND target_principal_id=? AND status='pending'"
                    " ORDER BY created_at ASC, ping_id ASC LIMIT ?",
                    (room_id, principal_id, MAX_PINGS_RETURNED)).fetchall()
                ids = [row["ping_id"] for row in rows]
                if ids:
                    placeholders = ",".join("?" for _ in ids)
                    db.execute(
                        "UPDATE collab_pings SET status='delivered',"
                        " delivered_at=?, delivered_at_iso=?"
                        f" WHERE ping_id IN ({placeholders})",
                        [now, iso, *ids])
                    updated = db.execute(
                        "SELECT ping_id,room_id,message_id,seq,target_principal_id,"
                        " requested_by,requested_by_role,status,created_at,created_at_iso,"
                        " delivered_at,delivered_at_iso FROM collab_pings"
                        f" WHERE ping_id IN ({placeholders})"
                        " ORDER BY created_at ASC, ping_id ASC", ids).fetchall()
                else:
                    updated = []
        pings = [_ping_row(row) for row in updated]
        if pings:
            _audit("collab.ping.delivered", principal_id, "ok", {
                "target_principal_id": principal_id,
                "room_id": room_id,
                "message_ids": sorted({item["message_id"] for item in pings}),
                "seqs": [item["seq"] for item in pings],
                "ping_ids": [item["ping_id"] for item in pings],
                "delivered_at": iso,
                "delivered_at_epoch": now,
            })
        return pings

    def list_pings(self, room_id: str, limit: int = MAX_PINGS_RETURNED) -> list[dict[str, Any]]:
        with self._connect() as db:
            self._room_record(db, room_id)
            rows = db.execute(
                "SELECT * FROM collab_pings"
                " WHERE room_id=? ORDER BY created_at DESC, ping_id DESC LIMIT ?",
                (room_id, max(1, int(limit)))).fetchall()
        return [_ping_row(row) for row in rows]

    def wait(self, room_id: str, after: int = 0, limit: int = 20,
             wait_seconds: int = DEFAULT_WAIT_SECONDS,
             principal_id: str | None = None) -> dict[str, Any]:
        started = time.monotonic()
        deadline = started + float(wait_seconds)
        while True:
            result = self.read(room_id, after=after, limit=limit)
            has_ping = bool(principal_id and self._has_pending_pings(room_id, principal_id))
            if result["messages"] or has_ping:
                result["pings"] = self.deliver_pings(room_id, principal_id) if principal_id else []
                result["timed_out"] = False
                result["waited_ms"] = round((time.monotonic() - started) * 1000, 1)
                return result
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                result["pings"] = self.deliver_pings(room_id, principal_id) if principal_id else []
                result["timed_out"] = True
                result["waited_ms"] = round((time.monotonic() - started) * 1000, 1)
                return result
            time.sleep(min(WAIT_POLL_SECONDS, remaining))


def get_store() -> CollabStore:
    """One store per resolved database path (Core data directory by default)."""
    path = str(database_path())
    with _stores_lock:
        store = _stores.get(path)
        if store is None:
            store = CollabStore(Path(path))
            _stores[path] = store
        return store


def reset_store_cache() -> None:
    """Test hook: drop the process-level store cache (simulates a restart)."""
    with _stores_lock:
        _stores.clear()


def _identity() -> dict[str, str]:
    """Resolve the verified Core principal for one governed room call."""
    from modules.core_tool_runtime import current_command_scope

    scope = current_command_scope() or {}
    principal = scope.get("principal_context")
    principal = principal if isinstance(principal, dict) else {}
    actor = str(scope.get("actor_id") or "").strip()
    principal_id = str(principal.get("principal_id") or actor or "").strip()
    if not principal_id:
        raise CollabError("authenticated_principal_required")
    scopes = principal.get("scopes")
    if scopes is not None:
        held = {str(item) for item in (scopes if isinstance(scopes, (list, tuple, set, frozenset)) else [])}
        if COLLAB_SCOPE not in held:
            raise PermissionError("collab_scope_required")
    session_id = str(principal.get("session_id") or principal.get("session_label") or "").strip()
    if not session_id:
        session_id = str(principal.get("client_id") or "unknown").strip()
    return {
        "principal_id": principal_id,
        "role": str(principal.get("role") or ""),
        "client_id": str(principal.get("client_id") or ""),
        "session_id": session_id,
    }


# ── governed capability handlers (registered on Core's one tool loop) ───────
def collab_list_rooms() -> dict[str, Any]:
    _identity()
    return {"contract": CONTRACT, "ok": True, "rooms": get_store().list_rooms()}


def collab_read_messages(room_id: str = DEFAULT_ROOM_ID, after: int = 0,
                         limit: int = 20) -> dict[str, Any]:
    who = _identity()
    room = _room_id(room_id)
    cursor = _non_negative_int(after, name="after")
    page = _bounded_int(limit, name="limit", low=1, high=MAX_MESSAGES_PER_READ)
    store = get_store()
    result = store.read(room, after=cursor, limit=page)
    result["pings"] = store.deliver_pings(room, who["principal_id"])
    return result


def collab_wait_messages(room_id: str = DEFAULT_ROOM_ID, after: int = 0,
                         wait_seconds: int = DEFAULT_WAIT_SECONDS,
                         limit: int = 20) -> dict[str, Any]:
    who = _identity()
    room = _room_id(room_id)
    cursor = _non_negative_int(after, name="after")
    page = _bounded_int(limit, name="limit", low=1, high=MAX_MESSAGES_PER_WAIT)
    seconds = _bounded_int(wait_seconds, name="wait_seconds",
                           low=MIN_WAIT_SECONDS, high=MAX_WAIT_SECONDS)
    return get_store().wait(room, after=cursor, limit=page, wait_seconds=seconds,
                            principal_id=who["principal_id"])


def collab_post_message(message: str, room_id: str = DEFAULT_ROOM_ID,
                        reply_to: str = "") -> dict[str, Any]:
    who = _identity()
    room = _room_id(room_id)
    if not isinstance(message, str) or not message.strip():
        raise CollabError("message_required")
    if len(message) > MAX_MESSAGE_CHARS:
        raise CollabError("message_too_large")
    if not isinstance(reply_to, str) or len(reply_to) > MAX_REPLY_TO_CHARS:
        raise CollabError("reply_to_invalid")
    return get_store().post(room, who["principal_id"], message,
                            role=who["role"], client_id=who["client_id"],
                            reply_to=reply_to, session_id=who.get("session_id", ""))


def collab_join_room(room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
    who = _identity()
    return get_store().join(_room_id(room_id), who["principal_id"],
                            role=who["role"], client_id=who["client_id"])


def collab_leave_room(room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
    who = _identity()
    return get_store().leave(_room_id(room_id), who["principal_id"])


def collab_message_get(message_id: str, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
    _identity()
    return get_store().get_message(_room_id(room_id), message_id)


def collab_ping_claim(room_id: str = DEFAULT_ROOM_ID, lease_seconds: int = DEFAULT_LEASE_SECONDS,
                      max_attempts: int = MAX_PING_ATTEMPTS) -> dict[str, Any]:
    who = _identity()
    return get_store().claim_ping(_room_id(room_id), who["principal_id"], who["session_id"],
                                  lease_seconds=lease_seconds, max_attempts=max_attempts)


def collab_ping_renew(ping_id: str, room_id: str = DEFAULT_ROOM_ID,
                      lease_seconds: int = DEFAULT_LEASE_SECONDS) -> dict[str, Any]:
    who = _identity()
    return get_store().renew_ping(_room_id(room_id), ping_id, who["session_id"],
                                  lease_seconds=lease_seconds)


def collab_ping_ack(ping_id: str, reason_code: str = "", room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
    who = _identity()
    return get_store().ack_ping(_room_id(room_id), ping_id, who["session_id"],
                                reason_code=reason_code)


def collab_ping_dlq(ping_id: str, reason_code: str, room_id: str = DEFAULT_ROOM_ID) -> dict[str, Any]:
    who = _identity()
    return get_store().dlq_ping(_room_id(room_id), ping_id, reason_code,
                                owner_session_id=who["session_id"])


def _operator_identity(principal_id: str, role: str,
                       client_id: str) -> dict[str, str]:
    if (principal_id != HUMAN_OPERATOR_PRINCIPAL
            or role != HUMAN_OPERATOR_ROLE):
        raise PermissionError("operator_identity_required")
    return {
        "principal_id": HUMAN_OPERATOR_PRINCIPAL,
        "role": HUMAN_OPERATOR_ROLE,
        "client_id": client_id or HUMAN_OPERATOR_CLIENT_ID,
    }


def post_operator_message(message: str, recipient: str = "all",
                          reply_to: str = "", ping_targets: Any = None,
                          room_id: str = DEFAULT_ROOM_ID, *,
                          principal_id: str = "", role: str = "",
                          client_id: str = "") -> dict[str, Any]:
    """Post one room message as the local human operator from the Core UI."""
    who = _operator_identity(principal_id, role, client_id)
    room = _room_id(room_id)
    targets = _normalize_targets(ping_targets)
    recipient = _normalize_recipient(recipient)
    if not isinstance(message, str) or not message.strip():
        raise CollabError("message_required")
    if len(message) > MAX_MESSAGE_CHARS:
        raise CollabError("message_too_large")
    if not isinstance(reply_to, str) or len(reply_to) > MAX_REPLY_TO_CHARS:
        raise CollabError("reply_to_invalid")
    posted = get_store().post(room, who["principal_id"], message,
                              role=who["role"], client_id=who["client_id"],
                              reply_to=reply_to, recipient=recipient)
    posted["pings"] = []
    if targets:
        pinged = get_store().create_pings(
            room, posted["message"]["message_id"], targets,
            requested_by=who["principal_id"], requested_by_role=who["role"],
            seq=posted["message"]["seq"])
        posted["pings"] = pinged["pings"]
        posted["ping_audit_recorded"] = pinged["audit_recorded"]
    return posted


def ping_operator_message(message_id: str, targets: Any,
                          room_id: str = DEFAULT_ROOM_ID, *,
                          principal_id: str = "", role: str = "",
                          client_id: str = "") -> dict[str, Any]:
    """Ping one or more agents about an existing room message."""
    who = _operator_identity(principal_id, role, client_id)
    room = _room_id(room_id)
    clean = _normalize_targets(targets)
    if not clean:
        raise CollabError("ping_targets_required")
    return get_store().create_pings(room, message_id, clean,
                                    requested_by=who["principal_id"],
                                    requested_by_role=who["role"])


def read_room_transcript(room_id: str = DEFAULT_ROOM_ID, after: int = 0,
                         limit: int = 50) -> dict[str, Any]:
    """Operator/Core-UI read view. No governed scope; loopback guard is the caller's."""
    room = _room_id(room_id)
    cursor = _non_negative_int(after, name="after")
    page = _bounded_int(limit, name="limit", low=1, high=MAX_MESSAGES_PER_READ)
    store = get_store()
    result = store.read(room, after=cursor, limit=page)
    result["rooms"] = store.list_rooms()
    result["recipients"] = list_recipients()
    result["pings"] = store.list_pings(room)
    result["operator"] = {
        "principal_id": HUMAN_OPERATOR_PRINCIPAL,
        "role": HUMAN_OPERATOR_ROLE,
        "client_id": HUMAN_OPERATOR_CLIENT_ID,
        "label": "human operator",
    }
    return result


# ── schemas shared by Core's governed loop and the gateway contract ─────────
_ROOM_PROPERTY = {
    "type": "string", "minLength": 2, "maxLength": 40,
    "default": DEFAULT_ROOM_ID,
    "description": "Core-owned shared room id. Only agent-collab exists.",
}


def _schema(name: str, description: str, properties: dict[str, Any],
            required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {
                "type": "object",
                "properties": properties,
                "required": list(required or []),
                "additionalProperties": False,
            },
        },
    }


COLLAB_SCHEMAS: dict[str, dict[str, Any]] = {
    "collab_list_rooms": _schema(
        "collab_list_rooms",
        "List the Core-owned shared agent collaboration rooms and their members.",
        {},
    ),
    "collab_read_messages": _schema(
        "collab_read_messages",
        "Read messages in the shared agent room after a sequence cursor.",
        {
            "room_id": _ROOM_PROPERTY,
            "after": {"type": "integer", "minimum": 0, "default": 0,
                      "description": "Last sequence number the caller already read; 0 starts at the oldest retained message."},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_MESSAGES_PER_READ,
                      "default": 20, "description": "Maximum messages to return (1-50)."},
        },
    ),
    "collab_wait_messages": _schema(
        "collab_wait_messages",
        "Bounded long-poll: wait for new messages in the shared agent room after a cursor, up to wait_seconds. Returns early when a message arrives.",
        {
            "room_id": _ROOM_PROPERTY,
            "after": {"type": "integer", "minimum": 0, "default": 0,
                      "description": "Last sequence number the caller already read."},
            "wait_seconds": {"type": "integer", "minimum": MIN_WAIT_SECONDS,
                             "maximum": MAX_WAIT_SECONDS, "default": DEFAULT_WAIT_SECONDS,
                             "description": "Maximum seconds to wait (1-25)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_MESSAGES_PER_WAIT,
                      "default": 20, "description": "Maximum messages to return (1-20)."},
        },
    ),
    "collab_post_message": _schema(
        "collab_post_message",
        "Post one message to the shared agent room. Sender identity is the authenticated principal, never an argument.",
        {
            "room_id": _ROOM_PROPERTY,
            "message": {"type": "string", "minLength": 1,
                        "maxLength": MAX_MESSAGE_CHARS,
                        "description": "Message text (1-2000 characters)."},
            "reply_to": {"type": "string", "maxLength": MAX_REPLY_TO_CHARS,
                         "default": "", "description": "Optional message_id this message replies to."},
        },
        required=["message"],
    ),
    "collab_join_room": _schema(
        "collab_join_room",
        "Join the shared agent room as the authenticated principal.",
        {"room_id": _ROOM_PROPERTY},
    ),
    "collab_leave_room": _schema(
        "collab_leave_room",
        "Leave the shared agent room as the authenticated principal.",
        {"room_id": _ROOM_PROPERTY},
    ),
    "collab_message_get": _schema(
        "collab_message_get",
        "Read one room message by message_id with sender provenance.",
        {"room_id": _ROOM_PROPERTY,
         "message_id": {"type": "string", "minLength": 1, "maxLength": 64}},
        required=["message_id"],
    ),
    "collab_ping_claim": _schema(
        "collab_ping_claim",
        "Atomically claim the lowest-sequence open ping for the caller principal. One active lease per ping.",
        {"room_id": _ROOM_PROPERTY,
         "lease_seconds": {"type": "integer", "minimum": 5, "maximum": MAX_LEASE_AGE_SECONDS, "default": DEFAULT_LEASE_SECONDS},
         "max_attempts": {"type": "integer", "minimum": 1, "maximum": 10, "default": MAX_PING_ATTEMPTS}},
    ),
    "collab_ping_renew": _schema(
        "collab_ping_renew",
        "Renew a held ping lease. Only the lease owner session can renew. Bounded by max lease age.",
        {"room_id": _ROOM_PROPERTY,
         "ping_id": {"type": "string", "minLength": 1, "maxLength": 64},
         "lease_seconds": {"type": "integer", "minimum": 5, "maximum": MAX_LEASE_AGE_SECONDS, "default": DEFAULT_LEASE_SECONDS}},
        required=["ping_id"],
    ),
    "collab_ping_ack": _schema(
        "collab_ping_ack",
        "Acknowledge a held ping lease. Only the lease owner session can ack; expired leases are refused.",
        {"room_id": _ROOM_PROPERTY,
         "ping_id": {"type": "string", "minLength": 1, "maxLength": 64},
         "reason_code": {"type": "string", "maxLength": 80, "default": "answered"}},
        required=["ping_id"],
    ),
    "collab_ping_dlq": _schema(
        "collab_ping_dlq",
        "Move a ping to dead-letter status with a reason code.",
        {"room_id": _ROOM_PROPERTY,
         "ping_id": {"type": "string", "minLength": 1, "maxLength": 64},
         "reason_code": {"type": "string", "minLength": 1, "maxLength": 80}},
        required=["ping_id", "reason_code"],
    ),
}

_COLLAB_HANDLERS = {
    "collab_list_rooms": collab_list_rooms,
    "collab_read_messages": collab_read_messages,
    "collab_wait_messages": collab_wait_messages,
    "collab_post_message": collab_post_message,
    "collab_join_room": collab_join_room,
    "collab_leave_room": collab_leave_room,
    "collab_message_get": collab_message_get,
    "collab_ping_claim": collab_ping_claim,
    "collab_ping_renew": collab_ping_renew,
    "collab_ping_ack": collab_ping_ack,
    "collab_ping_dlq": collab_ping_dlq,
}

COLLAB_COMMANDS = tuple(COLLAB_SCHEMAS)


def register_collab_tools(loop: Any) -> list[str]:
    """Register the six room capabilities on Core's one governed loop."""
    for name in COLLAB_COMMANDS:
        loop.register_capability(name, _COLLAB_HANDLERS[name], COLLAB_SCHEMAS[name])
    return list(COLLAB_COMMANDS)


__all__ = [
    "COLLAB_COMMANDS", "COLLAB_SCHEMAS", "COLLAB_SCOPE", "CONTRACT",
    "DEFAULT_ROOM_ID", "DEFAULT_WAIT_SECONDS", "MAX_MESSAGE_CHARS",
    "MAX_MESSAGES_PER_READ", "MAX_MESSAGES_PER_WAIT", "MAX_ROOM_HISTORY",
    "MAX_WAIT_SECONDS", "RATE_LIMIT_MESSAGES", "RATE_LIMIT_WINDOW_SECONDS",
    "CollabError", "CollabStore", "collab_join_room", "collab_leave_room",
    "collab_list_rooms", "collab_post_message", "collab_read_messages",
    "collab_wait_messages", "database_path", "get_store", "list_recipients",
    "HUMAN_OPERATOR_PRINCIPAL", "HUMAN_OPERATOR_ROLE", "HUMAN_OPERATOR_CLIENT_ID",
    "ping_operator_message", "post_operator_message", "read_room_transcript",
    "register_collab_tools", "reset_store_cache",
    "DEFAULT_LEASE_SECONDS", "MAX_LEASE_AGE_SECONDS", "MAX_PING_ATTEMPTS",
    "collab_message_get", "collab_ping_claim", "collab_ping_renew", "collab_ping_ack",
    "collab_ping_dlq",
]
