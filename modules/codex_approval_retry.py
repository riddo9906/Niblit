"""Automatic Retry Codex action for pending external Codex approvals.

Contract: ``niblit.codex-approval-retry/1``.

Codex runs one ephemeral ``codex exec`` turn per chat request. When a governed
MCP call stops at ``approval_required``, Core saves the exact tool call from the
returned trace so that, after a human records an approve or deny decision in the
single Core approval store, Core can run a new Codex turn that retries the SAME
MCP call with the same arguments plus the approval id.

This module does not execute MCP tools and does not grant approval. It only
builds the bounded retry task and delegates to the existing Codex harness. The
MCP gateway and Core approval authority still enforce the single-use binding.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from modules.data_paths import data_directory

CONTRACT = "niblit.codex-approval-retry/1"
CONTEXT_FILENAME = "codex_approval_retries.json"
CONTEXT_TTL_SECONDS = 3600
MAX_CONTEXT_RECORDS = 128
MAX_TASK_CHARS = 3000
MAX_ARGUMENTS_CHARS = 12000
MAX_PROMPT_CHARS = 18000
APPROVAL_ID_PATTERN = re.compile(r"^niblit-apr-[A-Za-z0-9_-]{32,64}$")

_LOCK = threading.RLock()
log = logging.getLogger(__name__)


class CodexRetryError(RuntimeError):
    """A truthful refusal from the automatic Retry Codex path."""

    def __init__(self, code: str, message: str = "", status: int = 409) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def context_file() -> Path:
    return data_directory() / CONTEXT_FILENAME


def _load_unlocked() -> dict[str, dict[str, Any]]:
    path = context_file()
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw, dict) or raw.get("contract") != CONTRACT:
        return {}
    records = raw.get("records")
    return {str(key): value for key, value in (records or {}).items()
            if isinstance(value, dict)} if isinstance(records, dict) else {}


def _prune_unlocked(records: dict[str, dict[str, Any]], now: float) -> None:
    for approval_id in list(records):
        try:
            expires = float(records[approval_id].get("expires_at") or 0.0)
        except (TypeError, ValueError):
            expires = 0.0
        if expires <= now:
            records.pop(approval_id, None)
    while len(records) > MAX_CONTEXT_RECORDS:
        oldest = min(
            records,
            key=lambda key: float(records[key].get("created_at") or 0.0),
        )
        records.pop(oldest, None)


def _save_unlocked(records: dict[str, dict[str, Any]], now: float) -> None:
    _prune_unlocked(records, now)
    path = context_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    temp.write_text(
        json.dumps({"contract": CONTRACT, "records": records},
                   indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(temp, path)


def remember_pending_approvals(result: dict[str, Any], *, task: str,
                               model: str = "", workspace_id: str = "",
                               request_id: str = "") -> list[str]:
    """Persist bounded retry context for each pending approval in a Codex turn."""
    if not isinstance(result, dict):
        return []
    pending = [item for item in (result.get("pending_approvals") or [])
               if isinstance(item, dict)]
    if not pending:
        return []
    chat_model = str(result.get("chat_model_id") or model or "").strip()
    if chat_model and not chat_model.startswith("codex/"):
        chat_model = "codex/" + chat_model
    workspace = str((result.get("workspace") or {}).get("workspace_id")
                    or workspace_id or "chat").strip() or "chat"
    now = time.time()
    stored: list[str] = []
    with _LOCK:
        records = _load_unlocked()
        _prune_unlocked(records, now)
        for item in pending:
            approval_id = str(item.get("approval_id") or "").strip()
            tool = str(item.get("tool") or "").strip()
            arguments = item.get("arguments")
            if not APPROVAL_ID_PATTERN.fullmatch(approval_id) or not tool:
                continue
            if not isinstance(arguments, dict):
                arguments = {}
            try:
                encoded = json.dumps(arguments, ensure_ascii=False)
            except (TypeError, ValueError):
                continue
            if len(encoded) > MAX_ARGUMENTS_CHARS:
                log.warning("Codex retry context skipped for %s: arguments exceed bound",
                            approval_id)
                continue
            records[approval_id] = {
                "approval_id": approval_id,
                "tool": tool,
                "arguments": arguments,
                "task": str(task or "")[:MAX_TASK_CHARS],
                "model": chat_model or "codex/gpt-5.6-luna",
                "workspace_id": workspace,
                "request_id": str(request_id or ""),
                "created_at": now,
                "expires_at": now + CONTEXT_TTL_SECONDS,
            }
            stored.append(approval_id)
        if stored:
            _save_unlocked(records, now)
    return stored


def retry_context(approval_id: str) -> dict[str, Any] | None:
    """Read saved context for one approval id; expired entries are dropped."""
    supplied = str(approval_id or "").strip()
    if not APPROVAL_ID_PATTERN.fullmatch(supplied):
        return None
    now = time.time()
    with _LOCK:
        records = _load_unlocked()
        item = records.get(supplied)
        if not isinstance(item, dict):
            return None
        try:
            if float(item.get("expires_at") or 0.0) <= now:
                records.pop(supplied, None)
                _save_unlocked(records, now)
                return None
        except (TypeError, ValueError):
            return None
        return dict(item)


def build_retry_task(context: dict[str, Any], *, approval_id: str,
                     decision: str, tool_name: str) -> tuple[str, dict[str, Any]]:
    """Build the bounded Codex task for the exact pending MCP call."""
    if decision not in {"approve_once", "deny"}:
        raise CodexRetryError("approval_decision_invalid", "unsupported approval decision", 409)
    if not APPROVAL_ID_PATTERN.fullmatch(str(approval_id or "")):
        raise CodexRetryError("approval_id_invalid", "approval id is not valid", 404)
    if str(context.get("tool") or "").strip() != tool_name:
        raise CodexRetryError("codex_retry_tool_mismatch",
                              "saved Codex call does not match the approval tool", 409)
    arguments = dict(context.get("arguments") or {})
    arguments.pop("approval_id", None)
    arguments["approval_id"] = approval_id
    try:
        arguments_text = json.dumps(arguments, ensure_ascii=False, indent=2)
    except (TypeError, ValueError) as exc:
        raise CodexRetryError("codex_retry_context_invalid",
                              "saved Codex call arguments are not valid JSON", 409) from exc
    if len(arguments_text) > MAX_ARGUMENTS_CHARS:
        raise CodexRetryError("codex_retry_context_too_large",
                              "saved Codex call arguments exceed the retry bound", 413)
    decision_text = "approved once" if decision == "approve_once" else "denied"
    original_task = str(context.get("task") or "").strip()[:MAX_TASK_CHARS]
    prompt = (
        "A human operator recorded a decision for a pending Niblit MCP approval "
        "from your previous Codex turn.\n\n"
        f"Approval ID: {approval_id}\n"
        f"Decision: {decision_text}\n"
        f"Tool: {tool_name}\n\n"
        "Original task (context only):\n"
        f"{original_task or '(not recorded)'}\n\n"
        "Retry the SAME Niblit MCP call now. Call exactly that tool with these "
        "arguments, which include the approval_id supplied by Core:\n"
        "<arguments>\n"
        f"{arguments_text}\n"
        "</arguments>\n\n"
        "Rules:\n"
        "- Use the same tool and the same argument values as the original call; "
        "the only added field is approval_id.\n"
        "- Make that one Niblit MCP call and no other tool calls.\n"
        "- If the decision was denied, still make the same call with the "
        "approval_id so Core returns its denial result. Never claim the action ran.\n"
        "- Report the actual tool result. Claim success only when the tool result "
        "says success.\n"
    )
    if len(prompt) > MAX_PROMPT_CHARS:
        raise CodexRetryError("codex_retry_context_too_large",
                              "the retry task exceeds the Codex prompt bound", 413)
    return prompt, arguments


def run_codex_approval_retry(approval_id: str, *, request_id: str | None = None) -> dict[str, Any]:
    """Run one Codex turn that retries the same MCP call with the decided approval id."""
    from modules import approval_authority, harness_runtime
    from modules.harness_registry import HarnessRegistryError

    supplied = str(approval_id or "").strip()
    if not APPROVAL_ID_PATTERN.fullmatch(supplied):
        raise CodexRetryError("approval_id_invalid", "approval id is not valid", 404)
    try:
        record = approval_authority.approval_record(supplied)
    except Exception as exc:
        raise CodexRetryError("approval_store_unavailable",
                              "Core approval store could not be read", 503) from exc
    if not isinstance(record, dict):
        raise CodexRetryError("approval_unavailable",
                              "approval was not found in the Core approval store", 404)
    status = str(record.get("status") or "").strip().lower()
    if status == "pending":
        raise CodexRetryError("approval_not_decided",
                              "approve or deny the external approval first", 409)
    if status == "consumed":
        raise CodexRetryError("approval_already_consumed",
                              "this single-use approval was already consumed", 409)
    if status == "expired":
        raise CodexRetryError("approval_expired",
                              "the approval expired; request a fresh one from Codex", 409)
    if status not in {"approved", "denied"}:
        raise CodexRetryError("approval_not_retryable",
                              f"approval status {status or 'unknown'} cannot be retried", 409)
    if status == "approved":
        try:
            expired = float(record.get("expires_at") or 0.0) <= time.time()
        except (TypeError, ValueError):
            expired = True
        if expired:
            raise CodexRetryError("approval_expired",
                                  "the approval expired; request a fresh one from Codex", 409)
    context = retry_context(supplied)
    if not context:
        raise CodexRetryError(
            "codex_retry_context_unavailable",
            "Core has no saved Codex call context for this approval; ask Codex to retry manually",
            409,
        )
    tool_name = str(record.get("tool_name") or "").strip()
    decision = "approve_once" if status == "approved" else "deny"
    prompt, arguments = build_retry_task(
        context, approval_id=supplied, decision=decision, tool_name=tool_name,
    )
    model = str(context.get("model") or "codex/gpt-5.6-luna").strip()
    if model.startswith("codex/"):
        model = model[len("codex/"):]
    workspace_id = str(context.get("workspace_id") or "chat").strip() or "chat"
    try:
        result = harness_runtime.run_task(
            task=prompt,
            harness_id="codex",
            model=model,
            workspace_id=workspace_id,
            request_id=request_id or uuid.uuid4().hex,
        )
    except (harness_runtime.HarnessRunError, HarnessRegistryError) as exc:
        raise CodexRetryError(exc.code, exc.message, exc.status) from exc
    except Exception as exc:
        raise CodexRetryError("codex_retry_failed",
                              f"Codex retry failed: {type(exc).__name__}", 502) from exc
    if isinstance(result, dict) and result.get("pending_approvals"):
        try:
            remember_pending_approvals(
                result, task=prompt, model=str(result.get("chat_model_id") or model),
                workspace_id=workspace_id, request_id=str(result.get("request_id") or ""),
            )
        except Exception as exc:
            log.warning("Codex retry follow-up context not saved: %s", type(exc).__name__)
    return {
        "approval_id": supplied,
        "decision": decision,
        "approval_status": status,
        "tool": tool_name,
        "arguments": arguments,
        "result": result if isinstance(result, dict) else {},
    }


__all__ = [
    "APPROVAL_ID_PATTERN", "CONTRACT", "CodexRetryError",
    "build_retry_task", "context_file", "remember_pending_approvals",
    "retry_context", "run_codex_approval_retry",
]
