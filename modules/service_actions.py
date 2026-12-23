"""Core app tools with one action ledger and Core's approval store.

Reads run alone and are recorded. Writes, sends and deletes create one
digest-bound pending approval in modules.approval_authority and run only after
the operator approves. The same write request twice returns the first request
id and does the work once. Secret values are read from D:/NiblitAIOS/secrets
and are never returned or logged.
"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException

router = APIRouter(prefix="/api/stack/apps", tags=["stack-apps"])

REPO = Path(__file__).resolve().parents[1]
STATE_DIR = Path(os.environ.get("NIBLIT_STACK_STATE_DIR") or "D:/NiblitAIOS/data/stack")
LEDGER = STATE_DIR / "actions.sqlite3"
SECRETS = Path(os.environ.get("NIBLIT_SECRETS_DIR") or "D:/NiblitAIOS/secrets")
MAP_FILE = REPO / "config" / "service_map.r23.json"

APPROVAL_TOOL = "stack.app.write"
APPROVAL_ROOT = "D:/NiblitAIOS"
APPROVAL_TTL_SECONDS = 3600
_LOCK = threading.RLock()


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat()


def _service_map() -> dict[str, Any]:
    try:
        data = json.loads(MAP_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _secret_path(name: str) -> Path:
    return SECRETS / name


def _secret_text(name: str) -> str | None:
    path = _secret_path(name)
    try:
        if path.is_file():
            value = path.read_text(encoding="utf-8").strip()
            return value or None
    except OSError:
        return None
    return None


def _db() -> sqlite3.Connection:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(LEDGER, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute(
        "CREATE TABLE IF NOT EXISTS actions ("
        "request_id TEXT PRIMARY KEY, caller TEXT NOT NULL, app TEXT NOT NULL, "
        "operation TEXT NOT NULL, payload_hash TEXT NOT NULL, status TEXT NOT NULL, "
        "approval_id TEXT, result_json TEXT, error TEXT, params_json TEXT, created_at REAL NOT NULL, "
        "updated_at REAL NOT NULL, decided_by TEXT, decided_at REAL)"
    )
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS actions_write_idempotency "
        "ON actions(caller, app, operation, payload_hash) WHERE status != 'read'"
    )
    return db


def _row_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = dict(row)
    if data.get("result_json"):
        try:
            data["result"] = json.loads(data["result_json"])
        except ValueError:
            data["result"] = None
    else:
        data["result"] = None
    data.pop("result_json", None)
    return data


def _payload_hash(app: str, operation: str, params: Any) -> str:
    encoded = json.dumps({"app": app, "operation": operation, "params": params},
                         sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _http_json(url: str, *, method: str = "GET", payload: Any = None,
               headers: dict[str, str] | None = None,
               timeout: float = 15.0) -> tuple[int, Any, str]:
    data = None
    hdrs = {"Accept": "application/json", "User-Agent": "Niblit-Core/1"}
    if headers:
        hdrs.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(body), ""
            except ValueError:
                return resp.status, body, ""
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        try:
            return exc.code, json.loads(body), ""
        except ValueError:
            return exc.code, body, ""
    except Exception as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"


# ── app reads ────────────────────────────────────────────────────────────────

def _github_headers() -> tuple[dict[str, str] | None, str]:
    token = _secret_text("github.token")
    if not token:
        return None, "secret_missing: D:/NiblitAIOS/secrets/github.token"
    return {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28"}, ""


def _read_github(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    headers, missing = _github_headers()
    if not headers:
        return {"ok": False, "error": missing}
    owner = str(params.get("owner") or "").strip()
    repo = str(params.get("repo") or "").strip()
    if operation == "repo_get" and owner and repo:
        code, data, err = _http_json(f"https://api.github.com/repos/{owner}/{repo}", headers=headers)
    elif operation == "issues_list" and owner and repo:
        state = urllib.parse.quote(str(params.get("state") or "open"))
        code, data, err = _http_json(
            f"https://api.github.com/repos/{owner}/{repo}/issues?state={state}&per_page=5", headers=headers)
    elif operation == "pulls_list" and owner and repo:
        code, data, err = _http_json(
            f"https://api.github.com/repos/{owner}/{repo}/pulls?state=open&per_page=5", headers=headers)
    else:
        return {"ok": False, "error": "unsupported_read_or_missing_params"}
    if code != 200:
        return {"ok": False, "error": f"github_http_{code}", "detail": err or str(data)[:200]}
    return {"ok": True, "data": data}


def _read_shopify(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    if operation != "status":
        return {"ok": False, "error": "unsupported_read"}
    try:
        from modules import shopify_access
        return {"ok": True, "data": shopify_access.status()}
    except Exception as exc:
        return {"ok": False, "error": getattr(exc, "code", type(exc).__name__),
                "detail": str(getattr(exc, "detail", exc))[:200]}


def _read_vercel(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    token = _secret_text("vercel_api.key")
    if not token:
        return {"ok": False, "error": "secret_missing: D:/NiblitAIOS/secrets/vercel_api.key"}
    headers = {"Authorization": "Bearer " + token}
    if operation == "projects_list":
        code, data, err = _http_json("https://api.vercel.com/v9/projects?limit=5", headers=headers)
    elif operation == "deployments_list":
        code, data, err = _http_json("https://api.vercel.com/v6/deployments?limit=5", headers=headers)
    else:
        return {"ok": False, "error": "unsupported_read"}
    if code != 200:
        return {"ok": False, "error": f"vercel_http_{code}", "detail": err or str(data)[:200]}
    return {"ok": True, "data": data}


def _google_json(name: str) -> dict[str, Any] | None:
    text = _secret_text(name)
    if not text:
        return None
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else None
    except ValueError:
        return None


def _google_access_token(creds: dict[str, Any]) -> tuple[str | None, str]:
    token = str(creds.get("access_token") or "").strip()
    if token:
        return token, ""
    refresh = str(creds.get("refresh_token") or "").strip()
    client_id = str(creds.get("client_id") or "").strip()
    client_secret = str(creds.get("client_secret") or "").strip()
    if refresh and client_id and client_secret:
        form = urllib.parse.urlencode({
            "grant_type": "refresh_token", "refresh_token": refresh,
            "client_id": client_id, "client_secret": client_secret,
        }).encode("utf-8")
        req = urllib.request.Request("https://oauth2.googleapis.com/token", data=form,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            return str(data.get("access_token") or "") or None, ""
        except Exception as exc:
            return None, f"token_refresh_failed: {type(exc).__name__}"
    return None, "google_credentials_need_access_token_or_refresh_token"


def _read_calendar(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    if operation != "events_list":
        return {"ok": False, "error": "unsupported_read"}
    creds = _google_json("google-calendar.credentials.json")
    if not creds:
        return {"ok": False, "error": "secret_missing: D:/NiblitAIOS/secrets/google-calendar.credentials.json"}
    token, err = _google_access_token(creds)
    if not token:
        return {"ok": False, "error": err or "google_token_missing"}
    calendar_id = urllib.parse.quote(str(creds.get("calendar_id") or "primary"))
    code, data, err = _http_json(
        f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events?maxResults=5&singleEvents=true&orderBy=startTime",
        headers={"Authorization": "Bearer " + token})
    if code != 200:
        return {"ok": False, "error": f"calendar_http_{code}", "detail": err or str(data)[:200]}
    return {"ok": True, "data": data}


def _read_mt5_demo(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    if operation not in ("health", "terminal"):
        return {"ok": False, "error": "unsupported_read", "detail": "only read-only demo health is enabled"}
    code, data, err = _http_json("http://127.0.0.1:8793/health", timeout=8)
    if code != 200 or not isinstance(data, dict):
        return {"ok": False, "error": f"adapter_http_{code}", "detail": err or ""}
    return {"ok": True, "data": {"status": data.get("status"),
                                 "terminal_connected": bool(data.get("terminal_connected")),
                                 "mode": "demo-read-only"}}


READ_HANDLERS = {
    "github": _read_github,
    "shopify": _read_shopify,
    "vercel": _read_vercel,
    "google_calendar": _read_calendar,
    "mt5_demo": _read_mt5_demo,
}


# ── app writes (only after one operator approval) ───────────────────────────

def _write_github(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    headers, missing = _github_headers()
    if not headers:
        return {"ok": False, "error": missing}
    owner = str(params.get("owner") or "").strip()
    repo = str(params.get("repo") or "").strip()
    if operation == "issue_create" and owner and repo and params.get("title"):
        code, data, err = _http_json(f"https://api.github.com/repos/{owner}/{repo}/issues",
                                     method="POST", payload={"title": str(params["title"]),
                                                             "body": str(params.get("body") or "")},
                                     headers=headers)
    elif operation == "issue_comment" and owner and repo and params.get("issue_number") and params.get("body"):
        code, data, err = _http_json(
            f"https://api.github.com/repos/{owner}/{repo}/issues/{int(params['issue_number'])}/comments",
            method="POST", payload={"body": str(params["body"])}, headers=headers)
    else:
        return {"ok": False, "error": "unsupported_write_or_missing_params"}
    if code not in (200, 201):
        return {"ok": False, "error": f"github_http_{code}", "detail": err or str(data)[:200]}
    return {"ok": True, "data": {"id": data.get("id") if isinstance(data, dict) else None,
                                 "url": data.get("html_url") if isinstance(data, dict) else None}}


def _write_vercel(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    token = _secret_text("vercel_api.key")
    if not token:
        return {"ok": False, "error": "secret_missing: D:/NiblitAIOS/secrets/vercel_api.key"}
    if operation != "deployment_create" or not params.get("name"):
        return {"ok": False, "error": "unsupported_write_or_missing_params"}
    code, data, err = _http_json("https://api.vercel.com/v13/deployments", method="POST",
                                 payload=params, headers={"Authorization": "Bearer " + token})
    if code not in (200, 201):
        return {"ok": False, "error": f"vercel_http_{code}", "detail": err or str(data)[:200]}
    return {"ok": True, "data": data}


def _write_calendar(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    creds = _google_json("google-calendar.credentials.json")
    if not creds:
        return {"ok": False, "error": "secret_missing: D:/NiblitAIOS/secrets/google-calendar.credentials.json"}
    token, err = _google_access_token(creds)
    if not token:
        return {"ok": False, "error": err or "google_token_missing"}
    calendar_id = urllib.parse.quote(str(creds.get("calendar_id") or "primary"))
    headers = {"Authorization": "Bearer " + token}
    if operation == "event_create" and params.get("summary") and params.get("start") and params.get("end"):
        payload = {"summary": str(params["summary"]), "start": params["start"], "end": params["end"]}
        code, data, err = _http_json(
            f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events",
            method="POST", payload=payload, headers=headers)
    elif operation == "event_update" and params.get("event_id"):
        code, data, err = _http_json(
            f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{urllib.parse.quote(str(params['event_id']))}",
            method="PATCH", payload={k: v for k, v in params.items() if k != "event_id"}, headers=headers)
    elif operation == "event_delete" and params.get("event_id"):
        code, data, err = _http_json(
            f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events/{urllib.parse.quote(str(params['event_id']))}",
            method="DELETE", headers=headers)
    else:
        return {"ok": False, "error": "unsupported_write_or_missing_params"}
    if code not in (200, 201, 204):
        return {"ok": False, "error": f"calendar_http_{code}", "detail": err or str(data)[:200]}
    return {"ok": True, "data": {"status": code, "id": data.get("id") if isinstance(data, dict) else None}}


def _write_internal(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    # Harmless local write used to prove approve-once without touching an app.
    if operation != "note":
        return {"ok": False, "error": "unsupported_write"}
    notes = STATE_DIR / "notes.json"
    existing = []
    try:
        existing = json.loads(notes.read_text(encoding="utf-8"))
        if not isinstance(existing, list):
            existing = []
    except (OSError, ValueError):
        pass
    entry = {"at": _iso(), "note": str(params.get("note") or "")[:500]}
    existing.append(entry)
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    notes.write_text(json.dumps(existing[-50:], indent=2), encoding="utf-8")
    return {"ok": True, "data": entry}


def _write_shopify(operation: str, params: dict[str, Any]) -> dict[str, Any]:
    # Shopify writes use the existing governed draft path; no direct store write.
    return {"ok": False, "error": "use_existing_shopify_draft_approval_flow"}


WRITE_HANDLERS = {
    "github": _write_github,
    "vercel": _write_vercel,
    "google_calendar": _write_calendar,
    "shopify": _write_shopify,
    "internal": _write_internal,
}


def _approval_action(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "request_id": row["request_id"],
        "caller": row["caller"],
        "app": row["app"],
        "operation": row["operation"],
        "params": json.loads(row.get("params_json") or "{}") if row.get("params_json") else {},
        "payload_hash": row["payload_hash"],
    }


def _notify_trigger(kind: str, payload: dict[str, Any]) -> None:
    try:
        from modules import event_triggers
        event_triggers.notify(kind, payload)
    except Exception:
        pass


@router.get("")
def list_apps() -> dict[str, Any]:
    apps = (_service_map().get("enabled_apps") or {})
    result = {}
    for name, cfg in apps.items():
        if not isinstance(cfg, dict):
            continue
        files = [str(x) for x in (cfg.get("secret_files") or [])]
        result[name] = {
            "enabled": bool(cfg.get("enabled", True)),
            "secret_files": files,
            "secret_ready": all(_secret_path(f).is_file() for f in files) if files else True,
            "reads": cfg.get("reads") or [],
            "writes": cfg.get("writes") or [],
            "read_only": bool(cfg.get("read_only", False)),
        }
    result.setdefault("internal", {"enabled": True, "secret_files": [], "secret_ready": True,
                                   "reads": [], "writes": ["note"], "read_only": False})
    return {"ok": True, "apps": result, "secrets_directory": str(SECRETS)}


@router.post("/read")
def app_read(payload: dict[str, Any]) -> dict[str, Any]:
    app = str(payload.get("app") or "").strip()
    operation = str(payload.get("operation") or "").strip()
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    caller = str(payload.get("caller") or "core.api")[:120]
    handler = READ_HANDLERS.get(app)
    if handler is None:
        raise HTTPException(status_code=400, detail={"error": "unknown_app", "app": app})
    started = time.perf_counter()
    try:
        result = handler(operation, params)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    request_id = "req-" + os.urandom(8).hex()
    now = _now()
    with _LOCK:
        db = _db()
        try:
            db.execute(
                "INSERT INTO actions(request_id,caller,app,operation,payload_hash,status,result_json,created_at,updated_at)"
                " VALUES(?,?,?,?,?,'read',?,?,?)",
                (request_id, caller, app, operation,
                 _payload_hash(app, operation, params),
                 json.dumps(result)[:20000], now, now))
        finally:
            db.close()
    return {"ok": bool(result.get("ok")), "request_id": request_id, "caller": caller,
            "app": app, "operation": operation, "result": result,
            "duration_ms": int((time.perf_counter() - started) * 1000)}


@router.post("/request")
def app_write_request(payload: dict[str, Any]) -> dict[str, Any]:
    app = str(payload.get("app") or "").strip()
    operation = str(payload.get("operation") or "").strip()
    params = payload.get("params") if isinstance(payload.get("params"), dict) else {}
    caller = str(payload.get("caller") or "core.api")[:120]
    if app not in READ_HANDLERS and app != "internal":
        raise HTTPException(status_code=400, detail={"error": "unknown_app", "app": app})
    if not operation:
        raise HTTPException(status_code=400, detail={"error": "operation_required"})
    digest = _payload_hash(app, operation, params)
    with _LOCK:
        db = _db()
        try:
            row = db.execute(
                "SELECT * FROM actions WHERE caller=? AND app=? AND operation=? AND payload_hash=? AND status != 'read'",
                (caller, app, operation, digest)).fetchone()
            if row is not None:
                data = _row_dict(row)
                return {"ok": True, "duplicate": True, "request_id": data["request_id"],
                        "caller": data["caller"], "status": data["status"],
                        "approval_id": data.get("approval_id"), "result": data.get("result")}
        finally:
            db.close()
        request_id = "req-" + os.urandom(8).hex()
        params_json = json.dumps(params, ensure_ascii=False)[:10000]
        now = _now()
        from modules import approval_authority as auth
        action = {"request_id": request_id, "caller": caller, "app": app,
                  "operation": operation, "params": params, "payload_hash": digest}
        issued = auth.issue_approval(
            principal_id=caller, tool_name=APPROVAL_TOOL, workspace_root=APPROVAL_ROOT,
            action=action, ttl_seconds=APPROVAL_TTL_SECONDS,
            preview={"app": app, "operation": operation, "params": params})
        db = _db()
        try:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO actions(request_id,caller,app,operation,payload_hash,status,approval_id,created_at,updated_at,params_json)"
                " VALUES(?,?,?,?,?,'pending',?,?,?,?)",
                (request_id, caller, app, operation, digest, issued.get("approval_id"), now, now, params_json))
            db.execute("COMMIT")
        except sqlite3.IntegrityError:
            db.execute("ROLLBACK")
            row = db.execute(
                "SELECT * FROM actions WHERE caller=? AND app=? AND operation=? AND payload_hash=? AND status != 'read'",
                (caller, app, operation, digest)).fetchone()
            data = _row_dict(row)
            try:
                auth.deny_approval(approval_id=issued["approval_id"], principal_id=caller,
                                   tool_name=APPROVAL_TOOL, workspace_root=APPROVAL_ROOT,
                                   action=action, denied_by="core.dedupe", denied_role="niblit.operator",
                                   channel="operator_ui")
            except Exception:
                pass
            return {"ok": True, "duplicate": True, "request_id": data["request_id"],
                    "caller": data["caller"], "status": data["status"],
                    "approval_id": data.get("approval_id"), "result": data.get("result")}
        except Exception:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        finally:
            db.close()
    _notify_trigger("approval", {"request_id": request_id, "app": app, "operation": operation, "caller": caller})
    return {"ok": True, "duplicate": False, "request_id": request_id, "caller": caller,
            "status": "pending", "approval_id": issued.get("approval_id"),
            "expires_at": issued.get("expires_at"), "app": app, "operation": operation}


@router.get("/approvals")
def list_approvals(state: str = "pending") -> dict[str, Any]:
    db = _db()
    try:
        if state == "all":
            rows = db.execute("SELECT * FROM actions WHERE status != 'read' ORDER BY created_at DESC LIMIT 100").fetchall()
        else:
            rows = db.execute("SELECT * FROM actions WHERE status='pending' ORDER BY created_at ASC LIMIT 100").fetchall()
    finally:
        db.close()
    items = []
    for row in rows:
        data = _row_dict(row)
        try:
            data["params"] = json.loads(data.pop("params_json", "{}") or "{}")
        except ValueError:
            data["params"] = {}
        items.append(data)
    return {"ok": True, "count": len(items), "items": items}


@router.post("/approvals/{request_id}/decision")
def decide_approval(request_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    approve = bool(payload.get("approve"))
    approver = str(payload.get("approver") or "operator.riyaad")[:120]
    channel = str(payload.get("channel") or "desktop")[:30]
    if channel not in ("desktop", "phone", "operator_ui", "signed_operator"):
        channel = "operator_ui"
    with _LOCK:
        db = _db()
        try:
            row = db.execute("SELECT * FROM actions WHERE request_id=?", (request_id,)).fetchone()
            data = _row_dict(row)
            if data is None:
                raise HTTPException(status_code=404, detail={"error": "request_not_found"})
            if data["status"] != "pending":
                return {"ok": False, "error": "already_decided", "request_id": request_id,
                        "status": data["status"], "result": data.get("result")}
            return _decide_locked(db, data, approve=approve, approver=approver, channel=channel)
        finally:
            db.close()


def _decide_locked(db: sqlite3.Connection, data: dict[str, Any], *, approve: bool,
                   approver: str, channel: str) -> dict[str, Any]:
    from modules import approval_authority as auth
    try:
        params = json.loads(data.pop("params_json", "{}") or "{}")
    except ValueError:
        params = {}
    data["params"] = params
    action = _approval_action({**data, "params_json": json.dumps(params)})
    approval_id = data.get("approval_id") or ""
    now = _now()
    request_id = data["request_id"]
    if not approve:
        auth.deny_approval(approval_id=approval_id, principal_id=data["caller"],
                           tool_name=APPROVAL_TOOL, workspace_root=APPROVAL_ROOT,
                           action=action, denied_by=approver, denied_role="niblit.operator",
                           channel=channel)
        db.execute("UPDATE actions SET status='denied', decided_by=?, decided_at=?, updated_at=? WHERE request_id=?",
                   (approver, now, now, request_id))
        _notify_trigger("approval_decided", {"request_id": request_id, "decision": "denied"})
        return {"ok": True, "request_id": request_id, "status": "denied", "result": None}
    auth.approve_approval(approval_id=approval_id, principal_id=data["caller"],
                          tool_name=APPROVAL_TOOL, workspace_root=APPROVAL_ROOT,
                          action=action, approved_by=approver, approver_role="niblit.operator",
                          channel=channel)
    auth.consume_approval(approval_id=approval_id, principal_id=data["caller"],
                          tool_name=APPROVAL_TOOL, workspace_root=APPROVAL_ROOT, action=action)
    handler = WRITE_HANDLERS.get(data["app"], _write_shopify)
    try:
        result = handler(data["operation"], params)
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    status = "executed" if result.get("ok") else "failed"
    db.execute("UPDATE actions SET status=?, result_json=?, error=?, decided_by=?, decided_at=?, updated_at=? WHERE request_id=?",
               (status, json.dumps(result)[:20000], str(result.get("error") or "")[:500], approver, now, now, request_id))
    _notify_trigger("approval_decided", {"request_id": request_id, "decision": "approved", "result_status": status})
    return {"ok": bool(result.get("ok")), "request_id": request_id, "status": status, "result": result}


@router.get("/actions")
def list_actions(limit: int = 50) -> dict[str, Any]:
    limit = max(1, min(int(limit or 50), 200))
    db = _db()
    try:
        rows = db.execute("SELECT * FROM actions ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    finally:
        db.close()
    items = []
    for row in rows:
        item = _row_dict(row)
        item.pop("params_json", None)
        items.append(item)
    return {"ok": True, "count": len(items), "items": items}
