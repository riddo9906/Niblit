"""MCP-facing desktop tools: read broadly, mutate only inside an explicit jail.

Core already has a Desktop Commander for the operator's own machine
(``modules/desktop_commander.py``). An external MCP client (GPT, Gemini,
Freebuff) must not inherit that reach: these four tools are the *narrow* MCP
surface and enforce their own rules before touching the filesystem.

Separation
----------
Read-only (no approval, ``side_effect_level: read_only``):

* ``desktop_list_dir`` — one directory level inside the jail;
* ``desktop_read_file`` — bounded UTF-8 text read inside the jail.

Approval-required (``approval_required: true``, one-time ``approval_id``):

* ``desktop_write_file`` — create/overwrite/append inside the jail
  (``side_effect_level: WORKSPACE_MUTATION``);
* ``desktop_run_bounded_command`` — one *server-defined* ``command_id``
  profile, no shell, bounded timeout/output, cwd inside the jail
  (``side_effect_level: PROCESS_EXEC``). The caller never names an
executable: ``COMMAND_PROFILES`` maps a stable id to executable + fixed argv
and the server appends only validated extra arguments.

Every result (allowed, refused, error or timeout) reports the policy that
applied — ``read_only``, ``approval_required``, ``side_effect_level``
(``NONE``/``WORKSPACE_MUTATION``/``PROCESS_EXEC``) and ``audit_recorded`` —
and every decision is appended to the Desktop Commander audit trail.

Jail
----
``NIBLIT_MCP_DESKTOP_ROOTS`` is an ``os.pathsep`` list. It defaults, on
Windows, to the Niblit repository roots and the designated user workspace
(``repositories/Niblit``, ``repositories/niblit-cloud-server``,
``repositories/niblit-lean-algos``, ``integrations/niblit-gemini-mcp``,
``workspace`` under ``D:\\NiblitAIOS``) and to the
repository root elsewhere. Every path is expanded, canonicalised with
``realpath`` and must remain inside one configured root; device paths, UNC
paths, alternate data streams and symlink/junction escapes are refused.
Sensitive names (``.env``, keys, credential stores, VCS internals) are never
read or written.

Approvals
---------
The operator mints short-lived one-time approval ids with
``python -m modules.mcp_desktop_tools mint <tool>``. The id is bound to one
tool, expires, and is deleted when consumed. Approval ids are never logged.
The governed permission store remains the primary authorization gate; this is
a second, explicit check for the external surface.
"""

from __future__ import annotations

import argparse
import datetime
import difflib
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from modules import desktop_commander as dc
from modules import ndc_live_proxy

log = logging.getLogger(__name__)

CONTRACT = "niblit.mcp-desktop/1"
ROOTS_ENV = "NIBLIT_MCP_DESKTOP_ROOTS"
APPROVALS_ENV = "NIBLIT_MCP_DESKTOP_APPROVALS"
REQUIRE_APPROVAL_ENV = "NIBLIT_MCP_DESKTOP_REQUIRE_APPROVAL_ID"
DEFAULT_APPROVAL_TTL = 600
MAX_READ_BYTES = 1_048_576
MAX_READ_CHARS = 200_000
MAX_WRITE_BYTES = 2_097_152
MAX_LIST_ENTRIES = 500
MAX_OUTPUT_CHARS = 40_000
MAX_COMMAND_SECONDS = 120
MAX_ARGV = 32
MAX_APPLY_ITEMS = 25
MAX_SEARCH_FILES = 1000
MAX_SEARCH_MATCHES = 500
MAX_SEARCH_RESULT_CHARS = 40_000
MAX_MULTI_FILES = 20
MAX_PREVIEW_CHARS = 12_000
BACKUP_ROOT_ENV = "NIBLIT_BUFFY_BACKUP_ROOT"
MAX_BACKUP_BYTES = 2_097_152
LIVE_LEASE_REQUIRED_ENV = "NIBLIT_MCP_DESKTOP_REQUIRE_LIVE_LEASE"

LIVE_LEASE_GATED_ACTIONS = frozenset(ndc_live_proxy.MUTATING_LEASE_ACTIONS) - {
    "security.emergency_stop",
}

# Server-side execution profiles: the caller passes ``command_id``, never an
# executable name. ``argv`` is fixed here; a caller may append extra arguments
# (validated below) but cannot change the program or its base arguments.
COMMAND_PROFILES: Dict[str, Dict[str, Any]] = {
    "git_status": {
        "executable": "git", "argv": ["status", "--porcelain=v1", "--branch"],
        "description": "Working-tree status for the selected cwd."},
    "git_diff": {
        "executable": "git", "argv": ["diff", "--stat"],
        "description": "Diff stat; extra argv may narrow to paths after `--`."},
    "git_log": {
        "executable": "git", "argv": ["log", "--oneline", "-n", "20"],
        "description": "The 20 most recent commits, one line each."},
    "pytest": {
        "executable": "python", "argv": ["-m", "pytest", "-q"],
        "description": "Run pytest; extra argv narrows test selection."},
    "pytest_collect": {
        "executable": "python", "argv": ["-m", "pytest", "--collect-only", "-q"],
        "description": "Collect tests without running them."},
    "python_version": {
        "executable": "python", "argv": ["--version"],
        "description": "Interpreter version."},
    "python_script": {
        "executable": "python", "argv": ["-c"], "requires_argv": True, "max_argv": 1,
        "description": "Evaluate exactly one Python expression (single argv item)."},
    "node_version": {
        "executable": "node", "argv": ["--version"],
        "description": "Node version."},
    "cargo_check": {
        "executable": "cargo", "argv": ["check"],
        "description": "Compile-check a Rust workspace without producing artifacts."},
    "go_version": {
        "executable": "go", "argv": ["version"],
        "description": "Go toolchain version."},
    "rg": {
        "executable": "rg", "argv": [], "requires_argv": True,
        "description": "ripgrep search; arguments are required."},
    "workspace_command": {
        "executable": "powershell",
        "argv": ["-NoProfile", "-NonInteractive", "-Command"],
        "requires_argv": True, "max_argv": 1, "max_argument_chars": 2000,
        "default_timeout_seconds": 60, "max_output_chars": 20000,
        "description": ("Run one terminal command in the workspace jail. "
                        "Always requires a one-time operator approval; the process "
                        "runs in the selected workspace root with no profile and no prompt.")},
}

# Arguments a profile must never receive. Each of these either executes a helper
# process, follows a symlink/junction out of the jail, disables the ignore rules
# that hide secrets and VCS internals, or writes a file whose path the profile
# cannot vet. The jails below already refuse *paths* outside the roots; this list
# closes the argument surface that reaches the same data another way.
DENIED_ARGUMENTS: Dict[str, tuple] = {
    "rg": ("--pre", "--pre-glob", "--follow", "-L", "--unrestricted",
           "--no-ignore", "--no-ignore-vcs", "--no-ignore-parent",
           "--no-ignore-dot", "--no-ignore-global", "--hidden",
           "--search-zip", "-z", "--type-add", "--ignore-file", "-f"),
    "git_diff": ("--output", "--no-index", "--ext-diff", "--textconv"),
    "git_log": ("--output",),
}

# Flags whose value is a filesystem path: the value is held to the jail.
PATH_VALUED_FLAGS: Dict[str, tuple] = {
    "pytest": ("--basetemp", "--rootdir"),
    "pytest_collect": ("--basetemp", "--rootdir"),
}

# Profiles whose non-flag arguments are filesystem operands.
OPERAND_PROFILES = frozenset({"rg", "pytest", "pytest_collect",
                              "git_status", "git_diff", "git_log"})

# The MCP-facing policy each tool reports in its catalogue and every result.
# ``W3C``-style side-effect vocabulary for the connector; Core's governed
# metadata keeps the canonical ``read_only``/``mutation`` facade values.
TOOL_POLICY: Dict[str, Dict[str, Any]] = {
    "desktop_list_dir": {"read_only": True, "approval_required": False,
                         "side_effect_level": "NONE"},
    "desktop_read_file": {"read_only": True, "approval_required": False,
                          "side_effect_level": "NONE"},
    "desktop_search_content": {"read_only": True, "approval_required": False,
                             "side_effect_level": "NONE"},
    "desktop_read_multiple_files": {"read_only": True, "approval_required": False,
                                    "side_effect_level": "NONE"},
    "desktop_file_metadata": {"read_only": True, "approval_required": False,
                              "side_effect_level": "NONE"},
    "desktop_write_file": {"read_only": False, "approval_required": True,
                           "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_edit_file": {"read_only": False, "approval_required": True,
                          "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_create_directory": {"read_only": False, "approval_required": True,
                                "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_delete_file": {"read_only": False, "approval_required": True,
                            "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_restore_backup": {"read_only": False, "approval_required": True,
                               "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_apply_changes": {"read_only": False, "approval_required": True,
                              "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_move_file": {"read_only": False, "approval_required": True,
                          "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_copy_file": {"read_only": False, "approval_required": True,
                          "side_effect_level": "WORKSPACE_MUTATION"},
    "desktop_run_bounded_command": {"read_only": False, "approval_required": True,
                                    "side_effect_level": "PROCESS_EXEC"},
    "desktop_live_control": {"read_only": False, "approval_required": True,
                             "side_effect_level": "PROCESS_EXEC"},
    "desktop_live_overlay": {"read_only": False, "approval_required": True,
                             "side_effect_level": "PROCESS_EXEC"},
}

SECRET_ENV_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY",
                      "PRIVATE_KEY", "CREDENTIAL", "CLIENT_SECRET")

_APPROVAL_LOCK = threading.Lock()


class DesktopPolicyError(Exception):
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
    """The explicit, machine-readable policy attached to a tool result."""
    entry = TOOL_POLICY[tool]
    return {"read_only": entry["read_only"],
            "approval_required": entry["approval_required"],
            "side_effect_level": entry["side_effect_level"],
            "audit_recorded": bool(audit_recorded)}


# ── jail ─────────────────────────────────────────────────────────────────────
DEFAULT_ROOT_PATHS = (
    "repositories/Niblit",
    "repositories/niblit-cloud-server",
    "repositories/niblit-lean-algos",
    "integrations/niblit-gemini-mcp",
)


def default_roots() -> List[Path]:
    if os.name == "nt":
        base = Path(os.getenv("NIBLIT_MCP_DESKTOP_BASE") or Path(__file__).resolve().parents[3])
        roots = [base / relative for relative in DEFAULT_ROOT_PATHS]
        from modules.workspace_selection import ROOTS as WORKSPACE_ROOTS
        roots.append(Path(WORKSPACE_ROOTS["niblit-workspace"]).resolve())
        return roots
    return [Path(__file__).resolve().parents[1]]


def _workspace_configuration(workspace_id: str = "", root_id: str = ""):
    from modules.workspace_selection import (
        ROOTS as WORKSPACE_ROOTS,
        WorkspaceSelectionError,
        load_workspace_settings,
        resolve_workspace_selection,
    )

    try:
        settings = load_workspace_settings()
        profile = None
        profile_id = (os.getenv("NIBLIT_MCP_CLIENT_PROFILE") or "").strip()
        if profile_id:
            from modules.mcp_profile_policy import get_profile
            profile = get_profile(profile_id)
        session_workspace = (os.getenv("NIBLIT_MCP_SESSION_WORKSPACE") or "").strip() or None
        session_root = (os.getenv("NIBLIT_MCP_SESSION_ROOT_ID") or "").strip() or None
        client_workspace = str(profile.get("default_workspace") or "") if profile else None
        if workspace_id:
            session_workspace = None
            session_root = None
            client_workspace = None
        elif session_workspace:
            client_workspace = None
            session_root = session_root or settings["workspace_roots"].get(session_workspace)
        client_root = (settings["workspace_roots"].get(client_workspace)
                       if client_workspace else None)
        selection = resolve_workspace_selection(
            settings,
            explicit_workspace_id=workspace_id or None,
            explicit_root_id=root_id or None,
            session_default_workspace=session_workspace,
            session_default_root_id=session_root,
            client_profile_default_workspace=client_workspace,
            client_profile_default_root_id=client_root,
            profile_allowed_root_ids=(profile.get("allowed_root_ids") if profile else None),
        )
    except (WorkspaceSelectionError, ValueError) as exc:
        raise DesktopPolicyError("workspace_policy_refused", str(exc)[:240]) from exc
    return settings, profile, selection, WORKSPACE_ROOTS


def _allowed_root_ids(settings: Mapping[str, Any], profile: Mapping[str, Any] | None) -> List[str]:
    allowed = set(settings["allowed_root_ids"]) & set(settings["pinned_root_ids"])
    if profile is not None:
        allowed &= set(profile.get("allowed_root_ids") or [])
    return [root_id for root_id in settings["allowed_root_ids"] if root_id in allowed]


def roots() -> List[Path]:
    settings, profile, _, workspace_roots = _workspace_configuration()
    allowed_ids = _allowed_root_ids(settings, profile)
    if not allowed_ids:
        raise DesktopPolicyError("workspace_roots_empty", "no repository roots are allowed")
    raw = (os.getenv(ROOTS_ENV) or "").strip()
    configured = [part for part in raw.split(os.pathsep) if part.strip()] if raw else []
    if configured:
        candidates = configured
    elif os.name == "nt":
        candidates = [str(workspace_roots[root_id]) for root_id in allowed_ids]
    else:
        candidates = [str(path) for path in default_roots()]
    resolved: List[Path] = []
    for item in candidates:
        path = Path(os.path.expandvars(os.path.expanduser(item))).resolve()
        if not path.exists() or not path.is_dir():
            raise DesktopPolicyError(
                "jail_root_missing", f"configured MCP desktop root does not exist: {path}")
        if os.name == "nt" or configured:
            if not any(_inside(path, Path(workspace_roots[root_id]).resolve())
                       for root_id in allowed_ids):
                raise DesktopPolicyError(
                    "jail_root_not_registered",
                    "configured MCP desktop root is not inside an allowed, pinned repository root")
        if path not in resolved:
            resolved.append(path)
    return resolved


def _inside(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([os.path.normcase(str(path)),
                                   os.path.normcase(str(root))]) == os.path.normcase(str(root))
    except (OSError, ValueError):
        return False


def resolve(raw: Any, workspace_id: str = "", root_id: str = "") -> Path:
    text = str(raw or "").strip().strip('"')
    if not text:
        raise DesktopPolicyError("path_required", "a path inside the designated workspace is required")
    if any(mark in text for mark in ("\x00", "\r", "\n")):
        raise DesktopPolicyError("path_invalid", "the path contains control characters")
    expanded = os.path.expandvars(os.path.expanduser(text))
    if expanded.startswith("\\\\?\\") or expanded.startswith("\\\\.\\"):
        raise DesktopPolicyError("device_path_refused", "Windows device paths are not permitted")
    remainder = expanded[2:] if len(expanded) > 1 and expanded[1] == ":" else expanded
    if ":" in remainder:
        raise DesktopPolicyError("path_invalid", "alternate data streams are not permitted")
    if expanded.startswith("\\\\"):
        raise DesktopPolicyError("unc_refused", "network (UNC) paths are not permitted")

    settings, profile, selection, workspace_roots = _workspace_configuration(workspace_id, root_id)
    allowed_ids = _allowed_root_ids(settings, profile)
    allowed_paths = roots()
    candidate = Path(expanded)
    if candidate.is_absolute():
        path = Path(os.path.realpath(str(candidate)))
        if not any(_inside(path, root) for root in allowed_paths):
            raise DesktopPolicyError("outside_jail", "path is outside the configured MCP desktop roots")
        matching_ids = [
            candidate_root_id for candidate_root_id in allowed_ids
            if _inside(path, Path(workspace_roots[candidate_root_id]).resolve())
        ]
        if not matching_ids:
            raise DesktopPolicyError("workspace_root_not_permitted", "path does not resolve to an allowed repository root")
        selected_root = root_id or selection["root_id"]
        if root_id and settings["workspace_roots"].get(selection["workspace_id"]) != root_id:
            raise DesktopPolicyError("workspace_root_mismatch", "explicit root does not match the selected workspace mapping")
        if selected_root not in matching_ids:
            raise DesktopPolicyError("workspace_root_mismatch", "path is outside the designated workspace root")
    else:
        selected_root = root_id or selection["root_id"]
        if root_id and settings["workspace_roots"].get(selection["workspace_id"]) != root_id:
            raise DesktopPolicyError("workspace_root_mismatch", "explicit root does not match the selected workspace mapping")
        from modules.workspace_selection import resolve_workspace_path, WorkspaceSelectionError
        try:
            path = resolve_workspace_path(selected_root, expanded, allowed_root_ids=allowed_ids)
        except WorkspaceSelectionError as exc:
            raise DesktopPolicyError(str(exc), str(exc)) from exc
        if not any(_inside(path, root) for root in allowed_paths):
            raise DesktopPolicyError("outside_jail", "relative path escapes the configured desktop root")
    sensitive = dc._sensitive(path)
    if sensitive:
        raise DesktopPolicyError(sensitive, f"{path.name} is denied by policy")
    return path


# ── approvals ───────────────────────────────────────────────────────────────
def _approvals_path() -> Path:
    configured = (os.getenv(APPROVALS_ENV) or "").strip()
    path = Path(configured) if configured else Path(dc._data_dir()) / "mcp_desktop_approvals.json"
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
    payload = json.dumps({"contract": "niblit.mcp-desktop-approvals/1",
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
    if name not in {
        "desktop_write_file",
        "desktop_edit_file",
        "desktop_create_directory",
        "desktop_delete_file",
        "desktop_restore_backup",
        "desktop_apply_changes",
        "desktop_move_file",
        "desktop_copy_file",
        "desktop_run_bounded_command",
        "desktop_live_control",
        "desktop_live_overlay",
    }:
        raise ValueError(f"{name!r} is not an approval-gated MCP desktop tool")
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
    approval_id = "mcp-test-appr-" + secrets.token_urlsafe(24)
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
        raise DesktopPolicyError("approval_required", "a Core-issued one-time approval_id is required")
    if not _test_approval_mode():
        if not isinstance(binding, dict) or not binding.get("workspace_root") or not isinstance(binding.get("action"), dict):
            raise DesktopPolicyError("approval_binding_invalid", "canonical action binding is required")
        from modules.core_tool_runtime import current_command_scope
        from modules.approval_authority import ApprovalAuthorityError, consume_approval as consume_core
        actor_id = str(current_command_scope().get("actor_id") or "").strip()
        if not actor_id:
            raise DesktopPolicyError("approval_principal_unavailable", "Core principal context is required")
        try:
            consume_core(
                approval_id=supplied, principal_id=actor_id, tool_name=tool,
                workspace_root=str(binding["workspace_root"]), action=binding["action"],
            )
        except ApprovalAuthorityError as exc:
            raise DesktopPolicyError(exc.code, exc.detail) from exc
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
        raise DesktopPolicyError("approval_required", "no matching test approval was issued")
    if reason != "approval_unavailable":
        raise DesktopPolicyError(reason, f"approval id cannot be used for {tool}")


def _approval_required() -> bool:
    if not _test_approval_mode():
        return True
    raw = (os.getenv(REQUIRE_APPROVAL_ENV) or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _issue_pending_approval(tool: str, target: Path,
                            binding: Mapping[str, Any],
                            preview: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """Mint one Core pending approval bound to this exact principal/action."""
    from modules.core_tool_runtime import current_command_scope
    from modules.approval_authority import ApprovalAuthorityError, issue_approval

    actor_id = str(current_command_scope().get("actor_id") or "").strip()
    if not actor_id:
        raise DesktopPolicyError("approval_principal_unavailable",
                                 "Core principal context is required")
    try:
        return issue_approval(
            principal_id=actor_id, tool_name=tool,
            workspace_root=str(binding["workspace_root"]),
            action=binding["action"], ttl_seconds=DEFAULT_APPROVAL_TTL,
            preview=dict(preview) if isinstance(preview, Mapping) else None,
        )
    except ApprovalAuthorityError as exc:
        raise DesktopPolicyError(exc.code, exc.detail) from exc
    except Exception as exc:
        raise DesktopPolicyError("approval_authority_unavailable",
                                 type(exc).__name__) from exc


def _approval_required_result(tool: str, target: Path,
                              issued: Mapping[str, Any],
                              *, audit_recorded: bool) -> Dict[str, Any]:
    return {
        "ok": False, "status": "approval_required", "reason_code": "approval_required",
        "error": ("operator approval required; approve this request in Niblit and "
                  "retry the same call with approval_id"),
        "approval_id": str(issued.get("approval_id") or ""),
        "action_digest": str(issued.get("action_digest") or ""),
        "approval_expires_at": issued.get("expires_at"),
        "target_path": str(target),
        **_policy(tool, audit_recorded=audit_recorded),
    }


def _request_or_consume_approval(tool: str, target: Path, approval_id: str,
                                 binding: Mapping[str, Any], *,
                                 preview: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    """Issue a pending Core approval when absent; otherwise consume it."""
    if not _approval_required():
        return None
    if not _test_approval_mode() and not str(approval_id or "").strip():
        issued = _issue_pending_approval(tool, target, binding, preview=preview)
        recorded = _audit(tool, "approval_requested", str(target),
                          f"action_digest={issued.get('action_digest', '')}")
        return _approval_required_result(tool, target, issued,
                                         audit_recorded=recorded)
    consume_approval(approval_id, tool, binding)
    return None


def _audit(tool: str, outcome: str, path: str = "", detail: str = "",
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
            tool_id=f"mcp.desktop.{tool}", status=outcome, trace_id=trace_id,
            workspace_id=scope.get("workspace_id") or "desktop",
            actor_id=actor_id, error=(detail or "")[:400] or None)
        registry.record_audit(
            "mcp.desktop.invoke", tool, outcome,
            json.dumps({"actor_id": actor_id, "path": path[:400],
                        "detail": detail[:400], "trace_id": trace_id,
                        "traceparent": trace_carrier.get("traceparent"),
                        "tracestate": trace_carrier.get("tracestate")},
                       sort_keys=True, ensure_ascii=True))
        return True
    except Exception as exc:
        log.warning("[mcp-desktop] Core audit unavailable: %s", type(exc).__name__)
        return False


def _require_audit(tool: str, target: str, detail: str) -> bool:
    """Persist an admission receipt before any mutation or process execution."""
    if not _audit(tool, "admission", target, detail):
        raise DesktopPolicyError(
            "audit_unavailable",
            "Core audit is unavailable; the requested side effect was not dispatched",
        )
    return True


def _escaping_path(value: Any, workdir: Path) -> Optional[Path]:
    """Return the resolved path when an argument could name something outside.

    Relative names without a ``..`` segment stay inside ``workdir``, which
    :func:`resolve` already vetted, so they need no further check.
    """
    text = str(value or "").strip()
    if not text or text in {"-", "--"}:
        return None
    if any(mark in text for mark in ("\x00", "\r", "\n")):
        raise DesktopPolicyError("argument_invalid",
                                 "arguments may not contain control characters")
    expanded = os.path.expandvars(os.path.expanduser(text))
    candidate = Path(expanded)
    if candidate.is_absolute():
        target = candidate
    elif ".." in candidate.parts:
        target = workdir / candidate
    else:
        return None
    resolved = Path(os.path.realpath(str(target)))
    if any(_inside(resolved, root) for root in roots()):
        return None
    return resolved


# Server-side deny patterns for the one free-text profile (workspace_command).
# These are a safety floor, not a substitute for the operator's yes: every
# command is bound to an exact one-time approval digest before it runs.
_WORKSPACE_COMMAND_DENY = (
    r"\bremove-item\b", r"\bdel\s+/", r"\berase\s+/", r"\brmdir\s+/s\b",
    r"\brm\s+-[a-z]*[rf]", r"\bformat(?:\.com)?\b", r"\bshutdown\b",
    r"\brestart-computer\b", r"\bstop-computer\b",
    r"\breg\s+(?:delete|add|import)\b", r"\bbcdedit\b", r"\bcipher\s+/w\b",
    r"\btakeown\b", r"\bicacls\b", r"\bnet\s+(?:user|localgroup|stop)\b",
    r"\bsc\s+(?:delete|stop|config)\b", r"\btaskkill\b", r"\bstop-process\b",
    r"\bgit\s+(?:reset|clean|checkout|push|stash)\b",
    r"\b(?:invoke-expression|iex)\b", r"\bdownloadstring\b", r"\bdownloadfile\b",
    r"\b(?:invoke-webrequest|invoke-restmethod|start-bitstransfer|curl|wget)\b",
    r"\bset-executionpolicy\b", r"\bnew-localuser\b", r"\badd-localgroupmember\b",
    r"\bdiskpart\b", r"\bschtasks\b",
    r"\b(?:new|stop|restart|start|set|remove)-service\b",
    r"\bset-itemproperty\b", r"\bremove-itemproperty\b",
    r"(?:^|[\s'\"=/\\])\.env\b", r"\bsecrets[\\/]", r"\bcredential",
    r"\bapi[_-]?key\b", r"\bid_rsa\b", r"\.pem\b", r"\.key\b",
    r"\bpassword\b", r"\bpasswd\b", r"\btoken\b",
    r"gguf-api-key", r"consent\.secret", r"jwt\.secret", r"niblit-env",
)
_WORKSPACE_COMMAND_DENY_RE = tuple(re.compile(pattern, re.IGNORECASE)
                                   for pattern in _WORKSPACE_COMMAND_DENY)
_WINDOWS_ABS_PATH_RE = re.compile(r"(?<![\w])([A-Za-z]:[\\/][^\s'\"|;&<>]*)")


def _validate_workspace_command(args: List[str], workdir: Path) -> None:
    """Vet the single command string of the workspace_command profile."""
    if len(args) != 1:
        raise DesktopPolicyError("argument_invalid",
                                 "workspace_command takes exactly one command string")
    text = str(args[0] or "")
    if not text.strip() or len(text) > 2000:
        raise DesktopPolicyError("argument_invalid",
                                 "the command must be 1 to 2000 characters")
    if any(mark in text for mark in ("\x00", "\r", "\n")):
        raise DesktopPolicyError("argument_invalid",
                                 "the command may not contain control characters")
    for pattern in _WORKSPACE_COMMAND_DENY_RE:
        match = pattern.search(text)
        if match:
            raise DesktopPolicyError(
                "command_denied",
                f"the command contains a denied operation or secret path: {match.group(0).strip()[:40]}")
    if re.search(r"(^|[\\/\s'\"])\.\.([\\/\s'\"]|$)", text):
        raise DesktopPolicyError("command_outside_jail",
                                 "the command may not traverse outside the workspace")
    if re.search(r"\\\\[A-Za-z0-9_.-]+\\", text):
        raise DesktopPolicyError("command_outside_jail",
                                 "UNC paths are not permitted")
    allowed_roots = roots()
    for match in _WINDOWS_ABS_PATH_RE.finditer(text):
        candidate = match.group(1).rstrip(".,;)")
        try:
            path = Path(os.path.realpath(candidate))
        except OSError:
            raise DesktopPolicyError("command_outside_jail",
                                     "an absolute path in the command is invalid") from None
        if not any(_inside(path, root) for root in allowed_roots):
            raise DesktopPolicyError("command_outside_jail",
                                     "an absolute path in the command is outside the jail")


def _validate_arguments(name: str, args: List[str], workdir: Path) -> None:
    """Refuse arguments that could escape the jail or run a helper program."""
    if name == "workspace_command":
        _validate_workspace_command(args, workdir)
        return
    denied = DENIED_ARGUMENTS.get(name, ())
    path_flags = PATH_VALUED_FLAGS.get(name, ())
    operands = name in OPERAND_PROFILES
    for item in args:
        flag, separator, value = item.partition("=")
        if flag.startswith("-") and flag in denied:
            raise DesktopPolicyError(
                "argument_denied",
                f"{flag} is not accepted for {name}: it can escape the jail or run a helper")
        if separator and flag in path_flags:
            if _escaping_path(value, workdir) is not None:
                raise DesktopPolicyError("argument_outside_jail",
                                         f"{flag} points outside the MCP desktop roots")
            continue
        if flag.startswith("-"):
            continue
        if operands and _escaping_path(item, workdir) is not None:
            raise DesktopPolicyError(
                "argument_outside_jail",
                "an argument operand resolves outside the MCP desktop roots")


# ── read-only tools ─────────────────────────────────────────────────────────
def desktop_list_dir(path: str, limit: int = 200, *,
                     workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    try:
        target = resolve(path, workspace_id, root_id)
        if not target.is_dir():
            raise DesktopPolicyError("not_a_directory", f"{target} is not a directory")
        settings, _, _, _ = _workspace_configuration(workspace_id, root_id)
        cap = max(1, min(int(limit or 200), MAX_LIST_ENTRIES,
                         settings["limits"]["max_directory_entries"]))
        entries = []
        with os.scandir(target) as iterator:
            for entry in iterator:
                if len(entries) >= cap:
                    break
                item = {"name": entry.name,
                        "type": "directory" if entry.is_dir() else "file",
                        "sensitive": bool(dc._sensitive(Path(entry.path)))}
                try:
                    stat = entry.stat()
                    item["size"] = stat.st_size
                    item["modified"] = stat.st_mtime
                except OSError:
                    item["size"] = None
                entries.append(item)
        entries.sort(key=lambda item: (item["type"] != "directory", item["name"].lower()))
        recorded = _audit("desktop_list_dir", "allowed", str(target))
        return {"ok": True, "contract": CONTRACT,
                **_policy("desktop_list_dir", audit_recorded=recorded),
                "path": str(target), "entries": entries,
                "truncated": len(entries) >= cap,
                "jail_roots": [str(root) for root in roots()]}
    except DesktopPolicyError as exc:
        recorded = _audit("desktop_list_dir", "refused", str(path), exc.code)
        return exc.as_result("desktop_list_dir", audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit("desktop_list_dir", "error", str(path), str(exc))
        return {"ok": False, "status": "error", "reason_code": "list_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy("desktop_list_dir", audit_recorded=recorded)}


def desktop_read_file(path: str, max_bytes: int = 262_144, *,
                      workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    try:
        target = resolve(path, workspace_id, root_id)
        if not target.is_file():
            raise DesktopPolicyError("not_a_file", f"{target} is not a regular file")
        settings, _, _, _ = _workspace_configuration(workspace_id, root_id)
        limits = settings["limits"]
        cap = max(1, min(int(max_bytes or 262_144), MAX_READ_BYTES,
                         limits["max_read_bytes"]))
        with open(target, "rb") as handle:
            raw = handle.read(cap + 1)
        truncated = len(raw) > cap
        raw = raw[:cap]
        if b"\x00" in raw:
            raise DesktopPolicyError("binary_refused", "binary files are not returned by this tool")
        text = raw.decode("utf-8", "replace")
        lines = text.splitlines(keepends=True)
        line_truncated = len(lines) > limits["max_read_lines"]
        if line_truncated:
            text = "".join(lines[:limits["max_read_lines"]])
        char_truncated = len(text) > MAX_READ_CHARS
        recorded = _audit("desktop_read_file", "allowed", str(target))
        return {"ok": True, "contract": CONTRACT,
                **_policy("desktop_read_file", audit_recorded=recorded),
                "path": str(target), "content": text[:MAX_READ_CHARS],
                "bytes": len(raw), "line_count": min(len(lines), limits["max_read_lines"]),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "truncated": truncated or line_truncated or char_truncated}
    except DesktopPolicyError as exc:
        recorded = _audit("desktop_read_file", "refused", str(path), exc.code)
        return exc.as_result("desktop_read_file", audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit("desktop_read_file", "error", str(path), str(exc))
        return {"ok": False, "status": "error", "reason_code": "read_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy("desktop_read_file", audit_recorded=recorded)}


# ── change previews ──────────────────────────────────────────────────────────
def _unified_diff(old_text: str, new_text: str, path_label: str) -> str:
    produced = "\n".join(difflib.unified_diff(
        str(old_text or "").splitlines(), str(new_text or "").splitlines(),
        fromfile=f"a/{path_label}", tofile=f"b/{path_label}", lineterm=""))
    return produced or "(no line changes)"


def _preview_text(summary: str, diff: str = "") -> Dict[str, Any]:
    diff_text = str(diff or "")
    truncated = len(diff_text) > MAX_PREVIEW_CHARS
    if truncated:
        diff_text = diff_text[:MAX_PREVIEW_CHARS] + "\n... (preview truncated)"
    return {"summary": str(summary)[:400], "diff": diff_text, "truncated": truncated}


def _read_text_for_preview(target: Path) -> str:
    try:
        with open(target, "rb") as handle:
            raw = handle.read(MAX_WRITE_BYTES)
    except OSError:
        return ""
    if b"\x00" in raw:
        return "(binary file)"
    return raw.decode("utf-8", "replace")


# ── backups ──────────────────────────────────────────────────────────────────
def backup_root() -> Path:
    configured = (os.getenv(BACKUP_ROOT_ENV) or "").strip()
    if configured:
        path = Path(os.path.expandvars(os.path.expanduser(configured)))
    elif os.name == "nt":
        path = Path(__file__).resolve().parents[3] / "runtime-state" / "buffy-backups"
    else:
        path = Path(__file__).resolve().parents[1] / "runtime-state" / "buffy-backups"
    return Path(os.path.realpath(str(path)))


def _atomic_write_bytes(target: Path, data: bytes, *, prefix: str = ".mcp-write-") -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=prefix, dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    finally:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass


def _backup_existing_file(target: Path, *, tool: str,
                          workspace_root: str) -> Optional[Dict[str, Any]]:
    if not target.is_file():
        return None
    data = target.read_bytes()
    if len(data) > MAX_BACKUP_BYTES:
        raise DesktopPolicyError(
            "file_too_large_to_backup",
            f"existing file exceeds {MAX_BACKUP_BYTES} bytes; refusing to change it without a backup")
    now = datetime.datetime.now(datetime.timezone.utc)
    date_dir = backup_root() / now.strftime("%Y%m%d")
    date_dir.mkdir(parents=True, exist_ok=True)
    backup_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)
    backup_path = date_dir / f"{backup_id}.bak"
    _atomic_write_bytes(backup_path, data, prefix=".buffy-backup-")
    digest = hashlib.sha256(data).hexdigest()
    manifest = {
        "contract": "niblit.buffy-backup/1",
        "backup_id": backup_id,
        "original_path": str(target),
        "sha256": digest,
        "bytes": len(data),
        "created_at": time.time(),
        "tool": tool,
        "workspace_root": workspace_root,
    }
    manifest_path = date_dir / f"{backup_id}.json"
    _atomic_write_bytes(
        manifest_path,
        json.dumps(manifest, indent=2, sort_keys=True).encode("utf-8"),
        prefix=".buffy-manifest-")
    return {"backup_id": backup_id, "backup_path": str(backup_path),
            "sha256": digest, "bytes": len(data)}


def _load_backup(backup_id: Any) -> Dict[str, Any]:
    identifier = str(backup_id or "").strip()
    allowed = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
    if (len(identifier) < 4 or len(identifier) > 80
            or any(ch not in allowed for ch in identifier)):
        raise DesktopPolicyError("backup_id_invalid",
                                 "backup_id must be a recorded Buffy backup identifier")
    root = backup_root()
    if not root.is_dir():
        raise DesktopPolicyError("backup_not_found", "no Buffy backup folder exists yet")
    manifest_path = None
    for date_dir in sorted(root.iterdir()):
        if date_dir.is_dir():
            candidate = date_dir / f"{identifier}.json"
            if candidate.is_file():
                manifest_path = candidate
                break
    if manifest_path is None:
        raise DesktopPolicyError("backup_not_found", f"backup {identifier!r} does not exist")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise DesktopPolicyError("backup_manifest_invalid",
                                 "backup manifest is unreadable") from exc
    if not isinstance(manifest, dict) or manifest.get("backup_id") != identifier:
        raise DesktopPolicyError("backup_manifest_invalid",
                                 "backup manifest does not match the requested id")
    backup_path = manifest_path.with_suffix(".bak")
    if not backup_path.is_file() or not _inside(
            Path(os.path.realpath(str(backup_path))), root):
        raise DesktopPolicyError("backup_not_found", "backup data file is missing")
    data = backup_path.read_bytes()
    if hashlib.sha256(data).hexdigest() != str(manifest.get("sha256") or ""):
        raise DesktopPolicyError("backup_checksum_mismatch",
                                 "backup data does not match its manifest")
    manifest["_backup_path"] = str(backup_path)
    manifest["_data"] = data
    return manifest


# ── read-only helper tools ───────────────────────────────────────────────────
def desktop_file_metadata(path: str, *, workspace_id: str = "",
                          root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_file_metadata"
    try:
        target = resolve(path, workspace_id, root_id)
        if not target.exists():
            raise DesktopPolicyError("not_found", f"{target} does not exist")
        stat = target.stat()
        kind = "directory" if target.is_dir() else ("file" if target.is_file() else "other")
        digest = None
        digest_note = None
        if kind == "file":
            if stat.st_size <= MAX_READ_BYTES:
                digest = hashlib.sha256(target.read_bytes()).hexdigest()
            else:
                digest_note = "file_too_large_for_sha256"
        recorded = _audit(tool, "allowed", str(target))
        result: Dict[str, Any] = {
            "ok": True, "contract": CONTRACT,
            **_policy(tool, audit_recorded=recorded),
            "path": str(target), "kind": kind, "size": stat.st_size,
            "modified": stat.st_mtime, "created": stat.st_ctime,
            "sha256": digest,
        }
        if digest_note:
            result["sha256_note"] = digest_note
        return result
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code)
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc))
        return {"ok": False, "status": "error", "reason_code": "metadata_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def desktop_read_multiple_files(paths: List[str], max_bytes_per_file: int = 65_536, *,
                                workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_read_multiple_files"
    try:
        items = [str(item) for item in (paths or [])]
        if not items:
            raise DesktopPolicyError("paths_required", "paths must contain at least one path")
        if len(items) > MAX_MULTI_FILES:
            raise DesktopPolicyError("too_many_files",
                                     f"at most {MAX_MULTI_FILES} files per call")
        settings, _, _, _ = _workspace_configuration(workspace_id, root_id)
        cap = max(1, min(int(max_bytes_per_file or 65_536), MAX_READ_BYTES,
                         settings["limits"]["max_read_bytes"]))
        resolved: List[Path] = []
        for raw in items:
            target = resolve(raw, workspace_id, root_id)
            if not target.is_file():
                raise DesktopPolicyError("not_a_file", f"{target} is not a regular file")
            resolved.append(target)
        files: List[Dict[str, Any]] = []
        for target in resolved:
            with open(target, "rb") as handle:
                raw = handle.read(cap + 1)
            truncated = len(raw) > cap
            raw = raw[:cap]
            if b"\x00" in raw:
                raise DesktopPolicyError("binary_refused",
                                         f"{target} is binary and is not returned")
            text = raw.decode("utf-8", "replace")
            char_truncated = len(text) > MAX_READ_CHARS
            files.append({"path": str(target), "content": text[:MAX_READ_CHARS],
                          "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest(),
                          "truncated": truncated or char_truncated})
        recorded = _audit(tool, "allowed", str(resolved[0]), f"files={len(files)}")
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "files": files, "count": len(files),
                "jail_roots": [str(root) for root in roots()]}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", "", exc.code)
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", "", str(exc))
        return {"ok": False, "status": "error", "reason_code": "read_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def desktop_search_content(path: str, query: str, *, max_files: int = 200,
                           max_matches: int = 100, max_result_chars: int = 20_000,
                           case_sensitive: bool = False,
                           workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_search_content"
    try:
        needle = str(query if query is not None else "")
        if not needle.strip():
            raise DesktopPolicyError("query_required", "query must not be empty")
        if len(needle) > 500:
            raise DesktopPolicyError("query_too_long", "query must be at most 500 characters")
        target = resolve(path, workspace_id, root_id)
        if not target.exists():
            raise DesktopPolicyError("not_found", f"{target} does not exist")
        allowed_roots = roots()
        files_cap = max(1, min(int(max_files or 200), MAX_SEARCH_FILES))
        matches_cap = max(1, min(int(max_matches or 100), MAX_SEARCH_MATCHES))
        chars_cap = max(1, min(int(max_result_chars or 20_000), MAX_SEARCH_RESULT_CHARS))
        needle_cmp = needle if case_sensitive else needle.casefold()

        def _candidates():
            if target.is_file():
                yield target
                return
            for dirpath, dirnames, filenames in os.walk(target, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames
                                     if not dc._sensitive(Path(dirpath) / d))
                for filename in sorted(filenames):
                    yield Path(dirpath) / filename

        matches: List[Dict[str, Any]] = []
        files_scanned = 0
        used_chars = 0
        truncated = False
        for candidate in _candidates():
            if files_scanned >= files_cap:
                truncated = True
                break
            try:
                resolved_candidate = Path(os.path.realpath(str(candidate)))
                if not any(_inside(resolved_candidate, root) for root in allowed_roots):
                    continue
                if dc._sensitive(resolved_candidate):
                    continue
                if not resolved_candidate.is_file():
                    continue
                if resolved_candidate.stat().st_size > MAX_READ_BYTES:
                    continue
                raw = resolved_candidate.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw:
                continue
            files_scanned += 1
            text = raw.decode("utf-8", "replace")
            for line_number, line in enumerate(text.splitlines(), start=1):
                haystack = line if case_sensitive else line.casefold()
                if needle_cmp not in haystack:
                    continue
                snippet = line.strip()[:240]
                cost = len(str(resolved_candidate)) + len(snippet) + 32
                if len(matches) >= matches_cap or used_chars + cost > chars_cap:
                    truncated = True
                    break
                matches.append({"path": str(resolved_candidate), "line": line_number,
                                "text": snippet})
                used_chars += cost
            if truncated:
                break
        recorded = _audit(
            tool, "allowed", str(target),
            f"files_scanned={files_scanned}; matches={len(matches)}; truncated={truncated}")
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "path": str(target), "query": needle, "matches": matches,
                "match_count": len(matches), "files_scanned": files_scanned,
                "truncated": truncated,
                "limits": {"max_files": files_cap, "max_matches": matches_cap,
                           "max_result_chars": chars_cap}}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code)
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc))
        return {"ok": False, "status": "error", "reason_code": "search_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


# ── approval-gated mutations ────────────────────────────────────────────────
def _require_clean_existing_target(target: Path, workspace_id: str = "", root_id: str = "") -> None:
    settings, _, selection, _ = _workspace_configuration(workspace_id, root_id)
    if not settings.get("dirty_tree_preservation", True):
        raise DesktopPolicyError("dirty_tree_policy_disabled", "dirty-tree preservation cannot be disabled")
    workspace_root = Path(selection["root_path"]).resolve()
    if not _inside(target, workspace_root):
        raise DesktopPolicyError("outside_jail", "target is outside the designated workspace")
    git_marker = workspace_root / ".git"
    if not git_marker.exists():
        raise DesktopPolicyError(
            "dirty_tree_unverifiable",
            "existing files in a workspace without Git metadata cannot be overwritten safely",
        )
    relative = target.relative_to(workspace_root).as_posix()
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all",
             "--ignored=matching", "--", relative],
            cwd=str(workspace_root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5,
            shell=False, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DesktopPolicyError(
            "dirty_tree_status_unavailable",
            "Core could not verify the existing target's Git state",
        ) from exc
    if result.returncode != 0:
        raise DesktopPolicyError(
            "dirty_tree_status_unavailable",
            "Core could not verify the existing target's Git state",
        )
    if (result.stdout or "").strip():
        raise DesktopPolicyError(
            "dirty_tree_target_refused",
            "existing target is dirty, untracked or ignored; preserve it and choose a new path",
        )


def desktop_write_file(path: str, content: str, *, mode: str = "create",
                       approval_id: str = "", create_dirs: bool = False,
                       workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    audit_admitted = False
    try:
        target = resolve(path, workspace_id, root_id)
        payload = str(content if content is not None else "").encode("utf-8")
        if len(payload) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"content exceeds {MAX_WRITE_BYTES} bytes")
        if mode not in {"create", "overwrite", "append"}:
            raise DesktopPolicyError("invalid_mode", "mode must be create, overwrite or append")
        if target.exists() and mode in {"overwrite", "append"}:
            _require_clean_existing_target(target, workspace_id, root_id)
        if mode == "create" and target.exists():
            raise DesktopPolicyError("already_exists", f"{target} already exists")
        if target.is_dir():
            raise DesktopPolicyError("is_directory", f"{target} is a directory")
        if not create_dirs and not target.parent.is_dir():
            raise DesktopPolicyError("parent_missing", f"{target.parent} does not exist")
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        workspace_root = str(Path(selection["root_path"]).resolve())
        new_text = payload.decode("utf-8", "replace")
        if mode == "create":
            preview = _preview_text(
                f"New file: {target} ({len(payload)} bytes)",
                _unified_diff("", new_text, str(target)))
        elif mode == "overwrite":
            preview = _preview_text(
                f"Overwrite: {target} ({target.stat().st_size if target.exists() else 0} -> {len(payload)} bytes)",
                _unified_diff(_read_text_for_preview(target), new_text, str(target)))
        else:
            existing_text = _read_text_for_preview(target) if target.exists() else ""
            preview = _preview_text(
                f"Append: {target} (+{len(payload)} bytes)",
                _unified_diff(existing_text, existing_text + new_text, str(target)))
        approval_binding = {
            "workspace_root": workspace_root,
            "action": {
                "target_path": str(target), "mode": mode,
                "content_sha256": hashlib.sha256(payload).hexdigest(),
                "create_dirs": bool(create_dirs),
            },
        }
        pending = _request_or_consume_approval(
            "desktop_write_file", target, approval_id, approval_binding, preview=preview)
        if pending is not None:
            return pending
        audit_admitted = _require_audit(
            "desktop_write_file", str(target),
            f"mode={mode}; content_sha256={hashlib.sha256(payload).hexdigest()}",
        )
        backup = (_backup_existing_file(target, tool="desktop_write_file",
                                        workspace_root=workspace_root)
                  if target.exists() else None)
        if create_dirs:
            target.parent.mkdir(parents=True, exist_ok=True)
        if mode == "append":
            with open(target, "ab") as handle:
                handle.write(payload)
        else:
            _atomic_write_bytes(target, payload, prefix=".mcp-write-")
        backup_path = backup["backup_path"] if backup else None
        recorded = _audit("desktop_write_file", "allowed", str(target),
                          f"{mode}; backup_path={backup_path or ''}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy("desktop_write_file", audit_recorded=recorded),
                "path": str(target), "bytes": len(payload), "mode": mode,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "backup_id": backup["backup_id"] if backup else None,
                "backup_path": backup_path}
    except DesktopPolicyError as exc:
        recorded = _audit("desktop_write_file", "refused", str(path), exc.code) or audit_admitted
        return exc.as_result("desktop_write_file", audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit("desktop_write_file", "error", str(path), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "write_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy("desktop_write_file", audit_recorded=recorded)}


def desktop_edit_file(path: str, old_string: str, new_string: str, *,
                      replace_all: bool = False, approval_id: str = "",
                      workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_edit_file"
    audit_admitted = False
    try:
        target = resolve(path, workspace_id, root_id)
        if not target.is_file():
            raise DesktopPolicyError("not_a_file", f"{target} is not a regular file")
        old_text = str(old_string if old_string is not None else "")
        new_text = str(new_string if new_string is not None else "")
        if not old_text:
            raise DesktopPolicyError("edit_string_required", "old_string must not be empty")
        old_bytes = old_text.encode("utf-8")
        new_bytes = new_text.encode("utf-8")
        if len(old_bytes) > MAX_WRITE_BYTES or len(new_bytes) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"edit strings exceed {MAX_WRITE_BYTES} bytes")
        raw = target.read_bytes()
        if len(raw) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"file exceeds {MAX_WRITE_BYTES} bytes")
        if b"\x00" in raw:
            raise DesktopPolicyError("binary_refused", "binary files are not edited by this tool")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise DesktopPolicyError("not_utf8", "file is not valid UTF-8") from exc
        occurrences = text.count(old_text)
        if occurrences == 0:
            raise DesktopPolicyError("edit_target_not_found",
                                     "old_string was not found in the target file")
        if occurrences > 1 and not replace_all:
            raise DesktopPolicyError(
                "edit_target_ambiguous",
                "old_string occurs more than once; pass replace_all or more context")
        updated = (text.replace(old_text, new_text) if replace_all
                   else text.replace(old_text, new_text, 1))
        payload = updated.encode("utf-8")
        if len(payload) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"result exceeds {MAX_WRITE_BYTES} bytes")
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        workspace_root = str(Path(selection["root_path"]).resolve())
        preview = _preview_text(f"Edit: {target}",
                                _unified_diff(text, updated, str(target)))
        approval_binding = {
            "workspace_root": workspace_root,
            "action": {
                "target_path": str(target),
                "old_string_sha256": hashlib.sha256(old_bytes).hexdigest(),
                "new_string_sha256": hashlib.sha256(new_bytes).hexdigest(),
                "replace_all": bool(replace_all),
                "result_sha256": hashlib.sha256(payload).hexdigest(),
            },
        }
        pending = _request_or_consume_approval(tool, target, approval_id,
                                               approval_binding, preview=preview)
        if pending is not None:
            return pending
        audit_admitted = _require_audit(
            tool, str(target),
            f"old_sha256={approval_binding['action']['old_string_sha256']}; "
            f"new_sha256={approval_binding['action']['new_string_sha256']}",
        )
        backup = _backup_existing_file(target, tool=tool, workspace_root=workspace_root)
        _atomic_write_bytes(target, payload, prefix=".mcp-edit-")
        backup_path = backup["backup_path"] if backup else None
        recorded = _audit(tool, "allowed", str(target),
                          f"replacements={occurrences if replace_all else 1}; "
                          f"backup_path={backup_path or ''}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "path": str(target), "bytes": len(payload),
                "replacements": occurrences if replace_all else 1,
                "sha256": hashlib.sha256(payload).hexdigest(),
                "backup_id": backup["backup_id"] if backup else None,
                "backup_path": backup_path}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "edit_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def desktop_create_directory(path: str, *, approval_id: str = "",
                             workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_create_directory"
    audit_admitted = False
    try:
        target = resolve(path, workspace_id, root_id)
        for root in roots():
            if target == root:
                raise DesktopPolicyError("protected_root", "the jail root cannot be replaced")
        if target.exists():
            if target.is_dir():
                raise DesktopPolicyError("already_exists", f"{target} already exists")
            raise DesktopPolicyError("not_a_directory",
                                     f"{target} exists and is not a directory")
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        approval_binding = {
            "workspace_root": str(Path(selection["root_path"]).resolve()),
            "action": {"target_path": str(target), "operation": "create_directory"},
        }
        pending = _request_or_consume_approval(tool, target, approval_id, approval_binding)
        if pending is not None:
            return pending
        audit_admitted = _require_audit(tool, str(target), "operation=create_directory")
        target.mkdir(parents=True, exist_ok=False)
        recorded = _audit(tool, "allowed", str(target), "create_directory") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "path": str(target), "created": True}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "create_directory_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def desktop_delete_file(path: str, *, approval_id: str = "",
                        workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_delete_file"
    audit_admitted = False
    try:
        target = resolve(path, workspace_id, root_id)
        for root in roots():
            if target == root or _inside(root, target):
                raise DesktopPolicyError("protected_root",
                                         "the jail root and its parents cannot be deleted")
        if not target.exists():
            raise DesktopPolicyError("not_found", f"{target} does not exist")
        if target.is_dir():
            if any(True for _ in os.scandir(target)):
                raise DesktopPolicyError("directory_not_empty",
                                         "only an empty directory can be deleted")
            kind = "empty_directory"
        elif target.is_file():
            kind = "file"
        else:
            raise DesktopPolicyError("unsupported_file_type",
                                     f"{target} is not a regular file or directory")
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        workspace_root = str(Path(selection["root_path"]).resolve())
        if kind == "empty_directory":
            preview = _preview_text(f"Delete empty directory: {target}")
        else:
            preview = _preview_text(
                f"Delete file: {target} ({target.stat().st_size} bytes)",
                _unified_diff(_read_text_for_preview(target), "", str(target)))
        approval_binding = {
            "workspace_root": workspace_root,
            "action": {"target_path": str(target), "operation": "delete", "kind": kind},
        }
        pending = _request_or_consume_approval(tool, target, approval_id,
                                               approval_binding, preview=preview)
        if pending is not None:
            return pending
        audit_admitted = _require_audit(tool, str(target), f"operation=delete; kind={kind}")
        backup = (_backup_existing_file(target, tool=tool, workspace_root=workspace_root)
                  if kind == "file" else None)
        if kind == "empty_directory":
            target.rmdir()
        else:
            target.unlink()
        backup_path = backup["backup_path"] if backup else None
        recorded = _audit(tool, "allowed", str(target),
                          f"delete:{kind}; backup_path={backup_path or ''}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "path": str(target), "deleted": True, "kind": kind,
                "backup_id": backup["backup_id"] if backup else None,
                "backup_path": backup_path}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "delete_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def desktop_restore_backup(backup_id: str, *, approval_id: str = "",
                           workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_restore_backup"
    audit_admitted = False
    try:
        manifest = _load_backup(backup_id)
        original_path = str(manifest.get("original_path") or "")
        target = resolve(original_path, workspace_id, root_id)
        if target.exists() and target.is_dir():
            raise DesktopPolicyError("target_is_directory", f"{target} is a directory")
        if not target.parent.is_dir():
            raise DesktopPolicyError("parent_missing", f"{target.parent} does not exist")
        data = manifest["_data"]
        backup_path_text = str(manifest["_backup_path"])
        backup_sha = str(manifest.get("sha256") or "")
        current_text = _read_text_for_preview(target) if target.exists() else ""
        old_text = data[:MAX_WRITE_BYTES].decode("utf-8", "replace")
        summary = (f"Restore backup {manifest['backup_id']} to {target} "
                   f"({len(data)} bytes, sha256 {backup_sha[:12]})")
        preview = _preview_text(summary, _unified_diff(current_text, old_text, str(target)))
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        workspace_root = str(Path(selection["root_path"]).resolve())
        approval_binding = {
            "workspace_root": workspace_root,
            "action": {"target_path": str(target), "operation": "restore_backup",
                       "backup_id": manifest["backup_id"], "backup_sha256": backup_sha},
        }
        pending = _request_or_consume_approval(tool, target, approval_id,
                                               approval_binding, preview=preview)
        if pending is not None:
            return pending
        audit_admitted = _require_audit(
            tool, str(target),
            f"operation=restore_backup; backup_id={manifest['backup_id']}; "
            f"backup_path={backup_path_text}; backup_sha256={backup_sha}")
        previous = _backup_existing_file(target, tool=tool, workspace_root=workspace_root)
        _atomic_write_bytes(target, data, prefix=".mcp-restore-")
        previous_path = previous["backup_path"] if previous else None
        recorded = _audit(
            tool, "allowed", str(target),
            f"restored_from={backup_path_text}; backup_path={previous_path or ''}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "backup_id": manifest["backup_id"], "backup_path": backup_path_text,
                "restored_to": str(target), "bytes": len(data), "sha256": backup_sha,
                "previous_backup_id": previous["backup_id"] if previous else None,
                "previous_backup_path": previous_path}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(backup_id), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(backup_id), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "restore_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def _apply_item_plan(item: Any, index: int, workspace_id: str,
                     root_id: str) -> Dict[str, Any]:
    if not isinstance(item, Mapping):
        raise DesktopPolicyError("change_item_invalid",
                                 f"change item {index} must be an object")
    action = str(item.get("action") or
                 ("edit" if "old_string" in item else "write")).strip().lower()
    if action not in {"write", "edit"}:
        raise DesktopPolicyError("change_action_invalid",
                                 f"change item {index} action must be write or edit")
    target = resolve(item.get("path"), workspace_id, root_id)
    existed = target.exists()
    if target.is_dir():
        raise DesktopPolicyError("is_directory", f"{target} is a directory")
    original_bytes: Optional[bytes] = None
    original_text = ""
    decoded = ""
    if existed:
        original_bytes = target.read_bytes()
        if len(original_bytes) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"{target} exceeds {MAX_WRITE_BYTES} bytes")
        if b"\x00" in original_bytes:
            raise DesktopPolicyError("binary_refused",
                                     f"{target} is binary and is not edited by this tool")
        original_text = original_bytes.decode("utf-8", "replace")
    plan: Dict[str, Any] = {"index": index, "action": action, "target": target,
                            "existed": existed, "original_bytes": original_bytes}
    if action == "write":
        content = item.get("content")
        payload = str(content if content is not None else "").encode("utf-8")
        if len(payload) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"content exceeds {MAX_WRITE_BYTES} bytes")
        mode = str(item.get("mode") or "create").strip().lower()
        if mode not in {"create", "overwrite", "append"}:
            raise DesktopPolicyError("invalid_mode", "mode must be create, overwrite or append")
        create_dirs = bool(item.get("create_dirs"))
        if existed and mode == "create":
            raise DesktopPolicyError("already_exists", f"{target} already exists")
        if existed and mode in {"overwrite", "append"}:
            _require_clean_existing_target(target, workspace_id, root_id)
        if not create_dirs and not target.parent.is_dir():
            raise DesktopPolicyError("parent_missing", f"{target.parent} does not exist")
        result_bytes = ((original_bytes or b"") + payload) if mode == "append" else payload
        if len(result_bytes) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("write_too_large",
                                     f"result exceeds {MAX_WRITE_BYTES} bytes")
        content_sha = hashlib.sha256(payload).hexdigest()
        result_sha = hashlib.sha256(result_bytes).hexdigest()
        plan.update({
            "mode": mode, "create_dirs": create_dirs, "result_bytes": result_bytes,
            "result_sha256": result_sha,
            "binding": {"action": "write", "target_path": str(target), "mode": mode,
                        "content_sha256": content_sha, "create_dirs": create_dirs,
                        "result_sha256": result_sha},
        })
        new_text = ((original_text + payload.decode("utf-8", "replace"))
                    if mode == "append" else payload.decode("utf-8", "replace"))
        label = "New file" if not existed else ("Append" if mode == "append" else "Overwrite")
        plan["preview"] = _preview_text(
            f"{label}: {target} ({len(result_bytes)} bytes)",
            _unified_diff(original_text if existed else "", new_text, str(target)))
        return plan
    if not existed:
        raise DesktopPolicyError("not_a_file", f"{target} does not exist")
    old_text = str(item.get("old_string") if item.get("old_string") is not None else "")
    new_text = str(item.get("new_string") if item.get("new_string") is not None else "")
    if not old_text:
        raise DesktopPolicyError("edit_string_required", "old_string must not be empty")
    if (len(old_text.encode("utf-8")) > MAX_WRITE_BYTES
            or len(new_text.encode("utf-8")) > MAX_WRITE_BYTES):
        raise DesktopPolicyError("write_too_large",
                                 f"edit strings exceed {MAX_WRITE_BYTES} bytes")
    try:
        decoded = original_bytes.decode("utf-8") if original_bytes is not None else ""
    except UnicodeDecodeError as exc:
        raise DesktopPolicyError("not_utf8", "file is not valid UTF-8") from exc
    replace_all = bool(item.get("replace_all"))
    occurrences = decoded.count(old_text)
    if occurrences == 0:
        raise DesktopPolicyError("edit_target_not_found",
                                 "old_string was not found in the target file")
    if occurrences > 1 and not replace_all:
        raise DesktopPolicyError(
            "edit_target_ambiguous",
            "old_string occurs more than once; pass replace_all or more context")
    updated = (decoded.replace(old_text, new_text) if replace_all
               else decoded.replace(old_text, new_text, 1))
    result_bytes = updated.encode("utf-8")
    if len(result_bytes) > MAX_WRITE_BYTES:
        raise DesktopPolicyError("write_too_large",
                                 f"result exceeds {MAX_WRITE_BYTES} bytes")
    result_sha = hashlib.sha256(result_bytes).hexdigest()
    plan.update({
        "result_bytes": result_bytes, "result_sha256": result_sha,
        "binding": {"action": "edit", "target_path": str(target),
                    "old_string_sha256": hashlib.sha256(old_text.encode("utf-8")).hexdigest(),
                    "new_string_sha256": hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
                    "replace_all": replace_all, "result_sha256": result_sha},
    })
    plan["preview"] = _preview_text(f"Edit: {target}",
                                    _unified_diff(decoded, updated, str(target)))
    return plan


def desktop_apply_changes(changes: List[Mapping[str, Any]], *, approval_id: str = "",
                          workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    tool = "desktop_apply_changes"
    audit_admitted = False
    failed_path = ""
    try:
        if not isinstance(changes, list) or not changes:
            raise DesktopPolicyError("changes_required", "changes must be a non-empty list")
        if len(changes) > MAX_APPLY_ITEMS:
            raise DesktopPolicyError("too_many_changes",
                                     f"at most {MAX_APPLY_ITEMS} changes per call")
        plans: List[Dict[str, Any]] = []
        seen_targets = set()
        for index, item in enumerate(changes):
            try:
                plan = _apply_item_plan(item, index, workspace_id, root_id)
                target_key = os.path.normcase(str(plan["target"]))
                if target_key in seen_targets:
                    raise DesktopPolicyError(
                        "duplicate_target",
                        f"target appears more than once: {plan['target']}")
            except DesktopPolicyError as exc:
                if isinstance(item, Mapping):
                    failed_path = str(item.get("path") or "")
                exc.failed_item_index = index
                raise
            seen_targets.add(target_key)
            plans.append(plan)
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        workspace_root = str(Path(selection["root_path"]).resolve())
        binding_items = [plan["binding"] for plan in plans]
        approval_binding = {
            "workspace_root": workspace_root,
            "action": {"operation": "apply_changes", "count": len(plans),
                       "items": binding_items},
        }
        summary = f"Apply {len(plans)} file change(s): " + ", ".join(
            f"{plan['action']} {plan['target']}" for plan in plans)
        diff_parts = [
            f"### Item {plan['index'] + 1}: {plan['action']} {plan['target']}\n"
            f"{plan['preview']['diff']}" for plan in plans
        ]
        preview = _preview_text(summary, "\n\n".join(diff_parts))
        pending = _request_or_consume_approval(
            tool, plans[0]["target"], approval_id, approval_binding, preview=preview)
        if pending is not None:
            return pending
        items_sha = hashlib.sha256(
            json.dumps(binding_items, sort_keys=True, separators=(",", ":"))
            .encode("utf-8")).hexdigest()
        audit_admitted = _require_audit(
            tool, str(plans[0]["target"]),
            f"operation=apply_changes; count={len(plans)}; items_sha256={items_sha}")
        backups: List[Dict[str, Any]] = []
        for plan in plans:
            backup = _backup_existing_file(plan["target"], tool=tool,
                                           workspace_root=workspace_root)
            plan["backup"] = backup
            if backup:
                backups.append({"index": plan["index"], "path": str(plan["target"]),
                                "backup_id": backup["backup_id"],
                                "backup_path": backup["backup_path"]})
        applied: List[Dict[str, Any]] = []
        current_index = 0
        try:
            for plan in plans:
                current_index = plan["index"]
                target = plan["target"]
                if plan["action"] == "write" and plan.get("create_dirs"):
                    target.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write_bytes(target, plan["result_bytes"], prefix=".mcp-apply-")
                backup = plan.get("backup")
                applied.append({
                    "path": str(target), "action": plan["action"],
                    "bytes": len(plan["result_bytes"]),
                    "sha256": plan["result_sha256"],
                    "backup_id": backup["backup_id"] if backup else None,
                    "backup_path": backup["backup_path"] if backup else None,
                })
        except OSError as exc:
            for rollback_plan in plans:
                if rollback_plan["index"] > current_index:
                    break
                target = rollback_plan["target"]
                try:
                    if rollback_plan["existed"] and rollback_plan.get("original_bytes") is not None:
                        _atomic_write_bytes(target, rollback_plan["original_bytes"],
                                            prefix=".mcp-apply-rollback-")
                    elif not rollback_plan["existed"] and target.is_file():
                        target.unlink()
                except OSError:
                    pass
            recorded = _audit(
                tool, "error", str(plans[current_index]["target"]),
                f"item={current_index}; apply_failed={type(exc).__name__}") or audit_admitted
            return {"ok": False, "status": "error", "reason_code": "apply_failed",
                    "failed_item_index": current_index,
                    "failed_item_path": str(plans[current_index]["target"]),
                    "error": (f"item {current_index} ({plans[current_index]['target']}): "
                              f"{type(exc).__name__}: {exc}")[:300],
                    **_policy(tool, audit_recorded=recorded)}
        backup_paths = [item["backup_path"] for item in backups]
        recorded = _audit(
            tool, "allowed", str(plans[0]["target"]),
            f"operation=apply_changes; count={len(plans)}; "
            f"backup_paths={','.join(backup_paths)}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "applied": applied, "count": len(applied),
                "backup_paths": backup_paths}
    except DesktopPolicyError as exc:
        index = getattr(exc, "failed_item_index", None)
        detail = (f"item={index}; " if index is not None else "") + exc.code
        recorded = _audit(tool, "refused", failed_path, detail) or audit_admitted
        result = exc.as_result(tool, audit_recorded=recorded)
        if index is not None:
            result["failed_item_index"] = index
            result["failed_item_path"] = failed_path
            result["error"] = f"item {index} ({failed_path}): {exc.detail}"
        return result
    except OSError as exc:
        recorded = _audit(tool, "error", failed_path, str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "apply_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def _transfer_file(tool: str, path: str, destination: str, *, overwrite: bool,
                   create_dirs: bool, approval_id: str, workspace_id: str,
                   root_id: str, move: bool) -> Dict[str, Any]:
    audit_admitted = False
    try:
        source = resolve(path, workspace_id, root_id)
        if not source.is_file():
            raise DesktopPolicyError("not_a_file", f"{source} is not a regular file")
        target = resolve(destination, workspace_id, root_id)
        if target == source:
            raise DesktopPolicyError("same_path", "source and destination are the same path")
        if target.exists():
            if target.is_dir():
                raise DesktopPolicyError("target_is_directory", f"{target} is a directory")
            if not overwrite:
                raise DesktopPolicyError(
                    "target_exists",
                    "destination already exists; pass overwrite=true to replace it (the target is backed up)")
        if not create_dirs and not target.parent.is_dir():
            raise DesktopPolicyError("parent_missing", f"{target.parent} does not exist")
        data = source.read_bytes()
        if len(data) > MAX_WRITE_BYTES:
            raise DesktopPolicyError("file_too_large",
                                     f"source exceeds {MAX_WRITE_BYTES} bytes")
        source_sha = hashlib.sha256(data).hexdigest()
        target_sha = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else ""
        source_text = data.decode("utf-8", "replace")
        current_target_text = _read_text_for_preview(target) if target.is_file() else ""
        verb = "Move" if move else "Copy"
        summary = (f"{verb} file: {source} -> {target}"
                   + (" (overwrite existing target)" if target.exists() else ""))
        preview = _preview_text(
            summary,
            _unified_diff(current_target_text, source_text, str(target)) if target.is_file() else "")
        _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
        workspace_root = str(Path(selection["root_path"]).resolve())
        approval_binding = {
            "workspace_root": workspace_root,
            "action": {"operation": "move" if move else "copy",
                       "source_path": str(source), "target_path": str(target),
                       "overwrite": bool(overwrite), "create_dirs": bool(create_dirs),
                       "source_sha256": source_sha, "target_sha256": target_sha},
        }
        pending = _request_or_consume_approval(tool, source, approval_id,
                                               approval_binding, preview=preview)
        if pending is not None:
            return pending
        audit_admitted = _require_audit(
            tool, str(source),
            f"operation={'move' if move else 'copy'}; target={target}; "
            f"source_sha256={source_sha}")
        target_backup = (_backup_existing_file(target, tool=tool, workspace_root=workspace_root)
                         if target.is_file() else None)
        source_backup = (_backup_existing_file(source, tool=tool, workspace_root=workspace_root)
                         if move else None)
        if create_dirs:
            target.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_bytes(target, data, prefix=".mcp-transfer-")
        if move:
            source.unlink()
        backup_paths = [item["backup_path"] for item in (target_backup, source_backup) if item]
        recorded = _audit(
            tool, "allowed", str(source),
            f"operation={'move' if move else 'copy'}; target={target}; "
            f"backup_paths={','.join(backup_paths)}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "source_path": str(source), "target_path": str(target),
                "moved": bool(move), "copied": not move,
                "bytes": len(data), "sha256": source_sha,
                "backup_id": target_backup["backup_id"] if target_backup else None,
                "backup_path": target_backup["backup_path"] if target_backup else None,
                "source_backup_id": source_backup["backup_id"] if source_backup else None,
                "source_backup_path": source_backup["backup_path"] if source_backup else None}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "transfer_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def desktop_move_file(path: str, destination: str, *, overwrite: bool = False,
                      create_dirs: bool = False, approval_id: str = "",
                      workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    return _transfer_file("desktop_move_file", path, destination, overwrite=overwrite,
                          create_dirs=create_dirs, approval_id=approval_id,
                          workspace_id=workspace_id, root_id=root_id, move=True)


def desktop_copy_file(path: str, destination: str, *, overwrite: bool = False,
                      create_dirs: bool = False, approval_id: str = "",
                      workspace_id: str = "", root_id: str = "") -> Dict[str, Any]:
    return _transfer_file("desktop_copy_file", path, destination, overwrite=overwrite,
                          create_dirs=create_dirs, approval_id=approval_id,
                          workspace_id=workspace_id, root_id=root_id, move=False)


def _safe_environment() -> Dict[str, str]:
    env = {}
    for key, value in os.environ.items():
        upper = key.upper()
        if any(marker in upper for marker in SECRET_ENV_MARKERS):
            continue
        env[key] = value
    return env


def desktop_run_bounded_command(command_id: str, argv: Optional[List[str]] = None, *,
                                cwd: str = "", timeout_seconds: Optional[int] = None,
                                approval_id: str = "", workspace_id: str = "",
                                root_id: str = "") -> Dict[str, Any]:
    """Run one server-defined command profile; the caller never names the program."""
    started = time.perf_counter()
    tool = "desktop_run_bounded_command"
    audit_admitted = False
    try:
        if not workspace_id:
            # Governed calls carry the Core-selected workspace in the command
            # scope. Honour it so the cwd matches the approval card and PDP.
            from modules.core_tool_runtime import current_command_scope
            workspace_id = str(current_command_scope().get("workspace_id") or "").strip()
        settings, _, default_selection, _ = _workspace_configuration(workspace_id, root_id)
        limits = settings["limits"]
        name = str(command_id or "").strip()
        profile = COMMAND_PROFILES.get(name)
        if profile is None:
            raise DesktopPolicyError(
                "command_profile_unknown",
                f"{name!r} is not one of the {len(COMMAND_PROFILES)} MCP command profiles")
        args = [str(item) for item in (argv or [])]
        limit = min(int(profile.get("max_argv") or MAX_ARGV), MAX_ARGV,
                    limits["max_command_args"])
        if len(args) > limit:
            raise DesktopPolicyError("too_many_arguments", f"at most {limit} arguments")
        if profile.get("requires_argv") and not args:
            raise DesktopPolicyError("arguments_required",
                                     f"{name} requires at least one argument")
        for item in args:
            if "\x00" in item or "\n" in item or "\r" in item:
                raise DesktopPolicyError("argument_invalid", "arguments may not contain control characters")
        max_arg_chars = int(profile.get("max_argument_chars") or 0)
        if max_arg_chars and any(len(item) > max_arg_chars for item in args):
            raise DesktopPolicyError("argument_too_long",
                                     f"an argument exceeds {max_arg_chars} characters")
        if cwd:
            workdir = resolve(cwd, workspace_id, root_id)
        else:
            workdir = Path(default_selection["root_path"]).resolve()
            if not any(_inside(workdir, allowed_root) for allowed_root in roots()):
                raise DesktopPolicyError("workspace_root_not_permitted", "selected workspace root is outside the active desktop jail")
        if not workdir.is_dir():
            raise DesktopPolicyError("not_a_directory", f"{workdir} is not a directory")
        # The cwd jail is not enough on its own: operands, path-valued flags and
        # helper-executing flags are vetted before the profile is launched.
        _validate_arguments(name, args, workdir)
        requested_timeout = (int(timeout_seconds) if timeout_seconds is not None
                             else int(profile.get("default_timeout_seconds") or 30))
        timeout = max(1, min(requested_timeout, MAX_COMMAND_SECONDS,
                             limits["max_command_timeout_seconds"]))
        executable_name = str(profile["executable"])
        executable = shutil.which(executable_name)
        if not executable:
            raise DesktopPolicyError("executable_unavailable",
                                     f"{executable_name} is not on PATH")
        full_argv = [*profile["argv"], *args]
        output_cap = min(int(profile.get("max_output_chars") or MAX_OUTPUT_CHARS),
                         MAX_OUTPUT_CHARS, limits["max_command_output_chars"])
        approval_binding = {
            "workspace_root": str(Path(default_selection["root_path"]).resolve()),
            "action": {
                "command_id": name, "argv": full_argv,
                "cwd": str(workdir), "timeout_seconds": timeout,
            },
        }
        if _approval_required():
            # Core's Layer 8 PDP consumes the approval for governed calls and
            # passes its id in the command scope. A direct MCP call supplies
            # approval_id itself and is consumed here. Never double-consume.
            from modules.core_tool_runtime import current_command_scope
            scope_approval = str(current_command_scope().get("approval_id") or "").strip()
            if not scope_approval:
                consume_approval(approval_id, tool, approval_binding)
        audit_admitted = _require_audit(
            tool, str(workdir),
            f"command_id={name}; argv_sha256={hashlib.sha256(json.dumps(full_argv, separators=(',', ':')).encode('utf-8')).hexdigest()}",
        )
        try:
            completed = subprocess.run(
                [executable, *full_argv], cwd=str(workdir), shell=False,
                capture_output=True, timeout=timeout, env=_safe_environment(),
                text=True, errors="replace",
            )
        except subprocess.TimeoutExpired as exc:
            recorded = _audit(tool, "timeout", str(workdir), name) or audit_admitted
            return {"ok": False, "status": "timeout", "reason_code": "command_timeout",
                    "error": f"{name} exceeded {timeout}s",
                    "command_id": name, "timeout_seconds": timeout,
                    "stdout": (exc.stdout or "")[:output_cap] if isinstance(exc.stdout, str) else "",
                    **_policy(tool, audit_recorded=recorded)}
        duration = round((time.perf_counter() - started) * 1000, 1)
        stdout = completed.stdout or ""
        stderr = completed.stderr or ""
        recorded = _audit(tool, "allowed", str(workdir),
                          f"{name} exit={completed.returncode}") or audit_admitted
        return {"ok": True, "contract": CONTRACT,
                **_policy(tool, audit_recorded=recorded),
                "command_id": name, "executable": executable_name,
                "argv": full_argv, "cwd": str(workdir), "exit_code": completed.returncode,
                "stdout": stdout[:output_cap], "stderr": stderr[:output_cap],
                "stdout_truncated": len(stdout) > output_cap,
                "stderr_truncated": len(stderr) > output_cap,
                "duration_ms": duration, "timeout_seconds": timeout}
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", str(cwd), exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)
    except OSError as exc:
        recorded = _audit(tool, "error", str(cwd), str(exc)) or audit_admitted
        return {"ok": False, "status": "error", "reason_code": "command_failed",
                "error": f"{type(exc).__name__}: {exc}"[:300],
                **_policy(tool, audit_recorded=recorded)}


def command_approval_display(arguments: Dict[str, Any], *,
                             workspace_id: str = "chat",
                             root_id: str = "") -> Dict[str, Any]:
    """Describe the exact command a pending run_bounded_command approval would run.

    Used by the approval card so the operator sees the full command, the working
    folder and the timeout that the one-time approval binds.
    """
    arguments = arguments if isinstance(arguments, dict) else {}
    name = str(arguments.get("command_id") or "").strip()
    profile = COMMAND_PROFILES.get(name)
    argv = [str(item) for item in (arguments.get("argv") or [])]
    try:
        settings, _, default_selection, _ = _workspace_configuration(workspace_id, root_id)
    except Exception:
        settings = {"limits": {}}
        default_selection = {"root_path": str(Path.cwd())}
    limits = settings.get("limits", {}) or {}
    try:
        if arguments.get("cwd"):
            workdir = resolve(str(arguments["cwd"]), workspace_id, root_id)
        else:
            workdir = Path(default_selection["root_path"]).resolve()
    except Exception:
        workdir = Path(str(default_selection.get("root_path") or "")).resolve()
    if profile is None:
        return {"command_id": name, "command": " ".join([name, *argv]).strip(),
                "cwd": str(workdir), "timeout_seconds": 0}
    line = [str(profile["executable"]), *profile["argv"], *argv]
    command = (subprocess.list2cmdline(line) if os.name == "nt" else " ".join(line))
    requested = arguments.get("timeout_seconds")
    try:
        requested = int(requested) if requested is not None else int(profile.get("default_timeout_seconds") or 30)
    except (TypeError, ValueError):
        requested = int(profile.get("default_timeout_seconds") or 30)
    cap = min(MAX_COMMAND_SECONDS, int(limits.get("max_command_timeout_seconds") or MAX_COMMAND_SECONDS))
    return {"command_id": name, "command": command, "cwd": str(workdir),
            "timeout_seconds": max(1, min(requested, cap))}


def _live_lease_required() -> bool:
    raw = os.environ.get(LIVE_LEASE_REQUIRED_ENV, "1").strip().lower()
    return raw not in {"0", "false", "no", "off"}


def _enforce_live_control_lease(
    tool: str,
    action: str,
    *,
    lease_id: Optional[str],
    holder_id: Optional[str],
    session_label: Optional[str],
) -> Optional[Dict[str, Any]]:
    label = (session_label or "").strip()
    if not label:
        raise DesktopPolicyError("session_label_required", f"session_label is required for '{tool}'")
    if not _live_lease_required():
        return {"session_label": label, "lease_id": lease_id or "bypassed_by_env"}
    lease_state = getattr(ndc_live_proxy, "CONTROL_LEASE", None)
    if lease_state is None:
        raise DesktopPolicyError("lease_state_unavailable", "Control lease state is not initialized")
    try:
        active = lease_state.require_holder_for_action(
            action,
            lease_id=lease_id,
            holder_id=holder_id,
            session_label=label,
        )
    except Exception as exc:
        code = "lease_conflict" if getattr(exc, "status_code", 423) == 409 else "lease_required"
        if getattr(exc, "status_code", 423) == 400:
            code = "session_label_required"
        raise DesktopPolicyError(code, str(getattr(exc, "detail", exc))) from exc
    return active


def desktop_live_control(
    action: str,
    params: Optional[Dict[str, Any]] = None,
    *,
    lease_id: Optional[str] = None,
    holder_id: Optional[str] = None,
    session_label: Optional[str] = None,
    approval_id: Optional[str] = None,
    workspace_id: str = "",
    root_id: str = "",
) -> Dict[str, Any]:
    """Dispatch a lease-gated live desktop action with session_label and audit logging."""
    tool = "desktop_live_control"
    _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
    target_scope = str(selection.get("root_path") or "ndc-live")
    audit_admitted = False
    try:
        audit_admitted = _require_audit(
            tool, target_scope, f"admitted:{action}",
        )
        if _approval_required():
            consume_approval(approval_id, tool, {
                "workspace_root": target_scope,
                "action": {
                    "action": action,
                    "session_label": (session_label or "").strip(),
                },
            })
        if action in {"security.emergency_stop", "security.clear_emergency"} or action not in LIVE_LEASE_GATED_ACTIONS:
            raise DesktopPolicyError("action_not_permitted", f"Action '{action}' is not permitted on live control tool")
        lease_info = _enforce_live_control_lease(
            tool, action, lease_id=lease_id, holder_id=holder_id, session_label=session_label,
        )
        invoke_fn = getattr(ndc_live_proxy, "invoke_ndc_action", None)
        if callable(invoke_fn):
            upstream = invoke_fn(action, params or {})
        else:
            upstream = {"status": "ok", "action": action, "params": params or {}}
        recorded = _audit(tool, "allowed", target_scope, f"{action}:{session_label}") or audit_admitted
        return {
            "ok": True,
            "status": "ok",
            "action": action,
            "session_label": (session_label or "").strip(),
            "lease_id": lease_info.get("lease_id") if isinstance(lease_info, dict) else lease_id,
            "result": upstream,
            **_policy(tool, audit_recorded=recorded),
        }
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", target_scope, exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)


def desktop_live_overlay(
    operation: str = "set_border",
    overlay: Optional[Dict[str, Any]] = None,
    *,
    lease_id: Optional[str] = None,
    holder_id: Optional[str] = None,
    session_label: Optional[str] = None,
    approval_id: Optional[str] = None,
    workspace_id: str = "",
    root_id: str = "",
) -> Dict[str, Any]:
    """Mutate or inspect normalized live desktop overlay state under a control lease."""
    tool = "desktop_live_overlay"
    _, _, selection, _ = _workspace_configuration(workspace_id, root_id)
    target_scope = str(selection.get("root_path") or "ndc-live")
    audit_admitted = False
    try:
        audit_admitted = _require_audit(
            tool, target_scope, f"admitted:{operation}",
        )
        op = (operation or "").strip().lower()
        if op not in {"get", "set_border", "clear"}:
            raise DesktopPolicyError("invalid_overlay_operation", f"Unsupported overlay operation '{operation}'")
        if op == "get":
            getter = getattr(ndc_live_proxy, "get_overlay_state", None)
            state = getter() if callable(getter) else ndc_live_proxy.normalize_overlay_state({})
            recorded = _audit(tool, "allowed", target_scope, f"get:{session_label or 'read_only'}") or audit_admitted
            return {
                "ok": True,
                "status": "ok",
                "operation": "get",
                "overlay_state": state,
                **_policy(tool, audit_recorded=recorded),
            }
        if _approval_required():
            consume_approval(approval_id, tool, {
                "workspace_root": target_scope,
                "action": {
                    "operation": op,
                    "session_label": (session_label or "").strip(),
                },
            })
        action_name = "overlay.clear" if op == "clear" else "overlay.set_border"
        lease_info = _enforce_live_control_lease(
            tool, action_name, lease_id=lease_id, holder_id=holder_id, session_label=session_label,
        )
        raw_payload = dict(overlay or {})
        if op == "clear":
            raw_payload["active"] = False
        else:
            raw_payload.setdefault("active", True)
        normalized_state = ndc_live_proxy.normalize_overlay_state(raw_payload)
        setter = getattr(ndc_live_proxy, "set_overlay_state", None)
        if callable(setter):
            normalized_state = setter(normalized_state)
        recorded = _audit(tool, "allowed", target_scope, f"{op}:{session_label}") or audit_admitted
        return {
            "ok": True,
            "status": "ok",
            "operation": op,
            "session_label": (session_label or "").strip(),
            "lease_id": lease_info.get("lease_id") if isinstance(lease_info, dict) else lease_id,
            "overlay_state": normalized_state,
            **_policy(tool, audit_recorded=recorded),
        }
    except DesktopPolicyError as exc:
        recorded = _audit(tool, "refused", target_scope, exc.code) or audit_admitted
        return exc.as_result(tool, audit_recorded=recorded)


TOOL_SCHEMAS: Dict[str, Dict[str, Any]] = {
    "desktop_list_dir": {
        "description": "Read-only: list one directory level inside the MCP desktop jail.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Absolute path inside the jail."},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ENTRIES},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path"], "additionalProperties": False},
    },
    "desktop_read_file": {
        "description": "Read-only: bounded UTF-8 read of a file inside the MCP desktop jail.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "max_bytes": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path"], "additionalProperties": False},
    },
    "desktop_write_file": {
        "description": ("Create, overwrite or append a text file inside the MCP desktop jail. "
                        "Omit approval_id to request a one-time operator approval; after the "
                        "operator approves, retry the same call with approval_id."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "mode": {"type": "string", "enum": ["create", "overwrite", "append"]},
            "create_dirs": {"type": "boolean"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path", "content"], "additionalProperties": False},
    },
    "desktop_edit_file": {
        "description": ("Bounded find/replace edit of a UTF-8 text file inside the MCP desktop "
                        "jail. Omit approval_id to request a one-time operator approval."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_string": {"type": "string"},
            "new_string": {"type": "string"},
            "replace_all": {"type": "boolean"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path", "old_string", "new_string"], "additionalProperties": False},
    },
    "desktop_create_directory": {
        "description": ("Create a directory (and missing parents) inside the MCP desktop jail. "
                        "Omit approval_id to request a one-time operator approval."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path"], "additionalProperties": False},
    },
    "desktop_delete_file": {
        "description": ("Delete a file or empty directory inside the MCP desktop jail. "
                        "Omit approval_id to request a one-time operator approval."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path"], "additionalProperties": False},
    },
    "desktop_search_content": {
        "description": ("Read-only: bounded text search inside the MCP desktop jail. "
                        "Limits files scanned, matches and result size; secrets and binary files are skipped."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "query": {"type": "string", "minLength": 1, "maxLength": 500},
            "max_files": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_FILES},
            "max_matches": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_MATCHES},
            "max_result_chars": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_RESULT_CHARS},
            "case_sensitive": {"type": "boolean"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path", "query"], "additionalProperties": False},
    },
    "desktop_read_multiple_files": {
        "description": ("Read-only: bounded UTF-8 read of up to " + str(MAX_MULTI_FILES) +
                        " files inside the MCP desktop jail. Secrets and binary files are refused."),
        "parameters": {"type": "object", "properties": {
            "paths": {"type": "array", "items": {"type": "string"},
                      "minItems": 1, "maxItems": MAX_MULTI_FILES},
            "max_bytes_per_file": {"type": "integer", "minimum": 1, "maximum": MAX_READ_BYTES},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["paths"], "additionalProperties": False},
    },
    "desktop_file_metadata": {
        "description": ("Read-only: size, timestamps, kind and bounded SHA-256 metadata for a file "
                        "or directory inside the MCP desktop jail."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path"], "additionalProperties": False},
    },
    "desktop_restore_backup": {
        "description": ("Restore a recorded Buffy backup to its original path inside the MCP desktop jail. "
                        "Omit approval_id to request a one-time operator approval; the current target is backed up first."),
        "parameters": {"type": "object", "properties": {
            "backup_id": {"type": "string", "minLength": 4, "maxLength": 80},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["backup_id"], "additionalProperties": False},
    },
    "desktop_apply_changes": {
        "description": ("Apply several write and edit items across files in one all-or-nothing, "
                        "approval-gated request. The approval binds every target path and content or edit digest."),
        "parameters": {"type": "object", "properties": {
            "changes": {"type": "array", "minItems": 1, "maxItems": MAX_APPLY_ITEMS,
                        "items": {"type": "object", "properties": {
                            "action": {"type": "string", "enum": ["write", "edit"]},
                            "path": {"type": "string"},
                            "content": {"type": "string"},
                            "mode": {"type": "string", "enum": ["create", "overwrite", "append"]},
                            "create_dirs": {"type": "boolean"},
                            "old_string": {"type": "string"},
                            "new_string": {"type": "string"},
                            "replace_all": {"type": "boolean"},
                        }, "required": ["path"], "additionalProperties": False}},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["changes"], "additionalProperties": False},
    },
    "desktop_move_file": {
        "description": ("Move a file to a new path inside the MCP desktop jail. The destination is refused "
                        "if it exists unless overwrite=true, and an existing target is backed up first."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "destination": {"type": "string"},
            "overwrite": {"type": "boolean"},
            "create_dirs": {"type": "boolean"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path", "destination"], "additionalProperties": False},
    },
    "desktop_copy_file": {
        "description": ("Copy a file to a new path inside the MCP desktop jail. The destination is refused "
                        "if it exists unless overwrite=true, and an existing target is backed up first."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "destination": {"type": "string"},
            "overwrite": {"type": "boolean"},
            "create_dirs": {"type": "boolean"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["path", "destination"], "additionalProperties": False},
    },
    "desktop_run_bounded_command": {
        "description": ("Run one server-defined command profile ("
                        + ", ".join(sorted(COMMAND_PROFILES)) +
                        ") without a shell, inside the jail, with a bounded timeout and "
                        "output. The executable and base arguments are chosen by the server; "
                        "the caller passes only command_id and optional extra argv; arguments "
                        "that could leave the jail or run a helper program are refused. "
                        "The workspace_command profile runs one PowerShell command "
                        "string inside the jail and always needs a one-time operator "
                        "approval, bound to the exact command, cwd and timeout."),
        "parameters": {"type": "object", "properties": {
            "command_id": {"type": "string", "enum": sorted(COMMAND_PROFILES)},
            "argv": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_ARGV},
            "cwd": {"type": "string"},
            "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": MAX_COMMAND_SECONDS},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["command_id"], "additionalProperties": False},
    },
    "desktop_live_control": {
        "description": ("Dispatch a lease-gated live desktop input or window action "
                        "under an active single-holder control lease and session_label. "
                        "Requires a one-time operator approval_id."),
        "parameters": {"type": "object", "properties": {
            "action": {"type": "string", "enum": sorted(LIVE_LEASE_GATED_ACTIONS)},
            "params": {"type": "object"},
            "lease_id": {"type": "string"},
            "holder_id": {"type": "string"},
            "session_label": {"type": "string"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["action", "session_label", "approval_id"], "additionalProperties": False},
    },
    "desktop_live_overlay": {
        "description": ("Inspect or mutate live desktop border overlay state. "
                        "Mutating operations require an active control lease, session_label, "
                        "and one-time operator approval_id."),
        "parameters": {"type": "object", "properties": {
            "operation": {"type": "string", "enum": ["get", "set_border", "clear"]},
            "overlay": {"type": "object"},
            "lease_id": {"type": "string"},
            "holder_id": {"type": "string"},
            "session_label": {"type": "string"},
            "approval_id": {"type": "string"},
            "workspace_id": {"type": "string", "maxLength": 64},
            "root_id": {"type": "string", "enum": ["niblit-core", "niblit-cloud", "niblit-lean", "niblit-gemini"]},
        }, "required": ["operation"], "additionalProperties": False},
    },
}


def catalogue() -> List[Dict[str, Any]]:
    """The MCP-visible tool catalogue with explicit policy on every entry."""
    entries: List[Dict[str, Any]] = []
    for name, spec in TOOL_SCHEMAS.items():
        policy = TOOL_POLICY[name]
        entries.append({"name": name, **policy,
                        "audit_backend": "core_capability_registry",
                        "audit_required_before_mutation": not policy["read_only"],
                        "contract": CONTRACT, **spec})
    return entries


def status() -> Dict[str, Any]:
    try:
        jail = [str(root) for root in roots()]
        error = None
    except DesktopPolicyError as exc:
        jail, error = [], exc.as_result()
    return {"contract": CONTRACT, "jail_roots": jail, "error": error,
            "approval_id_required": _approval_required(),
            "tools": catalogue(),
            "command_profiles": {name: {"executable": profile["executable"],
                                        "argv": profile["argv"],
                                        "description": profile["description"]}
                                 for name, profile in COMMAND_PROFILES.items()},
            "limits": {"read_bytes": MAX_READ_BYTES, "write_bytes": MAX_WRITE_BYTES,
                       "command_seconds": MAX_COMMAND_SECONDS,
                       "output_chars": MAX_OUTPUT_CHARS,
                       "apply_items": MAX_APPLY_ITEMS,
                       "search_files": MAX_SEARCH_FILES,
                       "search_matches": MAX_SEARCH_MATCHES,
                       "multi_files": MAX_MULTI_FILES},
            "backup_root": str(backup_root()),
            "denied_arguments": {name: list(flags)
                                 for name, flags in DENIED_ARGUMENTS.items()},
            "path_valued_flags": {name: list(flags)
                                  for name, flags in PATH_VALUED_FLAGS.items()}}


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Mint one-time approval ids for MCP desktop mutations.")
    sub = parser.add_subparsers(dest="command", required=True)
    mint = sub.add_parser("mint", help="mint an approval id")
    mint.add_argument(
        "tool",
        choices=[
            "desktop_write_file",
            "desktop_edit_file",
            "desktop_create_directory",
            "desktop_delete_file",
            "desktop_restore_backup",
            "desktop_apply_changes",
            "desktop_move_file",
            "desktop_copy_file",
            "desktop_run_bounded_command",
            "desktop_live_control",
            "desktop_live_overlay",
        ],
    )
    mint.add_argument("--ttl", type=int, default=DEFAULT_APPROVAL_TTL)
    mint.add_argument("--principal-id", default="")
    mint.add_argument("--workspace-root", default="")
    mint.add_argument("--action-json", default="")
    sub.add_parser("status", help="show jail roots and tool policy")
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
