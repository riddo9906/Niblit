#!/usr/bin/env python3
"""Repeatable live hardening checklist for the Niblit stack.

Checks the managed runtime services, Core chat, approvals, one governed Buffy
gateway write with a single operator approval, an outside-jail refusal, an
empty pending approval queue, and real ``buffy.agent`` audit rows.

Prints PASS/FAIL for every check and exits non-zero if any check fails.
A short-lived Buffy token is kept in memory only. Temporary files and pending
approvals are cleaned up in a finally block.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import sys
import time
import traceback
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx

RUNTIME_PATH = ROOT / "config" / "runtime.r23.json"
CORE = "http://127.0.0.1:8801"
BUFFY_MCP = "http://127.0.0.1:8806/mcp"
DATA_DIR = Path(os.environ.get("NIBLIT_DATA_DIR") or r"D:/NiblitAIOS/r21-data")
DESKTOP_AUDIT = DATA_DIR / "desktop_commander_audit.jsonl"
REGISTRY_DB = DATA_DIR / "capability_registry.db"
PROBE_DIR = ROOT
OUTSIDE_PROBE = Path(r"C:/Windows/Temp") / f"niblit-outside-jail-probe-{secrets.token_hex(4)}.txt"

_results: list[tuple[str, bool, str]] = []


def _check(label: str, passed: bool, detail: str = "") -> bool:
    _results.append((label, bool(passed), detail))
    print(f"{'PASS' if passed else 'FAIL'} {label}: {detail}", flush=True)
    return bool(passed)


def _runtime() -> dict[str, Any]:
    return json.loads(RUNTIME_PATH.read_text(encoding="utf-8"))


def _issue_buffy_token() -> str:
    os.environ.setdefault("NIBLIT_EXTERNAL_JWT_SECRET_FILE",
                          "D:/NiblitAIOS/secrets/external-jwt.secret")
    from modules import external_identity

    issuer = str(_runtime().get("core", {}).get("env", {}).get("NIBLIT_EXTERNAL_ISSUER") or "") or None
    return external_identity.issue_token("buffy.agent", ttl_seconds=300, issuer_override=issuer)


def _json_from_response(resp: httpx.Response) -> Any:
    try:
        return resp.json()
    except Exception:
        return {"_raw": resp.text[:500]}


def _tool_result(result: Any) -> dict[str, Any]:
    structured = getattr(result, "structuredContent", None)
    if structured is None:
        structured = getattr(result, "structured_content", None)
    if isinstance(structured, dict):
        if "result" in structured and isinstance(structured["result"], dict):
            return structured["result"]
        return structured
    text = ""
    for item in getattr(result, "content", []) or []:
        text += getattr(item, "text", "") or ""
    def _unwrap(value: Any) -> dict[str, Any]:
        if isinstance(value, dict) and isinstance(value.get("result"), dict):
            return value["result"]
        return value if isinstance(value, dict) else {"value": value}

    try:
        return _unwrap(json.loads(text))
    except Exception:
        embedded = text.find("{")
        if embedded >= 0:
            try:
                return _unwrap(json.loads(text[embedded:]))
            except Exception:
                pass
        return {"raw": text[:1000], "is_error": bool(getattr(result, "isError", False))}


def _get_pending() -> tuple[bool, list[dict[str, Any]], str]:
    try:
        overview = httpx.get(f"{CORE}/control/approvals/overview", timeout=15.0, trust_env=False)
        if overview.status_code != 200:
            return False, [], f"overview HTTP {overview.status_code}"
        data = _json_from_response(overview)
        items = ((data.get("agent_tools") or {}).get("items") or [])
        listed = httpx.get(f"{CORE}/control/approvals/agent-tools", timeout=15.0, trust_env=False)
        if listed.status_code != 200:
            return False, items, f"agent-tools HTTP {listed.status_code}"
        listed_items = (_json_from_response(listed).get("items") or [])
        return True, items, f"overview={len(items)} agent-tools={len(listed_items)}"
    except Exception as exc:
        return False, [], f"{type(exc).__name__}: {exc}"


def _decide(approval_id: str, approve: bool) -> tuple[int, Any]:
    resp = httpx.post(
        f"{CORE}/control/approvals/agent-tools/{approval_id}/decision",
        json={"approve": approve},
        headers={"x-niblit-actor": "human.live_checklist"},
        timeout=20.0, trust_env=False,
    )
    return resp.status_code, _json_from_response(resp)


def _core_rows_after(baseline: int) -> list[dict[str, Any]]:
    con = sqlite3.connect(REGISTRY_DB)
    con.row_factory = sqlite3.Row
    try:
        rows = []
        for row in con.execute(
                "SELECT id, actor_id, tool_id, status FROM execution_records "
                "WHERE id > ? AND actor_id = ? ORDER BY id", (baseline, "buffy.agent")):
            rows.append(dict(row))
        return rows
    finally:
        con.close()


def _db_max_exec_id() -> int:
    if not REGISTRY_DB.exists():
        return 0
    con = sqlite3.connect(REGISTRY_DB)
    try:
        return int(con.execute("SELECT COALESCE(MAX(id), 0) FROM execution_records").fetchone()[0])
    except Exception:
        return 0
    finally:
        con.close()


async def _mcp_flow(token: str, probe_path: str, content: str) -> dict[str, Any]:
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    try:
        import httpx2 as mcp_httpx
    except Exception:
        mcp_httpx = httpx

    out: dict[str, Any] = {"approval_id": "", "outside_approval_id": ""}
    client = mcp_httpx.AsyncClient(
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"},
        timeout=mcp_httpx.Timeout(120.0, connect=10.0), follow_redirects=False,
    )
    try:
        async with streamable_http_client(BUFFY_MCP, http_client=client) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                listed = await session.list_tools()
                out["tools"] = sorted(t.name for t in listed.tools)
                out["overview"] = _tool_result(await session.call_tool("desktop_commander_get_overview", {}))
                out["write_request"] = _tool_result(await session.call_tool(
                    "desktop_write_file",
                    {"path": probe_path, "content": content, "mode": "create",
                     "workspace_id": "code", "root_id": "niblit-core"}))
                approval_id = str(out["write_request"].get("approval_id") or "")
                out["approval_id"] = approval_id
                if approval_id:
                    status, decision = await asyncio.to_thread(_decide, approval_id, True)
                    out["approve_status"] = status
                    out["approve_result"] = decision
                    out["approved_pending"] = (_get_pending()[0:2])
                    out["write_approved"] = _tool_result(await session.call_tool(
                        "desktop_write_file",
                        {"path": probe_path, "content": content, "mode": "create",
                         "approval_id": approval_id, "workspace_id": "code", "root_id": "niblit-core"}))
                out["read_back"] = _tool_result(await session.call_tool(
                    "desktop_read_file",
                    {"path": probe_path, "workspace_id": "code", "root_id": "niblit-core"}))
                outside = _tool_result(await session.call_tool(
                    "desktop_write_file",
                    {"path": str(OUTSIDE_PROBE), "content": "must not be written",
                     "mode": "create", "workspace_id": "code", "root_id": "niblit-core"}))
                out["outside"] = outside
                out["outside_approval_id"] = str(outside.get("approval_id") or "")
    finally:
        await client.aclose()
    return out


def main() -> int:
    stamp = f"{int(time.time())}-{secrets.token_hex(4)}"
    probe_path = str(PROBE_DIR / f"hardening-checklist-probe-{stamp}.txt")
    content = f"niblit live hardening checklist probe {stamp}"
    token = ""
    approval_id = ""
    outside_approval_id = ""
    probe_written = False
    desktop_before = DESKTOP_AUDIT.read_text(encoding="utf-8").splitlines() if DESKTOP_AUDIT.exists() else []
    exec_before = _db_max_exec_id()

    try:
        runtime = _runtime()

        # 1. Every managed dependency declared in runtime.r23.json is healthy.
        failures = []
        checked = []
        for dep in runtime.get("dependencies", []):
            if str(dep.get("kind")) != "managed":
                continue
            name, url = str(dep.get("name")), str(dep.get("url") or "")
            checked.append(name)
            try:
                r = httpx.get(url, timeout=20.0, trust_env=False, follow_redirects=False)
                if r.status_code >= 400:
                    failures.append(f"{name}=HTTP {r.status_code}")
            except Exception as exc:
                failures.append(f"{name}={type(exc).__name__}")
        _check("1. declared managed ports up and healthy", not failures,
               f"checked {len(checked)} managed services" + (f"; failures={failures}" if failures else ""))

        # 2. Core /chat returns a real non-empty reply.
        try:
            r = httpx.post(f"{CORE}/chat",
                           json={"text": "Reply with one short sentence confirming you are online.",
                                 "model": "niblit", "workspace_id": "chat"},
                           timeout=120.0, trust_env=False)
            body = _json_from_response(r)
            reply = str(body.get("reply") or "").strip() if isinstance(body, dict) else ""
            _check("2. Core /chat real reply", r.status_code == 200 and len(reply) >= 2,
                   f"HTTP {r.status_code}, reply_chars={len(reply)}")
        except Exception as exc:
            _check("2. Core /chat real reply", False, f"{type(exc).__name__}: {exc}")

        # 3. Approvals overview responds successfully.
        try:
            r = httpx.get(f"{CORE}/control/approvals/overview", timeout=20.0, trust_env=False)
            body = _json_from_response(r)
            ok = r.status_code == 200 and isinstance(body, dict) and "agent_tools" in body
            _check("3. approvals overview responds", ok,
                   f"HTTP {r.status_code}, agent_tools={isinstance(body, dict) and 'agent_tools' in body}")
        except Exception as exc:
            _check("3. approvals overview responds", False, f"{type(exc).__name__}: {exc}")

        # 4/5/7. Governed gateway write, outside-jail refusal and audit rows.
        try:
            token = _issue_buffy_token()
            flow = asyncio.run(_mcp_flow(token, probe_path, content))
        except Exception as exc:
            flow = {}
            _check("4. governed Buffy gateway write", False, f"{type(exc).__name__}: {exc}")
            traceback.print_exc()
        if flow:
            approval_id = flow.get("approval_id", "")
            outside_approval_id = flow.get("outside_approval_id", "")
            req = flow.get("write_request") or {}
            approved = flow.get("write_approved") or {}
            readback = flow.get("read_back") or {}
            approval_required = (req.get("status") == "approval_required"
                                 or req.get("reason_code") == "approval_required")
            approval_ok = (approval_required and bool(approval_id)
                           and flow.get("approve_status") == 200
                           and approved.get("ok") is True)
            file_ok = Path(probe_path).is_file() and Path(probe_path).read_text(encoding="utf-8") == content
            probe_written = Path(probe_path).exists()
            read_ok = str(readback.get("content") or "") == content
            _check("4. governed Buffy gateway write", approval_ok and file_ok and read_ok,
                   f"request={req.get('reason_code') or req.get('status')}, approval_id={'issued' if approval_id else 'missing'}, "
                   f"approve_http={flow.get('approve_status')}, write_ok={approved.get('ok')}, "
                   f"file_ok={file_ok}, readback_ok={read_ok}, tools={len(flow.get('tools') or [])}")
            outside = flow.get("outside") or {}
            outside_refused = (outside.get("ok") is False
                               and not Path(OUTSIDE_PROBE).exists()
                               and str(outside.get("reason_code") or outside.get("error") or "") != "")
            _check("5. outside-jail attempt refused", outside_refused,
                   f"ok={outside.get('ok')}, reason={outside.get('reason_code') or outside.get('status')}")
        else:
            _check("5. outside-jail attempt refused", False, "gateway flow did not run")

        # Cleanup before queue and audit checks.
        if probe_written or Path(probe_path).exists():
            try:
                Path(probe_path).unlink()
            except OSError:
                pass
        for pending_id, consumed in ((approval_id, bool(flow.get("write_approved", {}).get("ok"))),
                                     (outside_approval_id, False)):
            if pending_id and not consumed:
                try:
                    _decide(pending_id, False)
                except Exception:
                    pass
        if approval_id:
            pending_ok, pending_items, pending_detail = _get_pending()
            ours = [item for item in pending_items
                    if item.get("approval_id") == approval_id or item.get("id") == approval_id]
            _check("6. pending approval queue empty", pending_ok and len(pending_items) == 0 and not ours,
                   f"{pending_detail}, ours={len(ours)}")
        else:
            _check("6. pending approval queue empty", False, "no approval request was created")

        # 7. Real actor rows in desktop audit and Core registry.
        desktop_new = []
        if DESKTOP_AUDIT.exists():
            desktop_new = DESKTOP_AUDIT.read_text(encoding="utf-8").splitlines()[len(desktop_before):]
        desktop_rows = []
        for line in desktop_new:
            try:
                row = json.loads(line)
            except Exception:
                continue
            if row.get("actor") == "buffy.agent":
                desktop_rows.append(row)
        core_rows = _core_rows_after(exec_before)
        try:
            con = sqlite3.connect(REGISTRY_DB)
            audit_rows = con.execute(
                "SELECT COUNT(*) FROM audit_events WHERE id > COALESCE((SELECT MAX(id) FROM audit_events WHERE 0),0) "
                "AND detail LIKE ?", ('%"actor_id": "buffy.agent"%',)).fetchone()[0]
            con.close()
        except Exception:
            audit_rows = 0
        _check("7. buffy.agent audit rows in desktop and Core stores",
               bool(desktop_rows) and bool(core_rows),
               f"desktop_rows={len(desktop_rows)}, core_execution_rows={len(core_rows)} ({[r['tool_id'] for r in core_rows[:4]]})")
    finally:
        try:
            if Path(probe_path).exists():
                Path(probe_path).unlink()
        except OSError:
            pass
        try:
            if OUTSIDE_PROBE.exists():
                OUTSIDE_PROBE.unlink()
        except OSError:
            pass
        # Best-effort deny of any approval request left pending by a failed run.
        for pending_id in {approval_id, outside_approval_id}:
            if pending_id:
                try:
                    _decide(pending_id, False)
                except Exception:
                    pass
        token = ""

    failed = [label for label, ok, _ in _results if not ok]
    print(f"SUMMARY passed={len(_results) - len(failed)} failed={len(failed)} total={len(_results)}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
