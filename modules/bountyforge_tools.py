"""Governed BountyForge capabilities for Core's external MCP surface.

BountyForge (``D:\\BountyForge\\bountyforge-0.2.0-windows``) owns the bounty
workflow: ``doctor`` diagnostics, the SQLite ledger, workspace preparation and
cleanup, the verification gate, packaging and submission. Niblit does not
re-implement any of it here: this module *invokes* the real ``bfg`` CLI through
a fixed, server-defined argv, inside a canonical path jail, and normalises the
machine-readable result.

Separation
----------
Read-only (``read_only: true``, ``side_effect_level: NONE``, no approval):

* ``bountyforge_doctor`` — ``bfg doctor --json`` (the ``bountyforge.doctor/1``
  contract: every check's ``PASS``/``WARN``/``FAIL`` status plus a summary);
* ``bountyforge_ledger_status`` — ``bfg ledger stats --json``.

Approval-required (``approval_required: true``, one-time ``approval_id``):

* ``bountyforge_workspace_clean`` — ``bfg workspace clean <id>``
  (``WORKSPACE_MUTATION``);
* ``bountyforge_package`` — ``bfg package <id> --repo <path> --json``
  (``WORKSPACE_MUTATION``);
* ``bountyforge_submit`` — ``bfg submit <id> --repo <path> --json``
  (``WORKSPACE_MUTATION``; never ``--publish``).

The caller never supplies a flag, executable or shell string. ``--publish`` and
``--check`` are not reachable from this surface at all: a submission produced
here always carries ``approvedForPush: false``, and a manifest that says
otherwise is reported as a failure rather than returned as a success.

Jail
----
``NIBLIT_BOUNTYFORGE_ROOT`` defaults to the canonical Windows tree. The ``repo``
argument must be an absolute path whose ``realpath`` stays inside that tree, and
the ``.bountyforge`` home (ledger, memory, secrets) is refused as a repository.
Identifiers are validated as identifiers, so they can never name a path.

Approvals
---------
``python -m modules.bountyforge_tools mint <tool>`` mints a short-lived one-time
id bound to one tool. It is consumed on use, expires, and is never logged. Core's
governed permission store remains the primary authorization gate; this is the
same second, explicit check the MCP desktop surface applies.
"""

from __future__ import annotations

import argparse
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from modules import desktop_commander as dc

log = logging.getLogger(__name__)

CONTRACT = "niblit.bountyforge/1"
DOCTOR_CONTRACT = "bountyforge.doctor/1"
ROOT_ENV = "NIBLIT_BOUNTYFORGE_ROOT"
APPROVALS_ENV = "NIBLIT_BOUNTYFORGE_APPROVALS"
REQUIRE_APPROVAL_ENV = "NIBLIT_BOUNTYFORGE_REQUIRE_APPROVAL_ID"
DEFAULT_ROOT = str(Path.home() / "BountyForge" / "bountyforge-0.2.0-windows")
BFG_ENTRY = ("bin", "bfg.js")
DEFAULT_APPROVAL_TTL = 600
MAX_OUTPUT_CHARS = 200_000
MAX_COMMAND_SECONDS = 900
HOME_DIR_NAME = ".bountyforge"

# Server-side actions: the caller names one of these, never a CLI command line.
# ``argv`` is fixed here; the public tool functions append only validated ids and
# a jailed repository path.
ACTIONS: Dict[str, Dict[str, Any]] = {
    "doctor": {
        "argv": ["doctor", "--json", "--no-sources", "--offline"], "read_only": True,
        "timeout_seconds": 180,
        "description": "Run metadata-only bfg doctor without external source probes.",
    },
    "ledger_stats": {
        "argv": ["ledger", "stats", "--json"], "read_only": True,
        "timeout_seconds": 120,
        "description": "Read an existing SQLite ledger using a read-only connection; never creates, WAL-enables or migrates it. Missing/outdated schemas are reported.",
    },
    "workspace_clean": {
        "argv": ["workspace", "clean"], "read_only": False,
        "timeout_seconds": 120,
        "description": "Remove one isolated BountyForge workspace and record the state.",
    },
    "package": {
        "argv": ["package"], "read_only": False,
        "timeout_seconds": 900,
        "description": "Run the verification gate and write a submission bundle (never approved for push).",
    },
    "submit": {
        "argv": ["submit"], "read_only": False,
        "timeout_seconds": 900,
        "description": "Package a submission bundle without authorising a push (approvedForPush stays false).",
    },
}

TOOL_POLICY: Dict[str, Dict[str, Any]] = {
    "bountyforge_doctor": {"read_only": True, "approval_required": False,
                           "side_effect_level": "NONE"},
    "bountyforge_ledger_status": {"read_only": True, "approval_required": False,
                                  "side_effect_level": "NONE"},
    "bountyforge_workspace_clean": {"read_only": False, "approval_required": True,
                                    "side_effect_level": "WORKSPACE_MUTATION"},
    "bountyforge_package": {"read_only": False, "approval_required": True,
                            "side_effect_level": "WORKSPACE_MUTATION"},
    "bountyforge_submit": {"read_only": False, "approval_required": True,
                           "side_effect_level": "WORKSPACE_MUTATION"},
}

APPROVAL_TOOLS = frozenset({"bountyforge_workspace_clean",
                            "bountyforge_package", "bountyforge_submit"})

# Bounty and workspace identifiers are opaque ids (``opire:abc123``), never paths.
ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,150}$")

SECRET_ENV_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY",
                      "PRIVATE_KEY", "CREDENTIAL", "CLIENT_SECRET")

_APPROVAL_LOCK = threading.Lock()


class BountyForgePolicyError(Exception):
    """A refusal with a stable machine-readable code."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail

    def as_result(self, tool: str = "", *, audit_recorded: bool = False) -> Dict[str, Any]:
        result: Dict[str, Any] = {"ok": False, "status": "refused",
                                  "reason_code": self.code, "error": self.detail}
        if tool in TOOL_POLICY:
            result.update(_policy(tool, audit_recorded=audit_recorded))
        return result


def _policy(tool: str, *, audit_recorded: bool) -> Dict[str, Any]:
    entry = TOOL_POLICY[tool]
    return {"read_only": entry["read_only"],
            "approval_required": entry["approval_required"],
            "side_effect_level": entry["side_effect_level"],
            "audit_recorded": bool(audit_recorded)}


# ── jail ─────────────────────────────────────────────────────────────────────
def _inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(str(path)),
                                   os.path.normcase(str(root))]) == os.path.normcase(str(root))
    except (OSError, ValueError):
        return False


def root() -> Path:
    """Resolve the canonical BountyForge tree, failing closed when absent."""
    raw = (os.getenv(ROOT_ENV) or "").strip() or DEFAULT_ROOT
    candidate = Path(os.path.expandvars(os.path.expanduser(raw)))
    if not candidate.is_absolute():
        raise BountyForgePolicyError("root_not_absolute",
                                     "NIBLIT_BOUNTYFORGE_ROOT must be an absolute path")
    path = Path(os.path.realpath(str(candidate)))
    if not path.is_dir():
        raise BountyForgePolicyError("root_unavailable",
                                     f"BountyForge tree not found: {path}")
    entry = path.joinpath(*BFG_ENTRY)
    if not entry.is_file():
        raise BountyForgePolicyError("entrypoint_missing", f"{entry} does not exist")
    return path


def resolve_repo(raw: Any) -> Path:
    """Return an absolute repository path inside the BountyForge tree."""
    base = root()
    text = str(raw or "").strip().strip('"')
    if not text:
        return base
    if any(mark in text for mark in ("\x00", "\r", "\n")):
        raise BountyForgePolicyError("path_invalid", "the path contains control characters")
    expanded = os.path.expandvars(os.path.expanduser(text))
    if expanded.startswith("\\\\?\\") or expanded.startswith("\\\\.\\"):
        raise BountyForgePolicyError("device_path_refused", "Windows device paths are not permitted")
    remainder = expanded[2:] if len(expanded) > 1 and expanded[1] == ":" else expanded
    if ":" in remainder:
        raise BountyForgePolicyError("path_invalid", "alternate data streams are not permitted")
    if expanded.startswith("\\\\"):
        raise BountyForgePolicyError("unc_refused", "network (UNC) paths are not permitted")
    candidate = Path(expanded)
    if not candidate.is_absolute():
        raise BountyForgePolicyError("path_not_absolute",
                                     "the repository must be an absolute path inside the BountyForge tree")
    resolved = Path(os.path.realpath(str(candidate)))
    if not _inside(resolved, base):
        raise BountyForgePolicyError("outside_jail",
                                     "the repository path must stay inside the BountyForge tree")
    home = Path(os.path.realpath(str(base / HOME_DIR_NAME)))
    if _inside(resolved, home):
        raise BountyForgePolicyError("sensitive_path",
                                     "the BountyForge home (ledger, memory) is not a repository")
    sensitive = dc._sensitive(resolved)
    if sensitive:
        raise BountyForgePolicyError(sensitive, f"{resolved.name} is denied by policy")
    if not resolved.is_dir():
        raise BountyForgePolicyError("not_a_directory", f"{resolved} is not a directory")
    return resolved


def _validate_id(value: Any, field: str) -> str:
    text = str(value or "").strip()
    if not ID_PATTERN.match(text):
        raise BountyForgePolicyError(
            "identifier_invalid",
            f"{field} must be a bounty/workspace identifier such as 'opire:abc123', not a path")
    return text


# ── approvals ───────────────────────────────────────────────────────────────
def _approvals_path() -> Path:
    configured = (os.getenv(APPROVALS_ENV) or "").strip()
    path = Path(configured) if configured else Path(dc._data_dir()) / "bountyforge_approvals.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _read_approvals(path: Path) -> List[Dict[str, Any]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
    except (OSError, ValueError):
        return []
    items = data.get("approvals") if isinstance(data, dict) else None
    return [item for item in (items or []) if isinstance(item, dict)]


def _write_approvals(path: Path, items: List[Dict[str, Any]]) -> None:
    payload = json.dumps({"contract": "niblit.bountyforge-approvals/1",
                          "approvals": items}, indent=2)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(payload, encoding="utf-8")
    os.replace(tmp, path)


def _test_approval_mode() -> bool:
    """False in production; unit tests monkeypatch this function explicitly."""
    return False


def mint_approval(tool: str, *, binding: Optional[Dict[str, Any]] = None,
                  ttl_seconds: int = DEFAULT_APPROVAL_TTL,
                  actor: str = "operator") -> Dict[str, Any]:
    """Mint a test fixture approval or delegate production issuance to Core."""
    name = str(tool or "").strip()
    if name not in APPROVAL_TOOLS:
        raise ValueError(f"{name!r} is not an approval-gated BountyForge tool")
    ttl = max(30, min(int(ttl_seconds), 3600))
    if not _test_approval_mode():
        if not isinstance(binding, dict) or not binding.get("workspace_root") or not isinstance(binding.get("action"), dict):
            raise ValueError("production approval issuance requires workspace_root and canonical action binding")
        from modules.approval_authority import issue_approval
        return issue_approval(
            principal_id=str(actor or "").strip(), tool_name=name,
            workspace_root=str(binding["workspace_root"]),
            action=binding["action"], ttl_seconds=ttl,
        )
    approval_id = "bfg-test-appr-" + secrets.token_urlsafe(24)
    entry = {"id": approval_id, "tool": name, "actor": str(actor or "test_operator"),
             "created": time.time(), "expires": time.time() + ttl}
    path = _approvals_path()
    with _APPROVAL_LOCK:
        items = [item for item in _read_approvals(path)
                 if float(item.get("expires") or 0) > time.time()]
        items.append(entry)
        _write_approvals(path, items)
    return {key: entry[key] for key in ("id", "tool", "actor", "created", "expires")}


def consume_approval(approval_id: str, tool: str,
                     binding: Optional[Dict[str, Any]] = None) -> None:
    """Consume a fixture approval or a Core-owned principal/tool/digest approval."""
    supplied = str(approval_id or "").strip()
    if not supplied:
        raise BountyForgePolicyError("approval_required", "a Core-issued one-time approval_id is required")
    if not _test_approval_mode():
        if not isinstance(binding, dict) or not binding.get("workspace_root") or not isinstance(binding.get("action"), dict):
            raise BountyForgePolicyError("approval_binding_invalid", "canonical action binding is required")
        from modules.core_tool_runtime import current_command_scope
        from modules.approval_authority import ApprovalAuthorityError, consume_approval as consume_core
        actor_id = str(current_command_scope().get("actor_id") or "").strip()
        if not actor_id:
            raise BountyForgePolicyError("approval_principal_unavailable", "Core principal context is required")
        try:
            consume_core(
                approval_id=supplied, principal_id=actor_id, tool_name=tool,
                workspace_root=str(binding["workspace_root"]), action=binding["action"],
            )
        except ApprovalAuthorityError as exc:
            raise BountyForgePolicyError(exc.code, exc.detail) from exc
        return
    path = _approvals_path()
    now = time.time()
    with _APPROVAL_LOCK:
        items = _read_approvals(path)
        keep, matched, reason = [], None, "approval_unavailable"
        for item in items:
            expires = float(item.get("expires") or 0)
            same = (len(str(item.get("id") or "")) == len(supplied)
                    and hmac.compare_digest(str(item.get("id") or ""), supplied))
            if same:
                matched = item
                if expires <= now:
                    reason = "approval_expired"
                    continue
                if str(item.get("tool") or "") != tool:
                    reason = "approval_wrong_tool"
                    keep.append(item)
                    continue
                continue
            if expires > now:
                keep.append(item)
        _write_approvals(path, keep)
    if matched is None:
        raise BountyForgePolicyError("approval_required", "no matching test approval was issued")
    if reason != "approval_unavailable":
        raise BountyForgePolicyError(reason, f"approval id cannot be used for {tool}")


def _approval_required() -> bool:
    if not _test_approval_mode():
        return True
    raw = (os.getenv(REQUIRE_APPROVAL_ENV) or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


# ── execution ───────────────────────────────────────────────────────────────
def _audit(tool: str, outcome: str, target: str = "", detail: str = "",
           actor: str = "mcp") -> bool:
    """Record the decision in Core's canonical capability/audit registry."""
    try:
        from modules import telemetry
        from modules.capability_registry import get_capability_registry
        from modules.core_tool_runtime import current_command_scope

        scope = current_command_scope()
        actor_id = str(scope.get("actor_id") or actor or "core")
        trace_id = telemetry.current_trace_id()
        trace_carrier: Dict[str, str] = {}
        telemetry.inject(trace_carrier)
        registry = get_capability_registry()
        registry.record_execution(
            tool_id=f"bountyforge.{tool}", status=outcome, trace_id=trace_id,
            workspace_id=scope.get("workspace_id") or "bountyforge",
            actor_id=actor_id, error=(detail or "")[:400] or None)
        registry.record_audit(
            "bountyforge.invoke", tool, outcome,
            json.dumps({"actor_id": actor_id, "target": target[:400],
                        "detail": detail[:400], "trace_id": trace_id,
                        "traceparent": trace_carrier.get("traceparent"),
                        "tracestate": trace_carrier.get("tracestate")},
                       sort_keys=True, ensure_ascii=True))
        return True
    except Exception as exc:
        log.warning("[bountyforge] Core audit unavailable: %s", type(exc).__name__)
        return False


def _require_audit(tool: str, target: str, detail: str) -> bool:
    """Persist a Core admission receipt before a BountyForge mutation."""
    if not _audit(tool, "admission", target, detail):
        raise BountyForgePolicyError(
            "audit_unavailable",
            "Core audit is unavailable; the requested side effect was not dispatched",
        )
    return True


def _safe_environment() -> Dict[str, str]:
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(marker in upper for marker in SECRET_ENV_MARKERS):
            continue
        env[key] = value
    return env


def _parse_json(text: str) -> Optional[Any]:
    body = (text or "").strip()
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        start = body.find("{")
        if start < 0:
            return None
        try:
            return json.loads(body[start:])
        except ValueError:
            return None


def _run(action: str, extra_argv: List[str], *, repo: Optional[Path] = None,
         timeout_seconds: Optional[int] = None) -> Dict[str, Any]:
    """Run one fixed action with the real bfg CLI, without a shell."""
    spec = ACTIONS[action]
    base = root()
    node = shutil.which("node")
    if not node:
        raise BountyForgePolicyError("executable_unavailable", "node is not on PATH")
    workdir = repo or base
    timeout = max(1, min(int(timeout_seconds or spec["timeout_seconds"]),
                         MAX_COMMAND_SECONDS))
    argv = [node, str(base.joinpath(*BFG_ENTRY)), *spec["argv"], *extra_argv]
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            argv, cwd=str(workdir), shell=False, capture_output=True,
            timeout=timeout, env=_safe_environment(), text=True, errors="replace",
        )
    except subprocess.TimeoutExpired as exc:
        return {"timeout": True, "exit_code": None, "timeout_seconds": timeout,
                "stdout": (exc.stdout or "")[:MAX_OUTPUT_CHARS]
                if isinstance(exc.stdout, str) else "",
                "stderr": (exc.stderr or "")[:MAX_OUTPUT_CHARS]
                if isinstance(exc.stderr, str) else "",
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "argv": argv, "cwd": str(workdir)}
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    return {"timeout": False, "exit_code": completed.returncode,
            "stdout": stdout[:MAX_OUTPUT_CHARS], "stderr": stderr[:MAX_OUTPUT_CHARS],
            "stdout_truncated": len(stdout) > MAX_OUTPUT_CHARS,
            "stderr_truncated": len(stderr) > MAX_OUTPUT_CHARS,
            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
            "argv": argv, "cwd": str(workdir)}


def _summarise(checks: List[Dict[str, Any]]) -> Dict[str, int]:
    def count(status: str) -> int:
        return sum(1 for check in checks if str(check.get("status") or "").upper() == status)
    return {"pass": count("PASS"), "warn": count("WARN"), "fail": count("FAIL"),
            "total": len(checks)}


def _normalise_check(check: Any) -> Dict[str, Any]:
    item = check if isinstance(check, dict) else {}
    status = str(item.get("status") or "FAIL").upper()
    return {"name": str(item.get("name") or "unknown"), "status": status,
            "detail": str(item.get("detail") or ""),
            "fail": bool(item.get("fail", status == "FAIL"))}


def _failure(tool: str, action: str, run: Dict[str, Any], *, code: str,
             detail: str, status: str = "error") -> Dict[str, Any]:
    recorded = _audit(tool, status, run.get("cwd") or "", code)
    return {"ok": False, "contract": CONTRACT, "action": action, "status": status,
            "reason_code": code, "error": detail[:400],
            **_policy(tool, audit_recorded=recorded),
            "exit_code": run.get("exit_code"),
            "duration_ms": run.get("duration_ms"),
            "stdout": run.get("stdout", ""), "stderr": run.get("stderr", "")}


def _timeout_result(tool: str, action: str, run: Dict[str, Any],
                    audit_admitted: bool = False) -> Dict[str, Any]:
    recorded = _audit(tool, "timeout", run.get("cwd") or "", action) or audit_admitted
    return {"ok": False, "contract": CONTRACT, "action": action, "status": "timeout",
            "reason_code": "command_timeout",
            "error": f"{action} exceeded {run.get('timeout_seconds')}s",
            **_policy(tool, audit_recorded=recorded),
            "timeout_seconds": run.get("timeout_seconds"),
            "duration_ms": run.get("duration_ms"),
            "stdout": run.get("stdout", ""), "stderr": run.get("stderr", "")}


# ── read-only tools ─────────────────────────────────────────────────────────
def bountyforge_doctor(include_config: bool = False) -> Dict[str, Any]:
    """Run ``bfg doctor --json`` and return the readiness contract.

    ``ok`` means the diagnostic itself ran. ``ready`` is the gate: it is true
    only when no check reported ``FAIL``. ``status`` is ``pass``/``warn``/``fail``.
    """
    tool = "bountyforge_doctor"
    try:
        base = root()
        run = _run("doctor", [])
        if run["timeout"]:
            return _timeout_result(tool, "doctor", run)
        payload = _parse_json(run["stdout"])
        if not isinstance(payload, dict) or not isinstance(payload.get("checks"), list):
            return _failure(tool, "doctor", run, code="doctor_output_invalid",
                            detail="bfg doctor did not return the bountyforge.doctor/1 contract")
        checks = [_normalise_check(check) for check in payload["checks"]]
        summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else None
        if not summary or not isinstance(summary.get("total"), int):
            summary = _summarise(checks)
        fail = int(summary.get("fail") or 0)
        warn = int(summary.get("warn") or 0)
        ready = fail == 0
        status = "fail" if fail else ("warn" if warn else "pass")
        recorded = _audit(tool, "allowed", str(base),
                          f"status={status} exit={run['exit_code']}")
        result: Dict[str, Any] = {
            "ok": True, "contract": CONTRACT, "action": "doctor", "status": status,
            "ready": ready, "doctor_contract": payload.get("contract") or DOCTOR_CONTRACT,
            "bfg_version": payload.get("version"), "checked_at": payload.get("checkedAt"),
            **_policy(tool, audit_recorded=recorded),
            "root": str(base), "exit_code": run["exit_code"],
            "duration_ms": run["duration_ms"], "summary": summary, "checks": checks,
            "diagnostic_effects": payload.get("effects") or {
                "filesystem": "read_only_metadata",
                "ledger_opened": False,
                "ledger_migrated": False,
                "plugin_modules_imported": False,
                "plugin_code_executed": False,
                "external_network_probes": {"enabled": None, "operations": []},
            },
            "blocking": [check["name"] for check in checks if check["fail"]],
        }
        if include_config:
            config = payload.get("config")
            result["config"] = config if isinstance(config, dict) else {}
        return result
    except BountyForgePolicyError as exc:
        recorded = _audit(tool, "refused", "", exc.code)
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", "", type(exc).__name__)
        return {"ok": False, "contract": CONTRACT, "action": "doctor", "status": "error",
                "reason_code": "doctor_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def bountyforge_ledger_status() -> Dict[str, Any]:
    """Read the local SQLite ledger summary (counts by source and status)."""
    tool = "bountyforge_ledger_status"
    try:
        base = root()
        run = _run("ledger_stats", [])
        if run["timeout"]:
            return _timeout_result(tool, "ledger_stats", run)
        payload = _parse_json(run["stdout"])
        stats = payload.get("ledger") if isinstance(payload, dict) else None
        if not isinstance(stats, dict):
            return _failure(tool, "ledger_stats", run, code="ledger_output_invalid",
                            detail="bfg ledger stats did not return JSON")
        recorded = _audit(tool, "allowed", str(base),
                          f"total={stats.get('total')} open={stats.get('open')}")
        return {"ok": True, "contract": CONTRACT, "action": "ledger_stats",
                "status": "success", "root": str(base),
                **_policy(tool, audit_recorded=recorded),
                "ledger": {"available": stats.get("available", True),
                           "reason_code": stats.get("reasonCode"),
                           "needs_migration": bool(stats.get("needsMigration", False)),
                           "total": stats.get("total"), "open": stats.get("open"),
                           "bySource": stats.get("bySource") or [],
                           "byStatus": stats.get("byStatus") or [],
                           "schemaVersion": stats.get("schemaVersion")},
                "exit_code": run["exit_code"], "duration_ms": run["duration_ms"]}
    except BountyForgePolicyError as exc:
        recorded = _audit(tool, "refused", "", exc.code)
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", "", type(exc).__name__)
        return {"ok": False, "contract": CONTRACT, "action": "ledger_stats",
                "status": "error", "reason_code": "ledger_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


# ── approval-gated mutations ────────────────────────────────────────────────
def bountyforge_workspace_clean(workspace_id: str, approval_id: str = "") -> Dict[str, Any]:
    """Remove one isolated BountyForge workspace (approval required)."""
    tool = "bountyforge_workspace_clean"
    audit_admitted = False
    try:
        # Validate before consuming: a malformed request must not burn the
        # operator's one-time approval.
        identifier = _validate_id(workspace_id, "workspace_id")
        audit_admitted = _require_audit(tool, identifier, "workspace clean mutation admitted")
        if _approval_required():
            consume_approval(approval_id, tool, {
                "workspace_root": str(root()),
                "action": {"workspace_id": identifier, "action": "workspace_clean"},
            })
        run = _run("workspace_clean", [identifier])
        if run["timeout"]:
            return _timeout_result(tool, "workspace_clean", run, audit_admitted)
        ok = run["exit_code"] == 0
        recorded = _audit(tool, "allowed" if ok else "error", identifier,
                          f"exit={run['exit_code']}") or audit_admitted
        return {"ok": ok, "contract": CONTRACT, "action": "workspace_clean",
                "status": "success" if ok else "error",
                "reason_code": None if ok else "workspace_clean_failed",
                **_policy(tool, audit_recorded=recorded),
                "workspace_id": identifier, "exit_code": run["exit_code"],
                "duration_ms": run["duration_ms"],
                "stdout": run["stdout"], "stderr": run["stderr"]}
    except BountyForgePolicyError as exc:
        recorded = _audit(tool, "refused", str(workspace_id), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", "", type(exc).__name__) or audit_admitted
        return {"ok": False, "contract": CONTRACT, "action": "workspace_clean",
                "status": "error", "reason_code": "workspace_clean_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def _submission_result(tool: str, action: str, run: Dict[str, Any],
                       identifier: str, repo: Path,
                       audit_admitted: bool = False) -> Dict[str, Any]:
    """Normalise ``package``/``submit --json`` and enforce the push invariant."""
    if run["timeout"]:
        return _timeout_result(tool, action, run, audit_admitted)
    payload = _parse_json(run["stdout"])
    if not isinstance(payload, dict):
        return _failure(tool, action, run, code="submission_output_invalid",
                        detail=f"bfg {action} did not return JSON")
    submission = payload.get("submission") if isinstance(payload.get("submission"), dict) else {}
    manifest = submission.get("manifest") if isinstance(submission.get("manifest"), dict) else {}
    verification = payload.get("verification") if isinstance(payload.get("verification"), dict) else {}
    verdict = payload.get("verdict") or manifest.get("gateVerdict") or verification.get("gateVerdict")
    exit_code = run["exit_code"]

    if manifest.get("approvedForPush") is True:
        # Fail closed: this surface can never approve a push, so a manifest that
        # claims otherwise is a governance fault, not a result to pass through.
        return _failure(tool, action, run, code="push_approval_leaked",
                        detail="the submission manifest claims approvedForPush=true; "
                               "the MCP surface never authorises a push")
    if exit_code == 0:
        status = "success"
    elif exit_code == 3:
        status = "no_patch"
    elif exit_code == 4:
        status = "blocked"
    else:
        status = "error"
    ok = exit_code == 0
    recorded = _audit(tool, "allowed" if ok else status, str(repo),
                      f"{identifier} verdict={verdict} exit={exit_code}") or audit_admitted
    result: Dict[str, Any] = {
        "ok": ok, "contract": CONTRACT, "action": action, "status": status,
        "reason_code": None if ok else f"{action}_{status}",
        **_policy(tool, audit_recorded=recorded),
        "bounty_id": identifier, "repo": str(repo),
        "gate_verdict": verdict, "approved_for_push": bool(manifest.get("approvedForPush")),
        "exit_code": exit_code, "duration_ms": run["duration_ms"],
        "manifest": {key: manifest.get(key) for key in
                     ("gateVerdict", "approvedForPush", "notes", "generatedAt")},
        "artifacts": {"patch": submission.get("patchPath"),
                      "pr": submission.get("prPath"),
                      "manifest": submission.get("manifestPath")},
    }
    if verification:
        result["verification"] = {
            "gateVerdict": verification.get("gateVerdict"),
            "testsPassed": verification.get("testsPassed"),
            "regressionTestPresent": verification.get("regressionTestPresent"),
            "syntaxOk": verification.get("syntaxOk"),
            "hygieneOk": verification.get("hygieneOk"),
            "warnings": verification.get("warnings") or [],
            "hygieneFindings": verification.get("hygieneFindings") or [],
        }
    if not ok:
        result["stdout"] = run["stdout"]
        result["stderr"] = run["stderr"]
    return result


def bountyforge_package(bounty_id: str, repo: str, approval_id: str = "") -> Dict[str, Any]:
    """Run the verification gate and write a submission bundle (approval required)."""
    tool = "bountyforge_package"
    audit_admitted = False
    try:
        identifier = _validate_id(bounty_id, "bounty_id")
        workdir = resolve_repo(repo)
        audit_admitted = _require_audit(
            tool, str(workdir),
            f"bounty_id={identifier}; action=package",
        )
        if _approval_required():
            consume_approval(approval_id, tool, {
                "workspace_root": str(root()),
                "action": {"bounty_id": identifier, "repo": str(workdir),
                           "action": "package"},
            })
        run = _run("package", [identifier, "--repo", str(workdir), "--json"],
                   repo=workdir)
        return _submission_result(tool, "package", run, identifier, workdir, audit_admitted)
    except BountyForgePolicyError as exc:
        recorded = _audit(tool, "refused", str(repo), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(repo), type(exc).__name__) or audit_admitted
        return {"ok": False, "contract": CONTRACT, "action": "package",
                "status": "error", "reason_code": "package_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def bountyforge_submit(bounty_id: str, repo: str, approval_id: str = "") -> Dict[str, Any]:
    """Package a submission without granting push permission (approval required).

    ``--publish`` is never added: ``approvedForPush`` stays false.
    """
    tool = "bountyforge_submit"
    audit_admitted = False
    try:
        identifier = _validate_id(bounty_id, "bounty_id")
        workdir = resolve_repo(repo)
        audit_admitted = _require_audit(
            tool, str(workdir),
            f"bounty_id={identifier}; action=submit; publish=false",
        )
        if _approval_required():
            consume_approval(approval_id, tool, {
                "workspace_root": str(root()),
                "action": {"bounty_id": identifier, "repo": str(workdir),
                           "action": "submit", "publish": False},
            })
        run = _run("submit", [identifier, "--repo", str(workdir), "--json"],
                   repo=workdir)
        return _submission_result(tool, "submit", run, identifier, workdir, audit_admitted)
    except BountyForgePolicyError as exc:
        recorded = _audit(tool, "refused", str(repo), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(repo), type(exc).__name__) or audit_admitted
        return {"ok": False, "contract": CONTRACT, "action": "submit",
                "status": "error", "reason_code": "submit_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "bountyforge_doctor": {
        "description": ("Read-only metadata diagnostics: run `bfg doctor --json --no-sources --offline` "
                        "without creating the home directory, initializing memory, opening/migrating "
                        "SQLite, executing a shell, or importing plugin modules. Network probes are "
                        "disabled in the Core MCP profile and declared in diagnostic_effects."),
        "parameters": {"type": "object", "properties": {
            "include_config": {"type": "boolean",
                               "description": "Include the redacted resolved configuration."},
        }, "required": [], "additionalProperties": False},
    },
    "bountyforge_ledger_status": {
        "description": ("Read-only: inspect an existing SQLite bounty ledger using a "
                        "read-only connection. Does not create directories, enable WAL or migrate "
                        "schema; missing or outdated schema is reported explicitly."),
        "parameters": {"type": "object", "properties": {},
                       "required": [], "additionalProperties": False},
    },
    "bountyforge_workspace_clean": {
        "description": ("Remove one isolated BountyForge workspace and record the state. "
                        "Requires a one-time operator approval_id."),
        "parameters": {"type": "object", "properties": {
            "workspace_id": {"type": "string",
                             "description": "Workspace identifier, e.g. 'opire:abc123'."},
            "approval_id": {"type": "string"},
        }, "required": ["workspace_id", "approval_id"], "additionalProperties": False},
    },
    "bountyforge_package": {
        "description": ("Run the verification gate and write a submission bundle "
                        "(patch.diff, PR_DESCRIPTION.md, manifest.json) for a bounty. "
                        "The manifest always carries approvedForPush=false. Requires a "
                        "one-time operator approval_id."),
        "parameters": {"type": "object", "properties": {
            "bounty_id": {"type": "string",
                          "description": "Bounty identifier from the ledger/cache."},
            "repo": {"type": "string",
                     "description": "Absolute repository path inside the BountyForge tree."},
            "approval_id": {"type": "string"},
        }, "required": ["bounty_id", "repo", "approval_id"], "additionalProperties": False},
    },
    "bountyforge_submit": {
        "description": ("Package a submission bundle without authorising a push "
                        "(approvedForPush stays false; --publish is not reachable from this "
                        "surface). Requires a one-time operator approval_id."),
        "parameters": {"type": "object", "properties": {
            "bounty_id": {"type": "string"},
            "repo": {"type": "string",
                     "description": "Absolute repository path inside the BountyForge tree."},
            "approval_id": {"type": "string"},
        }, "required": ["bounty_id", "repo", "approval_id"], "additionalProperties": False},
    },
}


def catalogue() -> List[Dict[str, Any]]:
    """The MCP-visible tool catalogue with explicit policy on every entry."""
    entries: List[Dict[str, Any]] = []
    for name, spec in TOOL_SCHEMAS.items():
        entries.append({"name": name, **TOOL_POLICY[name],
                        "audit_backend": "core_capability_registry",
                        "audit_required_before_mutation": name in APPROVAL_TOOLS,
                        "contract": CONTRACT, **spec})
    return entries


def status() -> Dict[str, Any]:
    try:
        base = str(root())
        error = None
    except BountyForgePolicyError as exc:
        base, error = "", exc.as_result()
    return {"contract": CONTRACT, "root": base, "error": error,
            "approval_id_required": _approval_required(),
            "tools": catalogue(),
            "actions": {name: {"argv": spec["argv"],
                               "read_only": spec["read_only"],
                               "timeout_seconds": spec["timeout_seconds"],
                               "description": spec["description"]}
                        for name, spec in ACTIONS.items()},
            "limits": {"command_seconds": MAX_COMMAND_SECONDS,
                       "output_chars": MAX_OUTPUT_CHARS},
            "invariants": {"approvedForPush": False,
                           "publish_flag_reachable": False,
                           "check_flag_reachable": False}}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint one-time approval ids for governed BountyForge mutations.")
    sub = parser.add_subparsers(dest="command", required=True)
    mint = sub.add_parser("mint", help="mint an approval id")
    mint.add_argument("tool", choices=sorted(APPROVAL_TOOLS))
    mint.add_argument("--ttl", type=int, default=DEFAULT_APPROVAL_TTL)
    mint.add_argument("--principal-id", default="")
    mint.add_argument("--workspace-root", default="")
    mint.add_argument("--action-json", default="")
    sub.add_parser("status", help="show the root, tool policy and fixed actions")
    args = parser.parse_args(argv)
    if args.command == "status":
        print(json.dumps(status(), indent=2))
        return 0
    binding = None
    if not _test_approval_mode():
        if not args.principal_id or not args.workspace_root or not args.action_json:
            parser.error("production mint requires --principal-id, --workspace-root and --action-json")
        try:
            action = json.loads(args.action_json)
        except ValueError:
            parser.error("--action-json must be valid JSON")
        if not isinstance(action, dict):
            parser.error("--action-json must contain a JSON object")
        binding = {"workspace_root": args.workspace_root, "action": action}
    entry = mint_approval(args.tool, ttl_seconds=args.ttl,
                          actor=args.principal_id or "test_operator", binding=binding)
    # The id is printed once to the operator's terminal and is never logged.
    print(json.dumps(entry, indent=2))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
