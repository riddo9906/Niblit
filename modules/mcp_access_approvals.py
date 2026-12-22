"""Core operator view and one-time decisions for MCP client authorizations."""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from modules import external_oauth, mcp_reauth_policy


class McpAccessError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _root() -> Path:
    return mcp_reauth_policy.policy_dir()


def _gateway_roots(root: Path | None = None) -> list[Path]:
    import os
    if root is not None:
        return [Path(root)]
    configured = (os.environ.get("NIBLIT_MCP_GATEWAY_ROOT") or "").strip()
    candidates: list[Path] = []
    if configured:
        candidates.append(Path(configured))
    policy = mcp_reauth_policy.policy_dir()
    candidates.append(policy.parent.parent / "data")
    candidates.append(policy / "data")
    out: list[Path] = []
    for candidate in candidates:
        resolved = candidate.expanduser().resolve()
        if resolved.is_dir() and resolved not in out:
            out.append(resolved)
    return out


def _gateway_dbs(root: Path | None = None) -> dict[str, Path]:
    found: dict[str, Path] = {}
    for base in _gateway_roots(root):
        for path in sorted(base.glob("*/external_oauth.sqlite3")):
            name = path.parent.name
            if name.endswith("-test") or name in found:
                continue
            found[name] = path
    return found


def _known_lower() -> set[str]:
    return {str(n).strip().lower() for n in mcp_reauth_policy.known_clients() if str(n).strip()}


def _connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=5)
    con.row_factory = sqlite3.Row
    return con


def list_access(root: Path | None = None, limit: int = 100) -> dict[str, Any]:
    now = time.time()
    known = _known_lower()
    gateways: list[dict[str, Any]] = []
    for gateway, path in _gateway_dbs(root).items():
        pending: list[dict[str, Any]] = []
        clients: list[dict[str, Any]] = []
        try:
            con = _connect_ro(path)
            try:
                rows = con.execute(
                    "SELECT r.*, c.payload AS client_payload FROM oauth_requests r "
                    "LEFT JOIN oauth_clients c ON c.client_id=r.client_id "
                    "WHERE r.status='pending' AND r.expires_at>? ORDER BY r.created_at ASC LIMIT ?",
                    (now, max(1, min(int(limit), 200))),
                ).fetchall()
                for row in rows:
                    payload = {}
                    try:
                        payload = json.loads(row["client_payload"] or "{}")
                    except ValueError:
                        payload = {}
                    name = str(payload.get("client_name") or "").strip()
                    scopes = json.loads(row["scopes"] or "[]")
                    pending.append({
                        "gateway": gateway, "request_id": row["request_id"],
                        "client_id": row["client_id"], "client_name": name or "unnamed client",
                        "subject": row["subject"], "scopes": sorted(scopes),
                        "created_at": row["created_at"], "expires_at": row["expires_at"],
                        "known": bool(name and name.lower() in known),
                    })
                client_rows = con.execute("SELECT client_id,payload FROM oauth_clients ORDER BY created_at ASC").fetchall()
                pending_by_client: dict[str, int] = {}
                for row in con.execute("SELECT client_id,COUNT(*) c FROM oauth_requests WHERE status='pending' AND expires_at>? GROUP BY client_id", (now,)).fetchall():
                    pending_by_client[row["client_id"]] = int(row["c"])
                for row in client_rows:
                    payload = {}
                    try:
                        payload = json.loads(row["payload"] or "{}")
                    except ValueError:
                        payload = {}
                    live_refresh = con.execute("SELECT COUNT(*) c FROM oauth_tokens WHERE client_id=? AND kind='refresh' AND revoked=0 AND expires_at>?", (row["client_id"], now)).fetchone()["c"]
                    live_access = con.execute("SELECT COUNT(*) c FROM oauth_tokens WHERE client_id=? AND kind='access' AND revoked=0 AND expires_at>?", (row["client_id"], now)).fetchone()["c"]
                    last = con.execute("SELECT scopes,expires_at FROM oauth_tokens WHERE client_id=? AND revoked=0 AND expires_at>? ORDER BY created_at DESC LIMIT 1", (row["client_id"], now)).fetchone()
                    name = str(payload.get("client_name") or "").strip() or "unnamed client"
                    if pending_by_client.get(row["client_id"], 0) > 0:
                        state = "pending"
                    elif live_refresh or live_access:
                        state = "approved"
                    else:
                        state = "reauth_needed"
                    clients.append({
                        "gateway": gateway, "client_id": row["client_id"], "client_name": name,
                        "known": bool(name and name.lower() in known), "state": state,
                        "live_refresh": int(live_refresh), "live_access": int(live_access),
                        "scopes": sorted(json.loads(last["scopes"])) if last else [],
                        "token_expires_at": last["expires_at"] if last else None,
                    })
            finally:
                con.close()
        except Exception as exc:
            gateways.append({"gateway": gateway, "error": type(exc).__name__, "pending": [], "clients": []})
            continue
        gateways.append({"gateway": gateway, "pending": pending, "clients": clients})
    policy = mcp_reauth_policy.status(now)
    afk = policy.get("files", {}).get("afk", {})
    return {
        "checked_at": now, "gateways": gateways,
        "pending_count": sum(len(g.get("pending") or []) for g in gateways),
        "known_clients": mcp_reauth_policy.known_clients(),
        "afk": {"enabled": bool(afk.get("active")), "file": afk},
        "boot_approval": policy.get("files", {}).get("reauth", {}),
        "policy_dir": policy.get("policy_dir"),
    }


def _provider(gateway: str, root: Path | None = None) -> external_oauth.NiblitOAuthProvider:
    if not gateway or any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for ch in gateway):
        raise McpAccessError("gateway_invalid", "Invalid gateway name.")
    dbs = _gateway_dbs(root)
    path = dbs.get(gateway)
    if path is None:
        raise McpAccessError("gateway_unknown", "Unknown gateway.")
    store = external_oauth._Store(path)
    return external_oauth.NiblitOAuthProvider(store=store)


def decide(gateway: str, request_id: str, decision: str, *, expected_client_id: str,
           expected_scopes: list[str], root: Path | None = None) -> dict[str, Any]:
    if decision not in {"approve", "deny"}:
        raise McpAccessError("decision_invalid", "Decision must be approve or deny.")
    provider = _provider(gateway, root)
    record = provider.pending(request_id)
    if record is None:
        raise McpAccessError("request_unknown", "Authorization request not found.")
    if record.get("expired"):
        raise McpAccessError("request_expired", "Authorization request expired.")
    if record.get("status") != "pending":
        raise McpAccessError("request_already_decided", "Authorization request was already decided.")
    if not expected_client_id or str(record.get("client_id")) != str(expected_client_id):
        raise McpAccessError("client_mismatch", "Authorization request client changed.")
    if sorted(str(s) for s in (record.get("scopes") or [])) != sorted(str(s) for s in (expected_scopes or [])):
        raise McpAccessError("scope_mismatch", "Authorization request scopes changed.")
    try:
        url = provider.approve(request_id) if decision == "approve" else provider.deny(request_id)
    except LookupError as exc:
        raise McpAccessError("request_already_decided", "Authorization request was already decided.") from exc
    except TimeoutError as exc:
        raise McpAccessError("request_expired", "Authorization request expired.") from exc
    client = record.get("client") or {}
    return {
        "gateway": gateway, "request_id": request_id, "decision": decision,
        "client_id": record.get("client_id"), "client_name": getattr(client, "client_name", "") or "",
        "scopes": sorted(str(s) for s in record.get("scopes") or []),
        "audit_recorded": True, "redirect_stored": bool(url),
    }


def approve_all(root: Path | None = None) -> dict[str, Any]:
    listing = list_access(root)
    approved: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for gateway in listing["gateways"]:
        for item in gateway.get("pending") or []:
            if not item.get("known"):
                skipped.append({"gateway": item["gateway"], "request_id": item["request_id"],
                                "client_name": item["client_name"], "reason": "client_not_known"})
                continue
            try:
                result = decide(item["gateway"], item["request_id"], "approve",
                                expected_client_id=item["client_id"],
                                expected_scopes=item["scopes"], root=root)
                approved.append(result)
            except McpAccessError as exc:
                skipped.append({"gateway": item["gateway"], "request_id": item["request_id"],
                                "client_name": item["client_name"], "reason": exc.code})
    return {"approved": approved, "skipped": skipped,
            "approved_count": len(approved), "skipped_count": len(skipped)}


def set_afk(enabled: bool, hours: float = 8.0) -> dict[str, Any]:
    known = mcp_reauth_policy.known_clients()
    if enabled and not known:
        raise McpAccessError("known_clients_missing", "Add known clients to the boot approval file first.")
    ceiling = external_oauth.max_scopes()
    if not ceiling:
        raise McpAccessError("scope_ceiling_missing", "Gateway scope ceiling is empty.")
    try:
        bounded = max(0.1, min(float(hours), 8.0))
    except (TypeError, ValueError) as exc:
        raise McpAccessError("hours_invalid", "Hours must be a number.") from exc
    path = mcp_reauth_policy.write_afk(enabled=bool(enabled), hours=bounded,
                                       allow_clients=known, max_scopes=ceiling, max_ttl_seconds=3600)
    data = json.loads(path.read_text(encoding="utf-8"))
    return {"enabled": bool(data.get("enabled")), "hours": bounded, "until": data.get("until"),
            "allow_clients": data.get("allow_clients") or [], "max_scopes": data.get("max_scopes") or [],
            "path": str(path)}
