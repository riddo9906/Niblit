"""Core-owned approval consumption and durable execution leases.

This module is a decision authority only. It deliberately has no broker,
MetaTrader, or Cloud imports. Cloud is the broker adapter; Core issues all broker approvals and leases.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from fastapi import APIRouter, HTTPException, Request

router = APIRouter(prefix="/v1/executor", tags=["executor-authority"])
SERVICE_TOKEN_ENV = "NIBLIT_CLOUD_EXECUTOR_TOKEN"
DB_ENV = "NIBLIT_CORE_EXECUTOR_DB"
ALLOWED_MUTATIONS = frozenset({"demo.order.submit", "live.order.submit", "demo.position.close"})
DEFAULT_TTL_SECONDS = 30
MAX_TTL_SECONDS = 300


class ExecutorAuthorityError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail or code


def _db_path() -> Path:
    configured = (os.getenv(DB_ENV) or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    data_dir = (os.getenv("NIBLIT_DATA_DIR") or "").strip()
    root = Path(data_dir).expanduser() if data_dir else Path(__file__).resolve().parents[1] / "data"
    return root / "core_executor_authority.sqlite3"


def _connect() -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=15, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=15000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=FULL")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS executor_approvals (
            approval_hash TEXT PRIMARY KEY,
            binding_digest TEXT NOT NULL,
            binding_json TEXT NOT NULL,
            trace_id TEXT NOT NULL,
            status TEXT NOT NULL,
            created_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            consumed_at REAL
        );
        CREATE TABLE IF NOT EXISTS executor_leases (
            lease_id TEXT PRIMARY KEY,
            mutation TEXT NOT NULL,
            owner_identity TEXT NOT NULL,
            host TEXT NOT NULL,
            pid INTEGER NOT NULL,
            trace_id TEXT NOT NULL,
            acquired_at REAL NOT NULL,
            heartbeat_at REAL NOT NULL,
            expires_at REAL NOT NULL,
            released_at REAL,
            status TEXT NOT NULL,
            approval_hash TEXT,
            binding_digest TEXT,
            principal_id TEXT,
            single_use INTEGER NOT NULL DEFAULT 1,
            consumed_at REAL
        );
        CREATE INDEX IF NOT EXISTS idx_executor_lease_active
            ON executor_leases(status, expires_at);
        CREATE TABLE IF NOT EXISTS executor_audit (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            trace_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            result TEXT NOT NULL,
            reason TEXT NOT NULL,
            approval_hash TEXT,
            lease_id TEXT,
            mutation TEXT,
            binding_digest TEXT,
            occurred_at REAL NOT NULL
        );
    """)
    lease_columns = {row[1] for row in db.execute("PRAGMA table_info(executor_leases)").fetchall()}
    for name, sql_type in (("approval_hash", "TEXT"), ("binding_digest", "TEXT"), ("principal_id", "TEXT"), ("single_use", "INTEGER NOT NULL DEFAULT 1"), ("consumed_at", "REAL")):
        if name not in lease_columns:
            db.execute(f"ALTER TABLE executor_leases ADD COLUMN {name} {sql_type}")
    return db


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def _ticket(payload: Mapping[str, Any]) -> dict[str, Any]:
    required = {"symbol", "side", "volume", "price", "sl", "tp", "executing_identity"}
    if set(payload) != required:
        raise ExecutorAuthorityError("executor_ticket_fields_invalid")
    symbol = str(payload["symbol"] or "").strip().upper()
    side = str(payload["side"] or "").strip().lower()
    identity = str(payload["executing_identity"] or "").strip()
    if not symbol or side not in {"buy", "sell"} or not identity:
        raise ExecutorAuthorityError("executor_ticket_invalid")
    result: dict[str, Any] = {
        "symbol": symbol,
        "side": side,
        "volume": _finite_number(payload["volume"], "volume"),
        "price": _finite_number(payload["price"], "price"),
        "sl": None if payload["sl"] is None else _finite_number(payload["sl"], "sl"),
        "tp": None if payload["tp"] is None else _finite_number(payload["tp"], "tp"),
        "executing_identity": identity,
    }
    if result["volume"] <= 0:
        raise ExecutorAuthorityError("executor_ticket_invalid", "volume must be positive")
    return result


def _finite_number(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ExecutorAuthorityError("executor_ticket_invalid", field)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExecutorAuthorityError("executor_ticket_invalid", field) from exc
    if not math.isfinite(number):
        raise ExecutorAuthorityError("executor_ticket_invalid", field)
    return number


def _binding_digest(ticket: Mapping[str, Any], trace_id: str) -> str:
    raw = _canonical({"ticket": dict(ticket), "trace_id": trace_id}).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _audit(db: sqlite3.Connection, *, trace_id: str, event_type: str,
           result: str, reason: str, approval_hash: str | None = None,
           lease_id: str | None = None, mutation: str | None = None,
           binding_digest: str | None = None, now: float | None = None) -> None:
    db.execute(
        """INSERT INTO executor_audit
           (trace_id,event_type,result,reason,approval_hash,lease_id,mutation,binding_digest,occurred_at)
           VALUES(?,?,?,?,?,?,?,?,?)""",
        (trace_id, event_type, result, reason, approval_hash, lease_id,
         mutation, binding_digest, time.time() if now is None else now),
    )


def issue_approval(*, ticket_payload: Mapping[str, Any], trace_id: str,
                   ttl_seconds: int = 120) -> dict[str, Any]:
    trace = str(trace_id or "").strip()
    if not trace or len(trace) > 128:
        raise ExecutorAuthorityError("trace_id_required")
    ticket = _ticket(ticket_payload)
    ttl = max(1, min(int(ttl_seconds), 3600))
    now = time.time()
    approval_id = "niblit-exec-apr-" + secrets.token_urlsafe(32)
    approval_hash = hashlib.sha256(approval_id.encode("utf-8")).hexdigest()
    digest = _binding_digest(ticket, trace)
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """INSERT INTO executor_approvals
               (approval_hash,binding_digest,binding_json,trace_id,status,created_at,expires_at)
               VALUES(?,?,?,?,?,?,?)""",
            (approval_hash, digest, _canonical(ticket), trace, "approved", now, now + ttl),
        )
        _audit(db, trace_id=trace, event_type="approval.issue", result="issued",
               reason="operator_approval_recorded", approval_hash=approval_hash,
               binding_digest=digest, now=now)
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    return {"approval_id": approval_id, "trace_id": trace, "binding_digest": digest,
            "expires_at": now + ttl, "single_use": True, "authority": "niblit-core"}


def consume_approval(*, approval_id: str, ticket_payload: Mapping[str, Any],
                     trace_id: str, lease_id: str = "",
                     owner_identity: str = "", mutation: str = "") -> dict[str, Any]:
    trace = str(trace_id or "").strip()
    supplied_lease = str(lease_id or "").strip()
    owner = str(owner_identity or "").strip()
    mutation_value = str(mutation or "").strip()
    approval_hash = hashlib.sha256(str(approval_id or "").encode("utf-8")).hexdigest()
    digest = ""
    reason = "approval_unavailable"
    ticket: dict[str, Any] | None = None
    try:
        ticket = _ticket(ticket_payload)
        if not trace or len(trace) > 128:
            raise ExecutorAuthorityError("trace_id_required")
        digest = _binding_digest(ticket, trace)
        if not supplied_lease:
            raise ExecutorAuthorityError("lease_required")
        if not owner:
            raise ExecutorAuthorityError("lease_holder_invalid")
        if mutation_value not in ALLOWED_MUTATIONS:
            raise ExecutorAuthorityError("mutation_not_allowlisted")
    except ExecutorAuthorityError as exc:
        reason = exc.code
    now = time.time()
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM executor_approvals WHERE approval_hash=?", (approval_hash,)).fetchone()
        lease = db.execute("SELECT * FROM executor_leases WHERE lease_id=?", (supplied_lease,)).fetchone() if supplied_lease else None
        if row is None:
            _audit(db, trace_id=trace or "trace-unavailable", event_type="approval.consume",
                   result="refused", reason=reason, approval_hash=approval_hash,
                   binding_digest=digest or None, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError(reason)
        if ticket is None or not supplied_lease or not owner:
            _audit(db, trace_id=trace or str(row["trace_id"]), event_type="approval.consume",
                   result="refused", reason=reason, approval_hash=approval_hash,
                   binding_digest=digest or None, lease_id=supplied_lease or None, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError(reason)
        if mutation_value not in ALLOWED_MUTATIONS:
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="mutation_not_allowlisted", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("mutation_not_allowlisted")
        if lease is None:
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_unavailable", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_unavailable")
        if not hmac.compare_digest(str(lease["owner_identity"]), owner):
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_not_owned", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_not_owned")
        if str(lease["trace_id"]) != trace:
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_trace_mismatch", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_trace_mismatch")
        if str(lease["mutation"]) != mutation_value:
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_mutation_mismatch", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_mutation_mismatch")
        if str(lease["approval_hash"] or "") != approval_hash:
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_approval_mismatch", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_approval_mismatch")
        # Approval digest and single-use state are checked before lease-binding
        # details so a changed ticket reports approval_digest_mismatch.
        if row["status"] == "consumed":
            reason = "already_consumed" if hmac.compare_digest(str(row["binding_digest"]), digest) else "approval_digest_mismatch"
            _audit(db, trace_id=trace, event_type="approval.consume", result="refused",
                   reason=reason, approval_hash=approval_hash, lease_id=supplied_lease,
                   binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError(reason)
        if row["status"] == "expired" or float(row["expires_at"]) <= now:
            db.execute("UPDATE executor_approvals SET status='expired' WHERE approval_hash=? AND status='approved'", (approval_hash,))
            _audit(db, trace_id=trace, event_type="approval.expire", result="refused",
                   reason="expired", approval_hash=approval_hash, lease_id=supplied_lease,
                   binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("expired")
        if not hmac.compare_digest(str(row["binding_digest"]), digest) or str(row["trace_id"]) != trace:
            _audit(db, trace_id=trace, event_type="approval.consume", result="refused",
                   reason="approval_digest_mismatch", approval_hash=approval_hash,
                   lease_id=supplied_lease, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("approval_digest_mismatch")
        if row["status"] != "approved":
            _audit(db, trace_id=trace, event_type="approval.consume", result="refused",
                   reason="approval_not_approved", approval_hash=approval_hash,
                   lease_id=supplied_lease, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("approval_not_approved")
        if lease["status"] == "consumed":
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_already_consumed", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_already_consumed")
        if lease["status"] == "expired" or float(lease["expires_at"]) <= now:
            db.execute("UPDATE executor_leases SET status='expired' WHERE lease_id=? AND status='held'", (supplied_lease,))
            _audit(db, trace_id=trace, event_type="lease.expire", result="refused",
                   reason="lease_expired", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_expired")
        if lease["status"] != "held":
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_unavailable", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_unavailable")
        if not hmac.compare_digest(str(lease["binding_digest"] or ""), digest):
            _audit(db, trace_id=trace, event_type="lease.consume", result="refused",
                   reason="lease_binding_mismatch", approval_hash=approval_hash,
                   lease_id=supplied_lease, mutation=mutation_value, binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_binding_mismatch")
        lease_expires_at = float(lease["expires_at"])
        updated = db.execute("UPDATE executor_approvals SET status='consumed',consumed_at=? WHERE approval_hash=? AND status='approved' AND expires_at>?", (now, approval_hash, now))
        if updated.rowcount != 1:
            _audit(db, trace_id=trace, event_type="approval.consume", result="refused",
                   reason="already_consumed", approval_hash=approval_hash, lease_id=supplied_lease,
                   binding_digest=digest, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("already_consumed")
        lease_updated = db.execute("UPDATE executor_leases SET status='consumed',consumed_at=? WHERE lease_id=? AND status='held' AND expires_at>? AND single_use=1", (now, supplied_lease, now))
        if lease_updated.rowcount != 1:
            db.execute("ROLLBACK"); raise ExecutorAuthorityError("lease_already_consumed")
        _audit(db, trace_id=trace, event_type="approval.consume", result="consumed",
               reason="exact_ticket_match", approval_hash=approval_hash, lease_id=supplied_lease,
               mutation=mutation_value, binding_digest=digest, now=now)
        _audit(db, trace_id=trace, event_type="lease.consume", result="consumed",
               reason="single_use", approval_hash=approval_hash, lease_id=supplied_lease,
               mutation=mutation_value, binding_digest=digest, now=now)
        db.execute("COMMIT")
        return {"consumed": True, "approval_id": str(approval_id), "trace_id": trace,
                "binding_digest": digest, "consumed_at": now, "lease_id": supplied_lease,
                "lease_consumed": True, "lease_expires_at": lease_expires_at,
                "mutation": mutation_value, "authority": "niblit-core"}
    except ExecutorAuthorityError:
        if db.in_transaction: db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction: db.execute("ROLLBACK")
        raise ExecutorAuthorityError("executor_approval_store_unavailable") from exc
    finally:
        db.close()


def acquire_lease(*, mutation: str, owner_identity: str, host: str, pid: int,
                  trace_id: str, approval_id: str = "",
                  ttl_seconds: int = DEFAULT_TTL_SECONDS) -> dict[str, Any]:
    now = time.time()
    mutation = str(mutation or "").strip()
    owner = str(owner_identity or "").strip()
    host = str(host or "").strip()
    trace = str(trace_id or "").strip()
    supplied_approval = str(approval_id or "").strip()
    if mutation not in ALLOWED_MUTATIONS:
        raise ExecutorAuthorityError("mutation_not_allowlisted")
    if not supplied_approval:
        raise ExecutorAuthorityError("approval_required")
    if not owner or not host or not trace or int(pid) <= 0:
        raise ExecutorAuthorityError("lease_holder_invalid")
    approval_hash = hashlib.sha256(supplied_approval.encode("utf-8")).hexdigest()
    ttl = max(3, min(int(ttl_seconds), MAX_TTL_SECONDS))
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        approval = db.execute("SELECT * FROM executor_approvals WHERE approval_hash=?", (approval_hash,)).fetchone()
        if approval is None:
            _audit(db, trace_id=trace, event_type="lease.acquire", result="refused",
                   reason="approval_unavailable", approval_hash=approval_hash,
                   mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("approval_unavailable")
        if approval["status"] == "consumed":
            _audit(db, trace_id=trace, event_type="lease.acquire", result="refused",
                   reason="already_consumed", approval_hash=approval_hash,
                   mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("already_consumed")
        if approval["status"] == "expired" or float(approval["expires_at"]) <= now:
            db.execute("UPDATE executor_approvals SET status='expired' WHERE approval_hash=? AND status='approved'", (approval_hash,))
            _audit(db, trace_id=trace, event_type="approval.expire", result="refused",
                   reason="expired", approval_hash=approval_hash, mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("expired")
        if approval["status"] != "approved":
            _audit(db, trace_id=trace, event_type="lease.acquire", result="refused",
                   reason="approval_not_approved", approval_hash=approval_hash,
                   mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("approval_not_approved")
        if str(approval["trace_id"]) != trace:
            _audit(db, trace_id=trace, event_type="lease.acquire", result="refused",
                   reason="approval_digest_mismatch", approval_hash=approval_hash,
                   mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("approval_digest_mismatch")
        if approval["binding_digest"] is None or approval["binding_json"] is None:
            _audit(db, trace_id=trace, event_type="lease.acquire", result="refused",
                   reason="approval_digest_mismatch", approval_hash=approval_hash,
                   mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("approval_digest_mismatch")
        db.execute("UPDATE executor_leases SET status='expired' WHERE status='held' AND expires_at<=?", (now,))
        active = db.execute("SELECT * FROM executor_leases WHERE status='held' AND expires_at>? ORDER BY acquired_at DESC LIMIT 1", (now,)).fetchone()
        if active is not None:
            retry_after = max(1, math.ceil(float(active["expires_at"]) - now))
            _audit(db, trace_id=trace, event_type="lease.acquire", result="refused",
                   reason="lease_conflict", lease_id=str(active["lease_id"]),
                   mutation=mutation, now=now)
            db.execute("COMMIT"); raise ExecutorAuthorityError("lease_conflict", str(retry_after))
        lease_id = "niblit-exec-lease-" + uuid.uuid4().hex
        binding_digest = str(approval["binding_digest"])
        db.execute(
            """INSERT INTO executor_leases
               (lease_id,mutation,owner_identity,host,pid,trace_id,acquired_at,heartbeat_at,expires_at,status,approval_hash,binding_digest,principal_id,single_use)
               VALUES(?,?,?,?,?,?,?,?,?,'held',?,?,?,1)""",
            (lease_id, mutation, owner, host, int(pid), trace, now, now, now + ttl,
             approval_hash, binding_digest, owner),
        )
        _audit(db, trace_id=trace, event_type="lease.acquire", result="acquired",
               reason="approved_allowlisted_mutation", approval_hash=approval_hash,
               lease_id=lease_id, mutation=mutation, binding_digest=binding_digest, now=now)
        db.execute("COMMIT")
        return {"lease_id": lease_id, "approval_id": supplied_approval,
                "trace_id": trace, "mutation": mutation, "owner_identity": owner,
                "host": host, "pid": int(pid), "binding_digest": binding_digest,
                "approval_hash": approval_hash, "single_use": True,
                "heartbeat_at": now, "expires_at": now + ttl, "ttl_seconds": ttl}
    except ExecutorAuthorityError:
        if db.in_transaction: db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction: db.execute("ROLLBACK")
        raise ExecutorAuthorityError("executor_lease_store_unavailable") from exc
    finally:
        db.close()


def heartbeat_lease(*, lease_id: str, owner_identity: str, trace_id: str,
                    ttl_seconds: int = DEFAULT_TTL_SECONDS) -> dict[str, Any]:
    now = time.time()
    ttl = max(3, min(int(ttl_seconds), MAX_TTL_SECONDS))
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM executor_leases WHERE lease_id=?", (lease_id,)).fetchone()
        reason = "lease_unavailable"
        if row is not None and row["status"] == "held" and float(row["expires_at"]) > now and row["owner_identity"] == owner_identity:
            db.execute("UPDATE executor_leases SET heartbeat_at=?,expires_at=? WHERE lease_id=? AND status='held'",
                       (now, now + ttl, lease_id))
            _audit(db, trace_id=trace_id, event_type="lease.heartbeat", result="renewed",
                   reason="holder_confirmed", lease_id=lease_id, mutation=str(row["mutation"]), now=now)
            db.execute("COMMIT")
            return {"lease_id": lease_id, "heartbeat_at": now, "expires_at": now + ttl}
        if row is not None and row["status"] == "held" and float(row["expires_at"]) <= now:
            db.execute("UPDATE executor_leases SET status='expired' WHERE lease_id=? AND status='held'", (lease_id,))
            reason = "lease_expired"
        _audit(db, trace_id=trace_id, event_type="lease.heartbeat", result="refused",
               reason=reason, lease_id=lease_id, now=now)
        db.execute("COMMIT")
        raise ExecutorAuthorityError(reason)
    except ExecutorAuthorityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise ExecutorAuthorityError("executor_lease_store_unavailable") from exc
    finally:
        db.close()


def release_lease(*, lease_id: str, owner_identity: str, trace_id: str) -> dict[str, Any]:
    now = time.time()
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM executor_leases WHERE lease_id=?", (lease_id,)).fetchone()
        if row is None or row["status"] != "held" or row["owner_identity"] != owner_identity:
            _audit(db, trace_id=trace_id, event_type="lease.release", result="refused",
                   reason="lease_not_owned", lease_id=lease_id, now=now)
            db.execute("COMMIT")
            raise ExecutorAuthorityError("lease_not_owned")
        db.execute("UPDATE executor_leases SET status='released',released_at=? WHERE lease_id=? AND status='held'",
                   (now, lease_id))
        _audit(db, trace_id=trace_id, event_type="lease.release", result="released",
               reason="clean_stop", lease_id=lease_id, mutation=str(row["mutation"]), now=now)
        db.execute("COMMIT")
        return {"released": True, "lease_id": lease_id, "released_at": now}
    except ExecutorAuthorityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise ExecutorAuthorityError("executor_lease_store_unavailable") from exc
    finally:
        db.close()


def require_operator_approval_auth(request: Request) -> None:
    """Only the operator control identity may mint a broker-ticket approval."""
    expected = (os.getenv("NIBLIT_CONTROL_API_TOKEN") or "").strip()
    if len(expected) < 32:
        raise HTTPException(503, detail={"code": "operator_control_identity_unconfigured"})
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip(), expected):
        raise HTTPException(401, detail={"code": "operator_control_auth_required"})
    from modules.control_api import guard
    guard(request, mutation=True)


def _cloud_service_auth(request: Request) -> None:
    """Require a dedicated Cloud service identity, separate from operator approval."""
    expected = (os.getenv(SERVICE_TOKEN_ENV) or "").strip()
    if len(expected) < 32:
        raise HTTPException(503, detail={"code": "executor_service_identity_unconfigured"})
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(supplied.strip(), expected):
        raise HTTPException(401, detail={"code": "executor_service_auth_required"})


def _trace(payload: Mapping[str, Any]) -> str:
    value = str(payload.get("trace_id") or "").strip()
    if not value or len(value) > 128:
        raise HTTPException(422, detail={"code": "trace_id_required"})
    return value


def _raise_authority(exc: ExecutorAuthorityError) -> None:
    if exc.code == "lease_conflict":
        retry = max(1, int(exc.detail))
        raise HTTPException(423, detail={"code": exc.code}, headers={"Retry-After": str(retry)})
    consumed_or_mismatch = {
        "already_consumed", "lease_already_consumed", "approval_not_approved",
        "lease_not_owned", "approval_digest_mismatch", "lease_binding_mismatch",
        "lease_trace_mismatch", "lease_mutation_mismatch", "lease_approval_mismatch",
    }
    status = 409 if exc.code in consumed_or_mismatch else 422
    if exc.code in {"expired", "lease_expired"}:
        status = 410
    raise HTTPException(status, detail={"code": exc.code, "detail": exc.detail})


@router.post("/approvals")
def executor_issue_approval(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    require_operator_approval_auth(request)
    try:
        result = issue_approval(ticket_payload=dict(payload.get("ticket") or {}),
                                trace_id=_trace(payload),
                                ttl_seconds=int(payload.get("ttl_seconds", 120)))
        return result
    except ExecutorAuthorityError as exc:
        _raise_authority(exc)


@router.post("/approvals/{approval_id}/consume")
def executor_consume_approval(approval_id: str, payload: dict[str, Any],
                              request: Request) -> dict[str, Any]:
    _cloud_service_auth(request)
    try:
        return consume_approval(approval_id=approval_id,
                                ticket_payload=dict(payload.get("ticket") or {}),
                                trace_id=_trace(payload),
                                lease_id=str(payload.get("lease_id") or ""),
                                owner_identity=str(payload.get("owner_identity") or ""),
                                mutation=str(payload.get("mutation") or ""))
    except ExecutorAuthorityError as exc:
        _raise_authority(exc)


@router.post("/leases/acquire")
def executor_lease_acquire(payload: dict[str, Any], request: Request) -> dict[str, Any]:
    _cloud_service_auth(request)
    try:
        return acquire_lease(
            mutation=str(payload.get("mutation") or ""),
            owner_identity=str(payload.get("owner_identity") or ""),
            host=str(payload.get("host") or ""),
            pid=int(payload.get("pid") or 0),
            trace_id=_trace(payload),
            approval_id=str(payload.get("approval_id") or ""),
            ttl_seconds=int(payload.get("ttl_seconds", DEFAULT_TTL_SECONDS)),
        )
    except ExecutorAuthorityError as exc:
        _raise_authority(exc)


@router.post("/leases/{lease_id}/heartbeat")
def executor_lease_heartbeat(lease_id: str, payload: dict[str, Any],
                              request: Request) -> dict[str, Any]:
    _cloud_service_auth(request)
    try:
        return heartbeat_lease(lease_id=lease_id,
                               owner_identity=str(payload.get("owner_identity") or ""),
                               trace_id=_trace(payload),
                               ttl_seconds=int(payload.get("ttl_seconds", DEFAULT_TTL_SECONDS)))
    except ExecutorAuthorityError as exc:
        _raise_authority(exc)


@router.post("/leases/{lease_id}/release")
def executor_lease_release(lease_id: str, payload: dict[str, Any],
                            request: Request) -> dict[str, Any]:
    _cloud_service_auth(request)
    try:
        return release_lease(lease_id=lease_id,
                             owner_identity=str(payload.get("owner_identity") or ""),
                             trace_id=_trace(payload))
    except ExecutorAuthorityError as exc:
        _raise_authority(exc)


@router.get("/health")
def executor_authority_health() -> dict[str, Any]:
    # Health reveals no credential or lease/approval data.
    try:
        db = _connect()
        db.execute("SELECT 1").fetchone()
        db.close()
    except Exception:
        raise HTTPException(503, detail={"code": "executor_authority_store_unavailable"})
    return {"status": "ok", "authority": "niblit-core", "broker_calls": False}
