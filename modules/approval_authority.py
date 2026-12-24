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
                        approver_role: str = "", channel: str = "",
                        approval_id: str = "") -> bool:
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
            "approval_id": str(approval_id or "")[:256],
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
        ("denied_role", "TEXT"), ("approval_id", "TEXT"),
        ("action_json", "TEXT"), ("preview_json", "TEXT"),
    ):
        if name not in columns:
            db.execute(f"ALTER TABLE operator_approvals ADD COLUMN {name} {sql_type}")
    return db


def issue_approval(*, principal_id: str, tool_name: str,
                   workspace_root: str, action: Mapping[str, Any],
                   ttl_seconds: int = 600,
                   preview: Mapping[str, Any] | None = None) -> dict[str, Any]:
    principal = str(principal_id or "").strip()
    tool = str(tool_name or "").strip()
    root = str(workspace_root or "").strip()
    digest = canonical_action_digest(principal_id=principal, tool_name=tool,
                                     workspace_root=root, action=action)
    preview_json: str | None = None
    if preview:
        try:
            preview_json = canonical_json(dict(preview))
        except (TypeError, ValueError):
            preview_json = None
    ttl = max(30, min(int(ttl_seconds), 3600))
    approval_id = "niblit-apr-" + secrets.token_urlsafe(32)
    approval_hash = hashlib.sha256(approval_id.encode("utf-8")).hexdigest()
    now = time.time()
    try:
        _record_core_audit("approval.issue", "admission", principal, tool, root, digest,
                           approval_id=approval_id)
    except Exception as exc:
        raise ApprovalAuthorityError("audit_unavailable") from exc
    db = _connect()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO operator_approvals(approval_hash,approval_id,principal_id,tool_name,"
            "workspace_root,action_digest,created_at,expires_at,status,action_json,preview_json) "
            "VALUES(?,?,?,?,?,?,?,?,'pending',?,?)",
            (approval_hash, approval_id, principal, tool, root, digest, now, now + ttl,
             canonical_json(dict(action)), preview_json),
        )
        try:
            _record_core_audit("approval.issue", "issued", principal, tool, root, digest,
                               approval_id=approval_id)
        except Exception as exc:
            raise ApprovalAuthorityError("audit_unavailable") from exc
        db.execute("COMMIT")
    except Exception:
        if db.in_transaction:
            db.execute("ROLLBACK")
        raise
    finally:
        db.close()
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
                           approved_by=approver, approver_role=role, channel=source,
                           approval_id=supplied)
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
        try:
            _record_core_audit("approval.decide", "approved", principal, tool, root, digest,
                               approved_by=approver, approver_role=role, channel=source,
                               approval_id=supplied)
        except Exception as exc:
            raise ApprovalAuthorityError("audit_unavailable") from exc
        db.execute("COMMIT")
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
                           approved_by=approver, approver_role=role, channel=source,
                           approval_id=supplied)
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
        try:
            _record_core_audit("approval.decide", "denied", principal, tool, root, digest,
                               approved_by=approver, approver_role=role, channel=source,
                               approval_id=supplied)
        except Exception as exc:
            raise ApprovalAuthorityError("audit_unavailable") from exc
        db.execute("COMMIT")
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
        _record_core_audit("approval.consume", "admission", principal, tool, root, digest,
                           approval_id=supplied)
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
        try:
            _record_core_audit("approval.consume", "consumed", principal, tool, root, digest,
                               approved_by=str(row["approved_by"] or ""),
                               approver_role=str(row["approver_role"] or ""),
                               channel=str(row["channel"] or ""),
                               approval_id=supplied)
        except Exception as exc:
            raise ApprovalAuthorityError("audit_unavailable") from exc
        db.execute("COMMIT")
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


def approval_history(tool_name: str, limit: int = 20) -> list[dict[str, Any]]:
    """Read recent approval records for one tool without creating the database."""
    path = _database_path()
    if not path.is_file():
        return []
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        table = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_approvals'").fetchone()
        if table is None:
            return []
        columns = {r[1] for r in db.execute("PRAGMA table_info(operator_approvals)").fetchall()}
        id_expr = "COALESCE(approval_id,approval_hash)" if "approval_id" in columns else "approval_hash"
        action_expr = "action_json" if "action_json" in columns else "NULL AS action_json"
        rows = db.execute(
            f"SELECT {id_expr} AS id,approval_hash,principal_id,tool_name,workspace_root,action_digest,created_at,expires_at,"
            "consumed_at,status,approved_by,approver_role,channel,approved_at,denied_by,"
            f"denied_role,denied_at,{action_expr} FROM operator_approvals WHERE tool_name=? "
            "ORDER BY created_at DESC LIMIT ?",
            (str(tool_name), max(1, min(int(limit), 100))),
        ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            raw_action = item.pop("action_json", None)
            try:
                action = json.loads(raw_action or "null")
            except ValueError:
                action = None
            item["action"] = action if isinstance(action, dict) else None
            result.append(item)
        return result
    finally:
        db.close()


def approval_record(approval_id: str) -> dict[str, Any] | None:
    """Read one stored approval ticket without creating or changing the store."""
    supplied = str(approval_id or "").strip()
    if not supplied:
        return None
    path = _database_path()
    if not path.is_file():
        return None
    db = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA query_only=ON")
        table = db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='operator_approvals'"
        ).fetchone()
        if table is None:
            return None
        columns = {r[1] for r in db.execute("PRAGMA table_info(operator_approvals)").fetchall()}
        id_expr = "COALESCE(approval_id,approval_hash)" if "approval_id" in columns else "approval_hash"
        action_expr = "action_json" if "action_json" in columns else "NULL AS action_json"
        preview_expr = "preview_json" if "preview_json" in columns else "NULL AS preview_json"
        row = db.execute(
            f"SELECT {id_expr} AS id,approval_hash,principal_id,tool_name,workspace_root,action_digest,"
            "created_at,expires_at,consumed_at,status,approved_by,approver_role,channel,approved_at,"
            f"denied_by,denied_role,denied_at,{action_expr},{preview_expr} "
            "FROM operator_approvals WHERE approval_hash=?",
            (hashlib.sha256(supplied.encode("utf-8")).hexdigest(),),
        ).fetchone()
        if row is None:
            return None
        item = dict(row)
        for field in ("action_json", "preview_json"):
            raw = item.pop(field, None)
            try:
                parsed = json.loads(raw or "null")
            except ValueError:
                parsed = None
            item[field[:-5]] = parsed
        return item
    finally:
        db.close()


def pending_agent_tool_approvals(tool_names: tuple[str, ...] | list[str] | None = None,
                                limit: int = 100) -> list[dict[str, Any]]:
    """Pending operator-UI requests with their approval id and action binding.

    Used only by the authenticated operator approval route. The generic
    metadata queue keeps approval ids hidden.
    """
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
        columns = {r[1] for r in db.execute("PRAGMA table_info(operator_approvals)").fetchall()}
        if "action_json" not in columns:
            return []
        names = [str(name) for name in (tool_names or [])]
        where = "status='pending' AND expires_at>?"
        params: list[Any] = [time.time()]
        if names:
            where += " AND tool_name IN (" + ",".join("?" for _ in names) + ")"
            params.extend(names)
        id_expr = "COALESCE(approval_id,approval_hash)" if "approval_id" in columns else "approval_hash"
        preview_expr = "preview_json" if "preview_json" in columns else "NULL AS preview_json"
        rows = db.execute(
            f"SELECT {id_expr} AS id,principal_id,tool_name,workspace_root,action_digest,"
            "action_json,created_at,expires_at,status, "
            f"{preview_expr} "
            f"FROM operator_approvals WHERE {where} ORDER BY created_at ASC LIMIT ?",
            (*params, max(1, min(int(limit), 200))),
        ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            try:
                action = json.loads(row["action_json"] or "{}")
            except ValueError:
                action = {}
            try:
                preview = json.loads(row["preview_json"] or "null")
            except ValueError:
                preview = None
            items.append({
                "approval_id": row["id"],
                "principal_id": row["principal_id"],
                "tool_name": row["tool_name"],
                "workspace_root": row["workspace_root"],
                "action_digest": row["action_digest"],
                "action": action if isinstance(action, dict) else {},
                "target_path": (action or {}).get("target_path"),
                "preview": preview if isinstance(preview, dict) else None,
                "created_at": row["created_at"],
                "expires_at": row["expires_at"],
                "status": row["status"],
            })
        return items
    finally:
        db.close()


def decide_agent_tool_approval(approval_id: str, *, approve: bool,
                               approved_by: str, approver_role: str,
                               channel: str) -> dict[str, Any]:
    """Approve or deny a stored pending request using its stored action binding."""
    supplied = str(approval_id or "").strip()
    if not supplied:
        raise ApprovalAuthorityError("approval_required")
    path = _database_path()
    if not path.is_file():
        raise ApprovalAuthorityError("approval_unavailable")
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    try:
        row = db.execute(
            "SELECT approval_id,principal_id,tool_name,workspace_root,action_digest,action_json "
            "FROM operator_approvals WHERE approval_hash=?",
            (hashlib.sha256(supplied.encode("utf-8")).hexdigest(),),
        ).fetchone()
    finally:
        db.close()
    if row is None:
        raise ApprovalAuthorityError("approval_unavailable")
    try:
        action = json.loads(row["action_json"] or "")
    except ValueError as exc:
        raise ApprovalAuthorityError("approval_binding_invalid") from exc
    if not isinstance(action, dict):
        raise ApprovalAuthorityError("approval_binding_invalid")
    common = {
        "approval_id": supplied,
        "principal_id": str(row["principal_id"] or ""),
        "tool_name": str(row["tool_name"] or ""),
        "workspace_root": str(row["workspace_root"] or ""),
        "action": action,
    }
    if approve:
        return approve_approval(**common, approved_by=approved_by,
                                approver_role=approver_role, channel=channel)
    return deny_approval(**common, denied_by=approved_by,
                         denied_role=approver_role, channel=channel)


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
    "approval_history", "approval_record", "consume_approval", "decide_agent_tool_approval",
    "deny_approval", "issue_approval", "pending_agent_tool_approvals",
    "pending_approvals",
]
