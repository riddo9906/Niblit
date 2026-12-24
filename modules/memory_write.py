"""Approval-gated writes to the canonical Niblit memory ledger.

Contract: ``niblit.memory-write/1``.

External harness identities may request one memory note. The handler mints a
one-time Core operator approval bound to the exact arguments (subject, content
digest, kind and sources); the note is not written until the human operator
approves that exact request, and the approval is consumed once before the
existing ``NativeMemoryBridge`` write path runs. Every outcome records the
principal and approval id in Core's audit trail. No second memory store or
approval path is introduced.
"""
from __future__ import annotations

import hashlib
import json
import logging
import uuid
from pathlib import Path
from typing import Any, Dict

log = logging.getLogger("Niblit.MemoryWrite")

CONTRACT = "niblit.memory-write/1"
TOOL_NAME = "niblit_memory_remember"
GOVERNED_COMMAND = "memory_remember_approved"
DEFAULT_APPROVAL_TTL = 600
MAX_SUBJECT_CHARS = 200
MAX_CONTENT_CHARS = 16000
MAX_SOURCES = 20
MAX_SOURCE_CHARS = 500
KINDS = ("task_summary", "workspace_note")

MEMORY_REMEMBER_SCHEMA: Dict[str, Any] = {
    "type": "function",
    "function": {
        "name": GOVERNED_COMMAND,
        "description": (
            "Request or apply an approval-gated write of one task summary or "
            "workspace note to the canonical memory ledger. Omit approval_id to "
            "request a one-time Core operator approval bound to the exact "
            "arguments; retry the same call with approval_id after approval."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "subject": {"type": "string", "minLength": 1, "maxLength": MAX_SUBJECT_CHARS},
                "content": {"type": "string", "minLength": 1, "maxLength": MAX_CONTENT_CHARS},
                "kind": {"type": "string", "enum": list(KINDS)},
                "sources": {"type": "array", "items": {"type": "string"}},
                "approval_id": {"type": "string", "maxLength": 256},
            },
            "required": ["subject", "content"],
            "additionalProperties": False,
        },
    },
}


class MemoryWriteError(Exception):
    """A refused memory write with a stable reason code."""

    def __init__(self, code: str, detail: str = "") -> None:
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


def _actor_id() -> str:
    from modules.core_tool_runtime import current_command_scope

    actor = str(current_command_scope().get("actor_id") or "").strip()
    if not actor:
        raise MemoryWriteError("approval_principal_unavailable",
                               "Core principal context is required")
    return actor


def _shared_root() -> Path:
    from modules import shared_workspace

    return Path(shared_workspace.shared_workspace_root()).resolve()


def _normalize(subject: Any, content: Any, kind: Any, sources: Any) -> Dict[str, Any]:
    if not isinstance(subject, str) or not subject.strip():
        raise MemoryWriteError("subject_required", "subject is required")
    clean_subject = subject.strip()
    if len(clean_subject) > MAX_SUBJECT_CHARS:
        raise MemoryWriteError("subject_too_large",
                               f"subject exceeds {MAX_SUBJECT_CHARS} characters")
    if not isinstance(content, str) or not content.strip():
        raise MemoryWriteError("content_required", "content is required")
    if len(content) > MAX_CONTENT_CHARS:
        raise MemoryWriteError("content_too_large",
                               f"content exceeds {MAX_CONTENT_CHARS} characters")
    clean_kind = str(kind or "task_summary").strip()
    if clean_kind not in KINDS:
        raise MemoryWriteError("kind_invalid",
                               "kind must be task_summary or workspace_note")
    clean_sources: list[str] = []
    if sources is not None:
        if not isinstance(sources, (list, tuple)):
            raise MemoryWriteError("sources_invalid", "sources must be a list of strings")
        if len(sources) > MAX_SOURCES:
            raise MemoryWriteError("sources_too_many",
                                   f"sources exceeds {MAX_SOURCES} entries")
        for item in sources:
            if not isinstance(item, str):
                raise MemoryWriteError("sources_invalid", "sources must be strings")
            text = item.strip()
            if len(text) > MAX_SOURCE_CHARS:
                raise MemoryWriteError("source_too_large",
                                       f"source exceeds {MAX_SOURCE_CHARS} characters")
            if text:
                clean_sources.append(text)
    return {"subject": clean_subject, "content": content, "kind": clean_kind,
            "sources": clean_sources}


def _binding(root: Path, normalized: Dict[str, Any]) -> Dict[str, Any]:
    content_bytes = normalized["content"].encode("utf-8")
    target = f"memory://{normalized['kind']}/{normalized['subject']}"
    return {
        "workspace_root": str(root),
        "target_path": target,
        "action": {
            "target_path": target,
            "subject": normalized["subject"],
            "content_sha256": hashlib.sha256(content_bytes).hexdigest(),
            "content_bytes": len(content_bytes),
            "kind": normalized["kind"],
            "sources": list(normalized["sources"]),
        },
    }


def _audit(tool: str, outcome: str, detail: str = "", *, approval_id: str = "",
           target: str = "") -> bool:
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
            tool_id=f"shared.memory.{tool}", status=outcome, trace_id=trace_id,
            workspace_id=scope.get("workspace_id") or "chat", actor_id=actor_id,
            error=(detail or "")[:400] or None)
        registry.record_audit(
            "shared.memory.invoke", tool, outcome,
            json.dumps({"actor_id": actor_id, "principal_id": principal_id,
                        "approval_id": approval_id, "target": target[:400],
                        "detail": detail[:400], "trace_id": trace_id,
                        "traceparent": trace_carrier.get("traceparent"),
                        "tracestate": trace_carrier.get("tracestate")},
                       sort_keys=True, ensure_ascii=True))
        return True
    except Exception as exc:
        log.warning("[memory-write] Core audit unavailable: %s", type(exc).__name__)
        return False


def memory_remember(subject: str, content: str, kind: str = "task_summary",
                    sources: Any = None, *, approval_id: str = "") -> Dict[str, Any]:
    """Request or apply one approval-gated memory-ledger write."""
    tool = TOOL_NAME
    audit_admitted = False
    target = ""
    supplied = str(approval_id or "").strip()
    try:
        normalized = _normalize(subject, content, kind, sources)
        root = _shared_root()
        binding = _binding(root, normalized)
        target = str(binding["target_path"])
        actor_id = _actor_id()
        if not supplied:
            from modules.approval_authority import ApprovalAuthorityError, issue_approval

            preview = {
                "summary": f"Write {normalized['kind']} to shared memory: {normalized['subject']}",
                "kind": normalized["kind"],
                "subject": normalized["subject"],
                "content_preview": normalized["content"][:1000],
                "sources": list(normalized["sources"]),
            }
            try:
                issued = issue_approval(
                    principal_id=actor_id, tool_name=tool,
                    workspace_root=str(binding["workspace_root"]),
                    action=binding["action"], ttl_seconds=DEFAULT_APPROVAL_TTL,
                    preview=preview)
            except ApprovalAuthorityError as exc:
                raise MemoryWriteError(exc.code, exc.detail) from exc
            except Exception as exc:
                raise MemoryWriteError("approval_authority_unavailable",
                                       type(exc).__name__) from exc
            issued_id = str(issued.get("approval_id") or "")
            recorded = _audit(tool, "approval_requested",
                              f"action_digest={issued.get('action_digest', '')}",
                              approval_id=issued_id, target=target)
            return {
                "ok": False, "status": "approval_required",
                "reason_code": "approval_required",
                "error": ("operator approval required; approve this request in Niblit "
                          "and retry the same call with approval_id"),
                "approval_id": issued_id,
                "action_digest": str(issued.get("action_digest") or ""),
                "approval_expires_at": issued.get("expires_at"),
                "target_path": target,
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
            recorded = _audit(tool, "refused", f"{exc.code}: {exc.detail}",
                              approval_id=supplied, target=target)
            return {
                "ok": False, "status": "denied", "reason_code": exc.code,
                "error": exc.detail, "target_path": target,
                "contract": CONTRACT, **_policy(audit_recorded=recorded),
            }
        if not _audit(tool, "admission",
                      f"content_sha256={binding['action']['content_sha256']}; "
                      f"kind={normalized['kind']}; sources={len(normalized['sources'])}",
                      approval_id=supplied, target=target):
            raise MemoryWriteError(
                "audit_unavailable",
                "Core audit is unavailable; the memory write was not dispatched")
        audit_admitted = True
        from modules.core_tool_runtime import current_command_scope
        from modules.native_evidence_learning import NativeMemoryBridge

        scope = current_command_scope()
        request_id = str(scope.get("request_id") or uuid.uuid4().hex)[:80]
        write_id = f"{request_id}-memory-{hashlib.sha256(supplied.encode()).hexdigest()[:12]}"
        try:
            result = NativeMemoryBridge().write_note(
                request_id=write_id,
                source="memory_remember",
                model="harness",
                kind=normalized["kind"],
                subject=normalized["subject"],
                content=normalized["content"],
                sources=normalized["sources"],
            )
        except Exception as exc:
            recorded = _audit(tool, "error", type(exc).__name__,
                              approval_id=supplied, target=target) or audit_admitted
            return {
                "ok": False, "status": "error", "reason_code": "memory_write_failed",
                "error": f"memory write failed: {type(exc).__name__}",
                "target_path": target, "contract": CONTRACT,
                **_policy(audit_recorded=recorded),
            }
        recorded = _audit(tool, "allowed",
                          f"written={bool(result)}; result_type={type(result).__name__}",
                          approval_id=supplied, target=target) or audit_admitted
        return {
            "ok": True, "status": "ok", "contract": CONTRACT,
            **_policy(audit_recorded=recorded),
            "written": True,
            "kind": normalized["kind"],
            "subject": normalized["subject"],
            "target_path": target,
            "result": result,
        }
    except MemoryWriteError as exc:
        recorded = _audit(tool, "refused", exc.code, approval_id=supplied,
                          target=target) or audit_admitted
        return {
            "ok": False, "status": "denied", "reason_code": exc.code,
            "error": exc.detail, "contract": CONTRACT,
            **_policy(audit_recorded=recorded),
        }
    except Exception as exc:
        recorded = _audit(tool, "error", type(exc).__name__, approval_id=supplied,
                          target=target) or audit_admitted
        return {
            "ok": False, "status": "error", "reason_code": "memory_write_failed",
            "error": f"{type(exc).__name__}", "contract": CONTRACT,
            **_policy(audit_recorded=recorded),
        }


__all__ = [
    "CONTRACT", "GOVERNED_COMMAND", "MEMORY_REMEMBER_SCHEMA", "MemoryWriteError",
    "TOOL_NAME", "memory_remember",
]
