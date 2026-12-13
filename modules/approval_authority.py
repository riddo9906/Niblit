"""Core-owned, digest-bound one-time operator approvals.

The approval id is a bearer reference only. Authority is derived from the
Core-owned SQLite record and is bound to principal, tool, workspace root and
canonical action payload. Tool modules may consume approvals but cannot mint
production authority in their own stores.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping


class ApprovalAuthorityError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail or code


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=True, allow_nan=False)


def canonical_action_digest(*, principal_id: str, tool_name: str,
                            workspace_root: str, action: Mapping[str, Any]) -> str:
    payload = {
        "principal_id": str(principal_id or "").strip(),
        "tool_name": str(tool_name or "").strip(),
        "workspace_root": str(workspace_root or "").strip(),
        "action": dict(action),
    }
    if not all((payload["principal_id"], payload["tool_name"], payload["workspace_root"])):
        raise ApprovalAuthorityError("approval_binding_invalid")
    try:
        encoded = canonical_json(payload).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ApprovalAuthorityError("approval_binding_invalid") from exc
    return hashlib.sha256(encoded).hexdigest()


def _database_path() -> Path:
    configured = (os.getenv("NIBLIT_CORE_APPROVAL_DB") or "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    data_dir = (os.getenv("NIBLIT_DATA_DIR") or "").strip()
    root = Path(data_dir).expanduser() if data_dir else Path(__file__).resolve().parents[1] / "data"
    return root / "core_operator_approvals.sqlite3"


def _record_core_audit(action: str, outcome: str, principal_id: str,
                        tool_name: str, workspace_root: str,
                        action_digest: str, *, approved_by: str = "",
                        approver_role: str = "", channel: str = "") -> bool:
    """Write a redacted approval lifecycle receipt to Core's canonical audit."""
    from modules import telemetry
    from modules.capability_registry import get_capability_registry

    trace_id = telemetry.current_trace_id()
    trace_carrier: dict[str, str] = {}
    telemetry.inject(trace_carrier)
    registry = get_capability_registry()
    registry.record_execution(
        tool_id="core.approval.authority", status=outcome, trace_id=trace_id,
        workspace_id=workspace_root, actor_id=principal_id,
        error=None,
    )
    registry.record_audit(
        "core.approval.lifecycle", action, outcome,
        canonical_json({
            "principal_id": principal_id,
            "tool_name": tool_name,
            "workspace_root": workspace_root,
            "action_digest": action_digest,
            "approved_by": str(approved_by or "")[:128],
            "approver_role": str(approver_role or "")[:64],
            "channel": str(channel or "")[:32],
            "trace_id": trace_id,
            "traceparent": trace_carrier.get("traceparent"),
            "tracestate": trace_carrier.get("tracestate"),
        }),
    )
    return True


def _connect() -> sqlite3.Connection:
    path = _database_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=10000")
    db.execute("""CREATE TABLE IF NOT EXISTS operator_approvals(
        approval_hash TEXT PRIMARY KEY,
        principal_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        workspace_root TEXT NOT NULL,
        action_digest TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        consumed_at REAL,
        status TEXT NOT NULL DEFAULT 'pending',
        approved_by TEXT,
        channel TEXT,
        approved_at REAL,
        denied_by TEXT,
        denied_at REAL,
        approver_role TEXT,
        denied_role TEXT
    )""")
    # Additive migration for existing Core approval databases.
    columns = {row[1] for row in db.execute("PRAGMA table_info(operator_approvals)").fetchall()}
    for name, sql_type in (
        ("approved_by", "TEXT"), ("channel", "TEXT"),
        ("approved_at", "REAL"), ("denied_by", "TEXT"),
        ("denied_at", "REAL"), ("approver_role", "TEXT"),
        ("denied_role", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE operator_approvals ADD COLUMN {name} {sql_type}")
    return db


def issue_approval(*, principal_id: str, tool_name: str,
                   workspace_root: str, action: Mapping[str, Any],
                   ttl_seconds: int = 600) -> dict[str, Any]:
    principal = str(principal_id or "").strip()
    tool = str(tool_name or "").strip()
    root = str(workspace_root or "").strip()
    digest = canonical_action_digest(principal_id=principal, tool_name=tool,
                                     workspace_root=root, action=action)
    ttl = max(30, min(int(ttl_seconds), 3600))
    approval_id = "niblit-apr-" + secrets.token_urlsafe(32)
    approval_hash = hashlib.sha256(approval_id.encode("utf-8")).hexdigest()
    now = time.time()
    try:
        _record_core_audit("approval.issue", "admission", principal, tool, root, digest)
    except Exception as exc:
        raise ApprovalAuthorityError("audit_unavailable") from exc
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO operator_approvals(approval_hash,principal_id,tool_name,"
            "workspace_root,action_digest,created_at,expires_at,status) "
            "VALUES(?,?,?,?,?,?,?,'pending')",
            (approval_hash, principal, tool, root, digest, now, now + ttl),
        )
        db.execute("COMMIT")
    except Exception:
        db.execute("ROLLBACK")
        raise
    finally:
        db.close()
    try:
        _record_core_audit("approval.issue", "issued", principal, tool, root, digest)
    except Exception:
        # The durable admission receipt is already present; never claim no audit.
        pass
    return {
        "approval_id": approval_id,
        "audit_recorded": True,
        "principal_id": principal,
        "tool_name": tool,
        "workspace_root": root,
        "action_digest": digest,
        "created_at": now,
        "expires_at": now + ttl,
        "single_use": True,
    }


def approve_approval(*, approval_id: str, principal_id: str, tool_name: str,
                     workspace_root: str, action: Mapping[str, Any],
                     approved_by: str, approver_role: str,
                     channel: str, now: float | None = None) -> dict[str, Any]:
    """Record a separate, authenticated human decision for one exact action.

    Call only from a Core operator boundary after authenticating the human
    approver. Issuing an approval never implies that the human has approved it.
    """
    supplied = str(approval_id or "").strip()
    approver = str(approved_by or "").strip()
    role = str(approver_role or "").strip()
    source = str(channel or "").strip().lower()
    if not supplied:
        raise ApprovalAuthorityError("approval_required")
    if not approver or len(approver) > 128:
        raise ApprovalAuthorityError("approval_approver_required")
    if role != "niblit.operator":
        raise ApprovalAuthorityError("approval_approver_role_invalid")
    if source not in {"desktop", "phone", "operator_ui", "signed_operator"}:
        raise ApprovalAuthorityError("approval_channel_invalid")
    principal = str(principal_id or "").strip()
    tool = str(tool_name or "").strip()
    root = str(workspace_root or "").strip()
    digest = canonical_action_digest(principal_id=principal, tool_name=tool,
                                     workspace_root=root, action=action)
    approval_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    current = time.time() if now is None else float(now)
    try:
        _record_core_audit("approval.decide", "admission", principal, tool, root, digest,
                           approved_by=approver, approver_role=role, channel=source)
    except Exception as exc:
        raise ApprovalAuthorityError("audit_unavailable") from exc
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM operator_approvals WHERE approval_hash=?",
            (approval_hash,),
        ).fetchone()
        if row is None:
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_unavailable")
        if row["status"] != "pending":
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_already_decided")
        if float(row["expires_at"]) <= current:
            db.execute(
                "UPDATE operator_approvals SET status='expired' WHERE approval_hash=?",
                (approval_hash,),
            )
            db.execute("COMMIT")
            raise ApprovalAuthorityError("approval_expired")
        checks = (
            ("principal_id", principal, "approval_principal_mismatch"),
            ("tool_name", tool, "approval_tool_mismatch"),
            ("workspace_root", root, "approval_workspace_mismatch"),
            ("action_digest", digest, "approval_digest_mismatch"),
        )
        for field, supplied_value, code in checks:
            if not hmac.compare_digest(str(row[field]), supplied_value):
                db.execute("ROLLBACK")
                raise ApprovalAuthorityError(code)
        changed = db.execute(
            "UPDATE operator_approvals SET status='approved',approved_by=?,approver_role=?,channel=?,approved_at=? "
            "WHERE approval_hash=? AND status='pending'",
            (approver, role, source, current, approval_hash),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_already_decided")
        db.execute("COMMIT")
        try:
            _record_core_audit("approval.decide", "approved", principal, tool, root, digest,
                               approved_by=approver, approver_role=role, channel=source)
        except Exception:
            pass
        return {
            "approved": True, "approved_by": approver,
            "approver_role": role, "channel": source,
            "approved_at": current, "action_digest": digest,
            "principal_id": principal, "tool_name": tool,
        }
    except ApprovalAuthorityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise ApprovalAuthorityError("approval_store_unavailable") from exc
    finally:
        db.close()



def deny_approval(*, approval_id: str, principal_id: str, tool_name: str,
                  workspace_root: str, action: Mapping[str, Any],
                  denied_by: str, denied_role: str,
                  channel: str, now: float | None = None) -> dict[str, Any]:
    """Record a separate human denial for one exact pending action."""
    supplied = str(approval_id or "").strip()
    approver = str(denied_by or "").strip()
    role = str(denied_role or "").strip()
    source = str(channel or "").strip().lower()
    if not supplied:
        raise ApprovalAuthorityError("approval_required")
    if not approver or len(approver) > 128:
        raise ApprovalAuthorityError("approval_approver_required")
    if role != "niblit.operator":
        raise ApprovalAuthorityError("approval_approver_role_invalid")
    if source not in {"desktop", "phone", "operator_ui", "signed_operator"}:
        raise ApprovalAuthorityError("approval_channel_invalid")
    principal = str(principal_id or "").strip()
    tool = str(tool_name or "").strip()
    root = str(workspace_root or "").strip()
    digest = canonical_action_digest(principal_id=principal, tool_name=tool,
                                     workspace_root=root, action=action)
    approval_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    current = time.time() if now is None else float(now)
    try:
        _record_core_audit("approval.decide", "admission", principal, tool, root, digest,
                           approved_by=approver, approver_role=role, channel=source)
    except Exception as exc:
        raise ApprovalAuthorityError("audit_unavailable") from exc
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM operator_approvals WHERE approval_hash=?",
            (approval_hash,),
        ).fetchone()
        if row is None:
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_unavailable")
        if row["status"] != "pending":
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_already_decided")
        if float(row["expires_at"]) <= current:
            db.execute(
                "UPDATE operator_approvals SET status='expired' WHERE approval_hash=?",
                (approval_hash,),
            )
            db.execute("COMMIT")
            raise ApprovalAuthorityError("approval_expired")
        checks = (
            ("principal_id", principal, "approval_principal_mismatch"),
            ("tool_name", tool, "approval_tool_mismatch"),
            ("workspace_root", root, "approval_workspace_mismatch"),
            ("action_digest", digest, "approval_digest_mismatch"),
        )
        for field, supplied_value, code in checks:
            if not hmac.compare_digest(str(row[field]), supplied_value):
                db.execute("ROLLBACK")
                raise ApprovalAuthorityError(code)
        changed = db.execute(
            "UPDATE operator_approvals SET status='denied',denied_by=?,denied_role=?,denied_at=?,channel=? "
            "WHERE approval_hash=? AND status='pending'",
            (approver, role, current, source, approval_hash),
        )
        if changed.rowcount != 1:
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_already_decided")
        db.execute("COMMIT")
        try:
            _record_core_audit("approval.decide", "denied", principal, tool, root, digest,
                               approved_by=approver, approver_role=role, channel=source)
        except Exception:
            pass
        return {
            "denied": True, "denied_by": approver, "denied_role": role,
            "channel": source,
            "denied_at": current, "action_digest": digest,
            "principal_id": principal, "tool_name": tool,
        }
    except ApprovalAuthorityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise ApprovalAuthorityError("approval_store_unavailable") from exc
    finally:
        db.close()


def consume_approval(*, approval_id: str, principal_id: str, tool_name: str,
                     workspace_root: str, action: Mapping[str, Any],
                     now: float | None = None) -> dict[str, Any]:
    supplied = str(approval_id or "").strip()
    if not supplied:
        raise ApprovalAuthorityError("approval_required")
    principal = str(principal_id or "").strip()
    tool = str(tool_name or "").strip()
    root = str(workspace_root or "").strip()
    digest = canonical_action_digest(principal_id=principal, tool_name=tool,
                                     workspace_root=root, action=action)
    approval_hash = hashlib.sha256(supplied.encode("utf-8")).hexdigest()
    current = time.time() if now is None else float(now)
    try:
        _record_core_audit("approval.consume", "admission", principal, tool, root, digest)
    except Exception as exc:
        raise ApprovalAuthorityError("audit_unavailable") from exc
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            "SELECT * FROM operator_approvals WHERE approval_hash=?",
            (approval_hash,),
        ).fetchone()
        if row is None:
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_unavailable")
        if row["status"] == "pending":
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_not_approved")
        if row["status"] == "denied":
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_denied")
        if row["status"] != "approved":
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_replayed")
        if float(row["expires_at"]) <= current:
            db.execute(
                "UPDATE operator_approvals SET status='expired' WHERE approval_hash=?",
                (approval_hash,),
            )
            db.execute("COMMIT")
            raise ApprovalAuthorityError("approval_expired")
        if not hmac.compare_digest(str(row["principal_id"]), principal):
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_principal_mismatch")
        if not hmac.compare_digest(str(row["tool_name"]), tool):
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_tool_mismatch")
        if not hmac.compare_digest(str(row["workspace_root"]), root):
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_workspace_mismatch")
        if not hmac.compare_digest(str(row["action_digest"]), digest):
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_digest_mismatch")
        updated = db.execute(
            "UPDATE operator_approvals SET status='consumed',consumed_at=? "
            "WHERE approval_hash=? AND status='approved'",
            (current, approval_hash),
        )
        if updated.rowcount != 1:
            db.execute("ROLLBACK")
            raise ApprovalAuthorityError("approval_replayed")
        db.execute("COMMIT")
        try:
            _record_core_audit("approval.consume", "consumed", principal, tool, root, digest,
                               approved_by=str(row["approved_by"] or ""),
                               approver_role=str(row["approver_role"] or ""),
                               channel=str(row["channel"] or ""))
        except Exception:
            # The admission receipt was durable before the transaction.
            pass
        return {
            "consumed": True, "audit_recorded": True,
            "action_digest": digest, "principal_id": principal, "tool_name": tool,
            "approved_by": str(row["approved_by"] or ""),
            "approver_role": str(row["approver_role"] or ""),
            "channel": str(row["channel"] or ""),
            "approved_at": row["approved_at"],
        }
    except ApprovalAuthorityError:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    except Exception as exc:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise ApprovalAuthorityError("approval_store_unavailable") from exc
    finally:
        db.close()


def pending_approvals(limit: int = 100) -> list[dict[str, Any]]:
    """Read the approval queue without creating the database on GET."""
    path = _database_path()
    if not path.is_file():
        return []
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_approvals'"
        ).fetchone()
        if table is None:
            return []
        rows = db.execute(
            "SELECT principal_id,tool_name,workspace_root,action_digest,"
            "created_at,expires_at,status,approved_by,approver_role,channel,approved_at,"
            "denied_by,denied_role,denied_at "
            "FROM operator_approvals WHERE status IN ('pending','approved') "
            "AND expires_at>? ORDER BY created_at ASC LIMIT ?",
            (time.time(), max(1, min(int(limit), 200))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        db.close()


__all__ = [
    "ApprovalAuthorityError", "approve_approval", "canonical_action_digest", "canonical_json",
    "consume_approval", "deny_approval", "issue_approval", "pending_approvals",
]
