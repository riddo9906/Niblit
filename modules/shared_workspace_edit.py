"""Approval-gated edits to the one shared workspace.

First slice of the shared-workspace write design: only ``ROADMAP.md`` and
``docs/**/*.md`` inside the shared workspace (``niblit-workspace``) may be
edited. Every mutation is handled by Core's governed tool loop and requires a
one-time Core operator approval bound to the exact target path and old/new
text digests. The edit itself reuses ``workspace_tools.edit_workspace`` so the
same path policy, exactly-once guard, atomic write and automatic backup apply.

Contract: ``niblit.shared-edit/1``.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import logging
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Dict, Mapping, Optional

log = logging.getLogger("Niblit.SharedWorkspaceEdit")

CONTRACT = "niblit.shared-edit/1"
TOOL_NAME = "niblit_shared_edit"
GOVERNED_COMMAND = "shared_edit"
DEFAULT_APPROVAL_TTL = 600
MAX_PREVIEW_CHARS = 4000
MAX_EDIT_STRING_BYTES = 200_000

SHARED_EDIT_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": GOVERNED_COMMAND,
        "description": (
            "Request or apply an approval-gated edit to ROADMAP.md or a "
            "docs/**/*.md file in the one shared workspace. Omit approval_id "
            "to request a one-time Core operator approval bound to the exact "
            "path and old/new text; retry the same call with approval_id "
            "after the operator approves. Only ROADMAP.md and docs/**/*.md "
            "are allowed."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 400,
                    "description": "Relative path: ROADMAP.md or docs/**/*.md.",
                },
                "old_text": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": MAX_EDIT_STRING_BYTES,
                    "description": "Exact text to replace; must occur exactly once.",
                },
                "new_text": {
                    "type": "string",
                    "maxLength": MAX_EDIT_STRING_BYTES,
                    "description": "Replacement text.",
                },
                "approval_id": {
                    "type": "string",
                    "maxLength": 256,
                    "description": "One-time Core operator approval id; omit to request approval.",
                },
            },
            "required": ["path", "old_text", "new_text"],
            "additionalProperties": False,
        },
    },
}


class SharedEditError(Exception):
    """A refused shared-workspace edit with a stable reason code."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = str(code)
        self.detail = str(detail or code)



def _policy(*, audit_recorded: bool) -> Dict[str, Any]:
    return {
        "read_only": False,
        "approval_required": True,
        "side_effect_level": "mutation",
        "audit_recorded": bool(audit_recorded),
    }



def _canonical_relative_path(value: Any) -> str:
    """Normalize and allowlist one shared-workspace markdown path."""
    if not isinstance(value, str) or not value.strip():
        raise SharedEditError("path_required", "path is required")
    raw = value.strip()
    if "\x00" in raw:
        raise SharedEditError("path_invalid", "path contains a null byte")
    candidate = PurePosixPath(raw.replace("\\", "/"))
    windows_candidate = PureWindowsPath(raw)
    if (candidate.is_absolute() or windows_candidate.is_absolute()
            or windows_candidate.drive or windows_candidate.root):
        raise SharedEditError("path_not_relative", "absolute paths are not permitted")
    parts = [part for part in candidate.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise SharedEditError("path_invalid", "path traversal is not permitted")
    normalized = "/".join(parts)
    if normalized == "ROADMAP.md":
        return normalized
    if len(parts) >= 2 and parts[0] == "docs" and normalized.lower().endswith(".md"):
        if any(part.lower() in {".git", ".ssh", "secrets", "__pycache__", "node_modules"}
               for part in parts):
            raise SharedEditError("protected_path", "path touches a protected location")
        return normalized
    raise SharedEditError(
        "path_not_allowed",
        "only ROADMAP.md and docs/**/*.md inside the shared workspace may be edited",
    )



def _shared_root() -> Path:
    from modules import shared_workspace

    return Path(shared_workspace.shared_workspace_root()).resolve()



def _safe_target(root: Path, relative: str) -> Path:
    try:
        resolved = (root / relative).resolve()
        root_resolved = root.resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise SharedEditError("path_invalid", "path could not be safely resolved") from exc
    if resolved != root_resolved and root_resolved not in resolved.parents:
        raise SharedEditError("path_outside_shared_workspace",
                              "resolved path escapes the shared workspace root")
    return resolved



def _audit(tool: str, outcome: str, path: str = "", detail: str = "", *,
           approval_id: str = "") -> bool:
    try:
        from modules import telemetry
        from modules.capability_registry import get_capability_registry
        from modules.core_tool_runtime import current_command_scope

        scope = current_command_scope()
        principal = scope.get("principal_context") or {}
        actor_id = str(scope.get("actor_id") or principal.get("principal_id") or "core")
        principal_id = str(principal.get("principal_id") or actor_id)
        trace_id = telemetry.current_trace_id()
        trace_carrier: Dict[str, str] = {}
        telemetry.inject(trace_carrier)
        registry = get_capability_registry()
        registry.record_execution(
            tool_id=f"shared.workspace.{tool}", status=outcome, trace_id=trace_id,
            workspace_id=scope.get("workspace_id") or "chat", actor_id=actor_id,
            error=(detail or "")[:400] or None)
        registry.record_audit(
            "shared.workspace.invoke", tool, outcome,
            json.dumps({"actor_id": actor_id, "principal_id": principal_id,
                        "approval_id": approval_id, "path": path[:400],
                        "detail": detail[:400], "trace_id": trace_id,
                        "traceparent": trace_carrier.get("traceparent"),
                        "tracestate": trace_carrier.get("tracestate")},
                       sort_keys=True, ensure_ascii=True))
        return True
    except Exception as exc:
        log.warning("[shared-edit] Core audit unavailable: %s", type(exc).__name__)
        return False



def _preview_text(summary: str, diff: str = "") -> Dict[str, Any]:
    diff_text = str(diff or "")
    truncated = len(diff_text) > MAX_PREVIEW_CHARS
    if truncated:
        diff_text = diff_text[:MAX_PREVIEW_CHARS] + "\n... (preview truncated)"
    return {"summary": str(summary)[:400], "diff": diff_text, "truncated": truncated}



def _unified_diff(old_text: str, new_text: str, path_label: str) -> str:
    return "\n".join(difflib.unified_diff(
        old_text.splitlines(), new_text.splitlines(),
        fromfile=path_label, tofile=path_label, lineterm="",
    ))



def _actor_id() -> str:
    from modules.core_tool_runtime import current_command_scope

    actor = str(current_command_scope().get("actor_id") or "").strip()
    if not actor:
        raise SharedEditError("approval_principal_unavailable",
                              "Core principal context is required")
    return actor



def _binding(root: Path, target: Path, relative: str, old_bytes: bytes,
             new_bytes: bytes, updated_bytes: bytes) -> Dict[str, Any]:
    return {
        "workspace_root": str(root),
        "action": {
            "target_path": str(target),
            "relative_path": relative,
            "old_text_sha256": hashlib.sha256(old_bytes).hexdigest(),
            "new_text_sha256": hashlib.sha256(new_bytes).hexdigest(),
            "result_sha256": hashlib.sha256(updated_bytes).hexdigest(),
        },
    }



def shared_edit(path: str, old_text: str, new_text: str, *,
                approval_id: str = "", workspace_id: str = "") -> Dict[str, Any]:
    """Request or apply one approval-gated shared-workspace markdown edit."""
    tool = TOOL_NAME
    audit_admitted = False
    supplied = str(approval_id or "").strip()
    try:
        if not isinstance(old_text, str) or not old_text:
            raise SharedEditError("edit_string_required", "old_text must not be empty")
        if not isinstance(new_text, str):
            raise SharedEditError("edit_string_invalid", "new_text must be a string")
        old_bytes = old_text.encode("utf-8")
        new_bytes = new_text.encode("utf-8")
        if len(old_bytes) > MAX_EDIT_STRING_BYTES or len(new_bytes) > MAX_EDIT_STRING_BYTES:
            raise SharedEditError("write_too_large",
                                  f"edit strings exceed {MAX_EDIT_STRING_BYTES} bytes")
        relative = _canonical_relative_path(path)
        root = _shared_root()
        target = _safe_target(root, relative)
        if not target.is_file():
            raise SharedEditError("not_a_file", f"{relative} is not a regular file")
        try:
            raw = target.read_bytes()
        except OSError as exc:
            raise SharedEditError("read_failed", type(exc).__name__) from exc
        if len(raw) > MAX_EDIT_STRING_BYTES:
            raise SharedEditError("write_too_large",
                                  f"file exceeds {MAX_EDIT_STRING_BYTES} bytes")
        if b"\x00" in raw:
            raise SharedEditError("binary_refused", "binary files are not edited")
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SharedEditError("not_utf8", "file is not valid UTF-8") from exc
        occurrences = text.count(old_text)
        if occurrences == 0:
            raise SharedEditError("edit_target_not_found",
                                  "old_text was not found in the target file")
        if occurrences > 1:
            raise SharedEditError("edit_target_ambiguous",
                                  f"old_text matches {occurrences} times; it must match exactly once")
        updated = text.replace(old_text, new_text, 1)
        updated_bytes = updated.encode("utf-8")
        if len(updated_bytes) > MAX_EDIT_STRING_BYTES:
            raise SharedEditError("write_too_large",
                                  f"result exceeds {MAX_EDIT_STRING_BYTES} bytes")
        actor_id = _actor_id()
        binding = _binding(root, target, relative, old_bytes, new_bytes, updated_bytes)
        if not supplied:
            from modules.approval_authority import ApprovalAuthorityError, issue_approval

            diff = _unified_diff(text, updated, relative)
            preview = _preview_text(f"Edit shared workspace: {relative}", diff)
            try:
                issued = issue_approval(
                    principal_id=actor_id, tool_name=tool,
                    workspace_root=str(binding["workspace_root"]),
                    action=binding["action"], ttl_seconds=DEFAULT_APPROVAL_TTL,
                    preview=preview)
            except ApprovalAuthorityError as exc:
                raise SharedEditError(exc.code, exc.detail) from exc
            except Exception as exc:
                raise SharedEditError("approval_authority_unavailable",
                                      type(exc).__name__) from exc
            recorded = _audit(tool, "approval_requested", str(target),
                              f"action_digest={issued.get('action_digest', '')}",
                              approval_id=str(issued.get("approval_id") or ""))
            return {
                "ok": False, "status": "approval_required",
                "reason_code": "approval_required",
                "error": ("operator approval required; approve this request in Niblit "
                          "and retry the same call with approval_id"),
                "approval_id": str(issued.get("approval_id") or ""),
                "action_digest": str(issued.get("action_digest") or ""),
                "approval_expires_at": issued.get("expires_at"),
                "target_path": str(target),
                "relative_path": relative,
                "contract": CONTRACT,
                **_policy(audit_recorded=recorded),
            }
        from modules.approval_authority import ApprovalAuthorityError, consume_approval

        try:
            consume_approval(
                approval_id=supplied, principal_id=actor_id, tool_name=tool,
                workspace_root=str(binding["workspace_root"]),
                action=binding["action"])
        except ApprovalAuthorityError as exc:
            recorded = _audit(tool, "refused", str(target),
                              f"{exc.code}: {exc.detail}", approval_id=supplied)
            return {
                "ok": False, "status": "denied", "reason_code": exc.code,
                "error": exc.detail, "target_path": str(target),
                "relative_path": relative, "contract": CONTRACT,
                **_policy(audit_recorded=recorded),
            }
        from modules import workspace_tools as wt

        if not _audit(tool, "admission", str(target),
                      f"old_sha256={binding['action']['old_text_sha256']}; "
                      f"new_sha256={binding['action']['new_text_sha256']}",
                      approval_id=supplied):
            raise SharedEditError("audit_unavailable",
                                  "Core audit is unavailable; the requested edit was not dispatched")
        audit_admitted = True
        with wt.workspace_context("chat") as selection:
            selected_root = Path(selection["root_path"]).resolve()
            if selected_root != root:
                raise SharedEditError("shared_root_mismatch",
                                      "the chat workspace root is not the shared workspace root")
            result = wt.edit_workspace(relative, old_text, new_text)
        if result.get("error"):
            recorded = _audit(tool, "error", str(target), str(result["error"]),
                              approval_id=supplied) or audit_admitted
            return {
                "ok": False, "status": "error", "reason_code": "edit_failed",
                "error": str(result["error"]), "target_path": str(target),
                "relative_path": relative, "contract": CONTRACT,
                **_policy(audit_recorded=recorded),
            }
        recorded = _audit(tool, "allowed", str(target),
                          f"result_sha256={binding['action']['result_sha256']}; "
                          f"backup_path={result.get('backup_path', '')}",
                          approval_id=supplied) or audit_admitted
        return {
            "ok": True, "status": "ok", "contract": CONTRACT,
            **_policy(audit_recorded=recorded),
            "relative_path": relative, "target_path": str(target),
            "edited": True, "bytes": len(updated_bytes),
            "sha256": hashlib.sha256(updated_bytes).hexdigest(),
            "backup_path": result.get("backup_path", ""),
            "workspace_root": str(root),
        }
    except SharedEditError as exc:
        recorded = _audit(tool, "refused", str(path), exc.code,
                          approval_id=supplied) or audit_admitted
        return {
            "ok": False, "status": "denied", "reason_code": exc.code,
            "error": exc.detail, "contract": CONTRACT,
            **_policy(audit_recorded=recorded),
        }
    except OSError as exc:
        recorded = _audit(tool, "error", str(path), str(exc),
                          approval_id=supplied) or audit_admitted
        return {
            "ok": False, "status": "error", "reason_code": "edit_failed",
            "error": f"{type(exc).__name__}: {exc}"[:300],
            "contract": CONTRACT, **_policy(audit_recorded=recorded),
        }
