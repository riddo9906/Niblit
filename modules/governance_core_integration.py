"""Opt-in Core operator-UI bridge for the durable governance ledger.

Only the trusted Core operator-command path may call this module. MCP tools
continue to consume Core authority through their existing path and cannot
mint or mirror operator approvals here.
"""
from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path
from typing import Any, Mapping

from modules.governance_durable_adapter import (
    CoreDurableGovernanceAdapter,
    DurableGovernanceAdapterError,
    PROTECTED_POSITION_ID,
)

_ENABLED_ENV = "NIBLIT_DURABLE_GOVERNANCE_ENABLED"
_ADAPTER_LOCK = threading.RLock()
_ADAPTER: CoreDurableGovernanceAdapter | None = None


def _enabled_from_configuration() -> bool:
    return (os.environ.get(_ENABLED_ENV, "").strip().lower()
            in {"1", "true", "yes", "on"})


def get_configured_adapter() -> CoreDurableGovernanceAdapter | None:
    """Return None without opening SQLite unless explicitly enabled."""
    global _ADAPTER
    if not _enabled_from_configuration():
        return None
    with _ADAPTER_LOCK:
        if _ADAPTER is None:
            _ADAPTER = CoreDurableGovernanceAdapter(enabled=True)
        return _ADAPTER


def authorize_operator_command(
    adapter: Any,
    *,
    command: str,
    invocation: str,
    workspace_root: str | Path,
    operator_confirmed: bool,
    risk_class: str,
    approved_by: str = "",
    channel: str = "",
) -> dict[str, Any]:
    """Issue, mirror, then dual-consume a UI-confirmed mutation before dispatch.

    The durable binding stores only a hash of the invocation, never command
    text or arbitrary arguments. Trading and the protected position remain
    refused; this seam does not authorize order dispatch.
    """
    if operator_confirmed is not True:
        return {"ok": False, "reason": "operator_confirmation_required",
                "backend_default": "paper", "dispatched": False}
    text = str(invocation or "")
    if PROTECTED_POSITION_ID in text:
        return {"ok": False, "reason": "protected_position_excluded",
                "backend_default": "paper", "dispatched": False}
    if str(risk_class).upper() == "TRADING":
        return {"ok": False, "reason": "trading_dispatch_not_authorized",
                "backend_default": "paper", "dispatched": False}
    if not getattr(adapter, "enabled", False):
        return {"ok": False, "reason": "adapter_disabled",
                "backend_default": "paper", "dispatched": False}

    from modules import approval_authority

    principal_id = "core.operator.ui"
    tool_name = "operator.command.execute"
    workspace = str(Path(workspace_root).resolve())
    binding = {
        "command": str(command)[:160],
        "invocation_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }
    try:
        approval = approval_authority.issue_approval(
            principal_id=principal_id,
            tool_name=tool_name,
            workspace_root=workspace,
            action=binding,
            ttl_seconds=120,
        )
        approval_authority.approve_approval(
            approval_id=approval["approval_id"],
            principal_id=principal_id, tool_name=tool_name,
            workspace_root=workspace, action=binding,
            approved_by=approved_by, approver_role="niblit.operator",
            channel=channel,
        )
        adapter.record_operator_approval(
            core_approval=approval,
            action="operator.command.execute",
            scope=str(command)[:160],
            environment="desktop",
            approver=approved_by,
            binding=binding,
            operator_confirmed=True,
            issuer_channel=channel,
        )
        consumed = adapter.consume_approval(
            approval_id=approval["approval_id"],
            principal_id=principal_id,
            tool_name=tool_name,
            workspace_root=workspace,
            action=binding,
        )
        if not consumed.get("consumed") or not consumed.get("durable_consumed"):
            return {"ok": False, "reason": "dual_approval_consumption_incomplete",
                    "backend_default": "paper", "dispatched": False}
        return {"ok": True, "mirrored": True, "consumed": True,
                "durable_consumed": True, "backend_default": "paper",
                "dispatched": False}
    except Exception as exc:
        reason = getattr(exc, "code", None)
        if not reason and isinstance(exc, DurableGovernanceAdapterError):
            reason = str(exc)
        return {"ok": False, "reason": str(reason or "durable_governance_refused")[:100],
                "backend_default": "paper", "dispatched": False}


def close_configured_adapter() -> None:
    """Close the lazy singleton for orderly shutdown/tests; no process restart."""
    global _ADAPTER
    with _ADAPTER_LOCK:
        if _ADAPTER is not None:
            _ADAPTER.close()
            _ADAPTER = None


__all__ = ["authorize_operator_command", "close_configured_adapter",
           "get_configured_adapter"]

def build_remote_operator_approval_bridge(
    *,
    registry: Any,
    core_operator_ui_confirmation: Any,
    deliver_challenge: Any,
    allowed_logins: set[str] | frozenset[str],
    localapi_whois: Any = None,
    serve_proxy_configured: bool = False,
) -> Any:
    """Construct the remote bridge only when both governance layers are opted in.

    The caller must provide the Core-owned pending-command confirmation callback;
    this factory does not register an HTTP endpoint or expose an MCP approval tool.
    """
    if not _enabled_from_configuration():
        return None
    from modules.remote_operator_bridge import (
        RemoteOperatorApprovalBridge,
        remote_operator_auth_enabled,
    )
    if not remote_operator_auth_enabled():
        return None
    adapter = get_configured_adapter()
    if adapter is None or not getattr(adapter, "enabled", False):
        return None
    return RemoteOperatorApprovalBridge(
        registry=registry,
        core_operator_ui_confirmation=core_operator_ui_confirmation,
        deliver_challenge=deliver_challenge,
        allowed_logins=allowed_logins,
        localapi_whois=localapi_whois,
        serve_proxy_configured=serve_proxy_configured,
        enabled=True,
    )

__all__.append("build_remote_operator_approval_bridge")

# ── digest-bound operator approval for durable agent tasks ──────────────────

def build_task_control_binding(
    task: Mapping[str, Any], *, action: str, step_index: int | None = None,
) -> dict[str, Any]:
    """Build a secret-safe, step-exact digest payload from Core's task record.

    Canonical arguments are represented by their SHA-256 digest so credentials
    accidentally present in a task argument can never be copied into the
    durable governance mirror or task audit event.
    """
    from modules.approval_authority import canonical_json

    task_id = str(task.get("id") or "").strip()
    action_name = str(action or "").strip().lower()
    if not task_id or action_name not in {"authorize", "approve", "run", "resume"}:
        raise ValueError("task_approval_binding_invalid")
    steps = task.get("steps")
    if not isinstance(steps, list) or not steps:
        raise ValueError("task_approval_plan_missing")

    selected = steps
    if action_name == "approve":
        if step_index is None:
            raise ValueError("task_approval_step_required")
        selected = [step for step in steps if int(step.get("idx", -1)) == int(step_index)]
        if len(selected) != 1:
            raise ValueError("task_approval_step_not_found")

    bound_steps = []
    for step in selected:
        index = int(step.get("idx", -1))
        capability = str(step.get("capability") or "").strip()
        workspace_id = str(step.get("workspace_id") or "").strip()
        governance = step.get("governance") or {}
        tool_name = str((governance.get("tool_name") if isinstance(governance, Mapping) else "") or capability).strip()
        arguments = step.get("arguments") or {}
        if index < 0 or not capability or not tool_name or not workspace_id or not isinstance(arguments, Mapping):
            raise ValueError("task_approval_step_binding_incomplete")
        canonical_arguments = canonical_json(dict(arguments))
        if PROTECTED_POSITION_ID in canonical_arguments:
            raise ValueError("protected_position_excluded")
        args_digest = hashlib.sha256(canonical_arguments.encode("utf-8")).hexdigest()
        bound_steps.append({
            "step_index": index,
            "capability": capability,
            "tool_name": tool_name,
            "canonical_arguments_sha256": args_digest,
            "workspace_id": workspace_id,
            "step_status": str(step.get("status") or ""),
            "step_approved": bool(step.get("approved")),
            "step_approval_consumed": bool(step.get("approval_consumed")),
        })

    return {
        "action": action_name,
        "task_id": task_id,
        "task_state": str(task.get("state") or ""),
        "step_index": int(step_index) if action_name == "approve" else None,
        "steps": bound_steps,
    }


def authorize_operator_task_control(
    *, action: str, task_id: str, binding: Mapping[str, Any],
    workspace_root: str | Path, operator_confirmed: bool,
    approved_by: str, channel: str,
) -> dict[str, Any]:
    """Issue and consume a one-time Core receipt before task control.

    The caller must establish the trusted Core operator-UI confirmation
    boundary. The raw approval ID is never returned or copied into task/audit
    metadata. If the optional durable ledger is enabled, both authorities
    must consume successfully before the caller may change task state.
    """
    if operator_confirmed is not True:
        return {"ok": False, "reason": "operator_confirmation_required"}
    action_name = str(action or "").strip().lower()
    if action_name not in {"authorize", "approve", "run", "resume"}:
        return {"ok": False, "reason": "task_control_action_not_eligible"}
    if (
        not isinstance(binding, Mapping)
        or str(binding.get("task_id") or "") != str(task_id)
        or str(binding.get("action") or "").strip().lower() != action_name
    ):
        return {"ok": False, "reason": "task_control_binding_mismatch"}
    if PROTECTED_POSITION_ID in repr(dict(binding)):
        return {"ok": False, "reason": "protected_position_excluded"}

    principal_id = "core.operator.ui"
    tool_name = "agent_task.control"
    workspace_path = Path(workspace_root).resolve()
    if workspace_path.drive.upper() != "D:":
        return {"ok": False, "reason": "workspace_root_outside_d_drive"}
    workspace = str(workspace_path)
    action_payload = dict(binding)
    try:
        from modules import approval_authority

        expected_digest = approval_authority.canonical_action_digest(
            principal_id=principal_id, tool_name=tool_name,
            workspace_root=workspace, action=action_payload,
        )
        approval = approval_authority.issue_approval(
            principal_id=principal_id, tool_name=tool_name,
            workspace_root=workspace, action=action_payload, ttl_seconds=120,
        )
        approval_authority.approve_approval(
            approval_id=approval["approval_id"],
            principal_id=principal_id, tool_name=tool_name,
            workspace_root=workspace, action=action_payload,
            approved_by=approved_by, approver_role="niblit.operator",
            channel=channel,
        )
        if str(approval.get("action_digest") or "") != expected_digest:
            return {"ok": False, "reason": "core_approval_digest_mismatch"}
        adapter = get_configured_adapter()
        if adapter is not None and getattr(adapter, "enabled", False):
            adapter.record_operator_approval(
                core_approval=approval,
                action="operator.command.execute",
                scope=f"agent_task.{action_name}",
                environment="desktop",
                approver=approved_by,
                binding=action_payload,
                operator_confirmed=True,
                issuer_channel=channel,
            )
            consumed = adapter.consume_approval(
                approval_id=approval["approval_id"],
                principal_id=principal_id, tool_name=tool_name,
                workspace_root=workspace, action=action_payload,
            )
            if not consumed.get("consumed") or not consumed.get("durable_consumed"):
                return {"ok": False, "reason": "dual_approval_consumption_incomplete"}
            durable_consumed = True
        else:
            consumed = approval_authority.consume_approval(
                approval_id=approval["approval_id"],
                principal_id=principal_id, tool_name=tool_name,
                workspace_root=workspace, action=action_payload,
            )
            if not consumed.get("consumed"):
                return {"ok": False, "reason": "core_approval_consumption_incomplete"}
            durable_consumed = False
        return {
            "ok": True,
            "principal_id": principal_id,
            "tool_name": tool_name,
            "workspace_root": workspace,
            "action_digest": str(consumed.get("action_digest") or approval.get("action_digest") or ""),
            "audit_recorded": bool(approval.get("audit_recorded") and consumed.get("consumed")),
            "single_use": True,
            "consumed": True,
            "durable_consumed": durable_consumed,
        }
    except Exception as exc:
        reason = getattr(exc, "code", None) or type(exc).__name__
        return {"ok": False, "reason": str(reason)[:100]}


__all__.extend(["build_task_control_binding", "authorize_operator_task_control"])
