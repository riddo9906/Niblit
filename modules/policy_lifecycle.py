"""Persistent policy lifecycle for Niblit's trading governance.

A policy is a versioned, scoped rule document. Its state is a closed set of
transitions, and *every* transition is appended to an immutable ledger with the
document it applied to. Nothing here overwrites history: a revision appends a
new version and leaves the old one readable.

Legal transitions::

    DRAFT -> VALIDATED -> APPROVED -> ACTIVE
    ACTIVE -> REVISED | SUSPENDED | REVOKED
    SUSPENDED -> ACTIVE | REVOKED
    REVISED -> VALIDATED
    VALIDATED / APPROVED -> REVOKED
    REVOKED is terminal.

A revoked policy can never become active again: the fix is a new policy with a
new id, so the record of why the old one was withdrawn stays attached to it.

Storage is SQLite in WAL mode with foreign keys enabled. The store is safe to
reopen: it never recreates a table that already holds data, and transitions are
committed inside ``BEGIN IMMEDIATE`` so a reader never sees a half-applied state
change.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

POLICY_SCHEMA_VERSION = 1

DRAFT = "draft"
VALIDATED = "validated"
APPROVED = "approved"
ACTIVE = "active"
REVISED = "revised"
SUSPENDED = "suspended"
REVOKED = "revoked"

STATES = (DRAFT, VALIDATED, APPROVED, ACTIVE, REVISED, SUSPENDED, REVOKED)

TRANSITIONS: dict[str, frozenset[str]] = {
    DRAFT: frozenset({VALIDATED}),
    VALIDATED: frozenset({APPROVED, REVOKED}),
    APPROVED: frozenset({ACTIVE, REVOKED}),
    ACTIVE: frozenset({REVISED, SUSPENDED, REVOKED}),
    REVISED: frozenset({VALIDATED}),
    SUSPENDED: frozenset({ACTIVE, REVOKED}),
    REVOKED: frozenset(),
}


class PolicyError(Exception):
    """Base class for policy failures."""


class InvalidPolicyTransition(PolicyError):
    """The requested transition is not legal from the policy's current state."""


class PolicyNotFound(PolicyError):
    """No policy with that identifier exists."""


class PolicyConflict(PolicyError):
    """A policy with that identifier already exists."""


class PolicyValidationError(PolicyError):
    """The supplied policy document is not usable."""


def legal_transitions(state: str) -> list[str]:
    return sorted(TRANSITIONS.get(state, frozenset()))


class PolicyStore:
    """Append-only policy state machine, persisted in SQLite."""

    def __init__(self, path: str | Path, *, clock=time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        self._initialise()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _initialise(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_schema (
                    version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS policies (
                    policy_id TEXT PRIMARY KEY,
                    version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    scope TEXT NOT NULL,
                    rules TEXT NOT NULL,
                    effective_from REAL,
                    expires_at REAL,
                    approved_by TEXT,
                    revision INTEGER NOT NULL DEFAULT 1,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS policy_transitions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    policy_id TEXT NOT NULL REFERENCES policies(policy_id),
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT,
                    version TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    document TEXT NOT NULL,
                    at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS policy_transitions_policy
                    ON policy_transitions(policy_id, seq);
                """
            )
            row = connection.execute("SELECT version FROM policy_schema").fetchone()
            if row is None:
                connection.execute("INSERT INTO policy_schema(version) VALUES(?)", (POLICY_SCHEMA_VERSION,))
            elif int(row["version"]) > POLICY_SCHEMA_VERSION:
                raise PolicyError(
                    f"policy database schema {row['version']} is newer than this code ({POLICY_SCHEMA_VERSION})"
                )

    # ── writes ────────────────────────────────────────────────────────────
    def create(
        self,
        *,
        policy_id: str,
        owner: str,
        scope: Mapping[str, Any],
        rules: Mapping[str, Any],
        actor: str,
        version: str = "1.0.0",
        effective_from: float | None = None,
        expires_at: float | None = None,
    ) -> dict[str, Any]:
        policy_id = (policy_id or "").strip()
        if not policy_id or len(policy_id) > 120:
            raise PolicyValidationError("policy_id is required and must be at most 120 characters")
        if not isinstance(rules, Mapping) or not rules:
            raise PolicyValidationError("a policy needs at least one rule")
        if not owner.strip():
            raise PolicyValidationError("a policy needs an owner")
        now = self.clock()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT 1 FROM policies WHERE policy_id=?", (policy_id,)
            ).fetchone()
            if existing:
                raise PolicyConflict(f"policy {policy_id} already exists; revise it instead")
            connection.execute(
                "INSERT INTO policies(policy_id,version,status,owner,scope,rules,effective_from,"
                "expires_at,approved_by,revision,created_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    policy_id, version, DRAFT, owner, _dump(scope), _dump(rules),
                    effective_from, expires_at, None, 1, now, now,
                ),
            )
            self._append(connection, policy_id, None, DRAFT, actor, "created", version, 1, now)
            return self._read(connection, policy_id)

    def transition(
        self,
        policy_id: str,
        to_state: str,
        *,
        actor: str,
        reason: str | None = None,
        rules: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if to_state not in STATES:
            raise PolicyValidationError(f"unknown policy state: {to_state}")
        now = self.clock()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read(connection, policy_id)
            allowed = TRANSITIONS.get(current["status"], frozenset())
            if to_state not in allowed:
                raise InvalidPolicyTransition(
                    f"{current['status']} -> {to_state} is not a legal transition "
                    f"(allowed: {sorted(allowed) or 'none'})"
                )
            revision = current["revision"]
            version = current["version"]
            approved_by = current["approved_by"]
            effective_rules = rules if rules is not None else current["rules"]
            if to_state == ACTIVE and not current["approved_by"]:
                # Activation requires a previously recorded approval identity.
                raise PolicyValidationError(
                    "a policy cannot be activated without a recorded approval"
                )
            if to_state == APPROVED:
                if (actor or "").strip() == (current["owner"] or "").strip():
                    raise PolicyValidationError(
                        "the policy owner cannot approve their own policy"
                    )
                approved_by = actor
            if to_state == REVISED:
                revision = current["revision"] + 1
                version = _next_version(version)
                # A revision is not approved: it must be re-validated and re-approved.
                approved_by = None
                if not isinstance(effective_rules, Mapping):
                    raise PolicyValidationError("revised rules must be an object")
            connection.execute(
                "UPDATE policies SET status=?, approved_by=?, revision=?, version=?, rules=?, updated_at=? "
                "WHERE policy_id=?",
                (to_state, approved_by, revision, version, _dump(effective_rules), now, policy_id),
            )
            self._append(connection, policy_id, current["status"], to_state, actor or "unknown",
                         reason, version, revision, now)
            return self._read(connection, policy_id)

    def _append(
        self,
        connection: sqlite3.Connection,
        policy_id: str,
        from_state: str | None,
        to_state: str,
        actor: str,
        reason: str | None,
        version: str,
        revision: int,
        at: float,
    ) -> None:
        document = self._read(connection, policy_id)
        connection.execute(
            "INSERT INTO policy_transitions(policy_id,from_state,to_state,actor,reason,version,"
            "revision,document,at) VALUES(?,?,?,?,?,?,?,?,?)",
            (policy_id, from_state, to_state, actor, reason, version, revision, _dump(document), at),
        )

    # ── reads ─────────────────────────────────────────────────────────────
    def _read(self, connection: sqlite3.Connection, policy_id: str) -> dict[str, Any]:
        row = connection.execute("SELECT * FROM policies WHERE policy_id=?", (policy_id,)).fetchone()
        if row is None:
            raise PolicyNotFound(f"unknown policy: {policy_id}")
        record = dict(row)
        record["scope"] = json.loads(record["scope"])
        record["rules"] = json.loads(record["rules"])
        record["allowed_transitions"] = legal_transitions(record["status"])
        return record

    def get(self, policy_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            return self._read(connection, policy_id)

    def list(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT policy_id FROM policies ORDER BY created_at DESC"
            ).fetchall()
            return [self._read(connection, row["policy_id"]) for row in rows]

    def history(self, policy_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            # Confirms the policy exists before reporting an empty history.
            self._read(connection, policy_id)
            rows = connection.execute(
                "SELECT seq,from_state,to_state,actor,reason,version,revision,at,document "
                "FROM policy_transitions WHERE policy_id=? ORDER BY seq",
                (policy_id,),
            ).fetchall()
            return [
                {**dict(row), "document": json.loads(row["document"])} for row in rows
            ]


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _next_version(version: str) -> str:
    parts = (version or "1.0.0").split(".")
    try:
        parts[-1] = str(int(parts[-1]) + 1)
    except (ValueError, IndexError):
        return f"{version or '1.0.0'}.1"
    return ".".join(parts)


def policy_id() -> str:
    return "policy-" + uuid.uuid4().hex[:16]
