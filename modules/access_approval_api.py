"""Operator approval routes for Shopify writes, MCP access, training and live orders."""
from __future__ import annotations

import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from modules import live_order_approval, mcp_access_approvals, shopify_access, training_run_approval, trade_path
from modules.approval_authority import decide_agent_tool_approval, pending_agent_tool_approvals
from modules.control_api import audit, guard

router = APIRouter(prefix="/control/approvals", tags=["approvals"])

#: Desktop mutation tools that require a Core one-time operator approval.
AGENT_TOOL_APPROVAL_NAMES = (
    "desktop_write_file", "desktop_edit_file",
    "desktop_create_directory", "desktop_delete_file",
    "desktop_restore_backup", "desktop_apply_changes",
    "desktop_move_file", "desktop_copy_file",
    "desktop_run_bounded_command",
    "browser_navigate", "browser_click", "browser_type", "browser_scroll",
    "browser_open_tab", "browser_switch_tab", "browser_key", "browser_click_at",
)


class DecisionIn(BaseModel):
    approve: bool = False
    note: str = Field(default="", max_length=500)
    payload_hash: str = Field(default="", max_length=128)
    expected_client_id: str = Field(default="", max_length=200)
    scopes: list[str] = Field(default_factory=list)
    action_digest: str = Field(default="", max_length=128)
    ticket_id: str = Field(default="", max_length=200)
    approval_id: str = Field(default="", max_length=200)


class AfkIn(BaseModel):
    approve: bool = False
    enabled: bool = False
    hours: float = Field(default=8.0, ge=0.1, le=8.0)


class PreviewIn(BaseModel):
    approve: bool = False
    action: str = Field(default="open", max_length=20)
    symbol: str = Field(default="", max_length=40)
    side: str = Field(default="buy", max_length=10)
    volume: float = Field(default=0.01, gt=0, le=0.01)
    stop_loss: float | None = None
    take_profit: float | None = None
    position_ticket: int | None = None
    comment: str = Field(default="", max_length=80)


class DenyIn(BaseModel):
    approve: bool = False
    approval_id: str = Field(default="", max_length=200)
    note: str = Field(default="", max_length=500)
    ticket_id: str = Field(default="", max_length=200)
    action_digest: str = Field(default="", max_length=128)


def _refuse(request: Request, action: str, target: str, code: str, detail: str, status: int = 400) -> HTTPException:
    audit(request, action, target, "refused", {"code": code, "detail": detail})
    return HTTPException(status, detail={"code": code, "detail": detail})


def _require_approve(request: Request, action: str, target: str, approved: bool) -> None:
    if approved is not True:
        raise _refuse(request, action, target, "explicit_approval_required", "Send approve: true to confirm this decision.", 428)


def _fail(request: Request, action: str, target: str, exc: Exception) -> HTTPException:
    code = getattr(exc, "code", "approval_failed")
    detail = getattr(exc, "detail", None) or str(exc) or type(exc).__name__
    status = 409 if code in {"request_already_decided", "draft_hash_changed", "approval_not_pending", "pending_conflict", "binding_mismatch"} else 400
    return _refuse(request, action, target, code, str(detail), status)


def _ok(request: Request, action: str, target: str, result: dict[str, Any]) -> dict[str, Any]:
    recorded = audit(request, action, target, "allowed", {"result": "ok"})
    return {"ok": True, "audit_recorded": bool(recorded), **result}


@router.get("/overview")
def overview(request: Request) -> dict[str, Any]:
    guard(request)
    out: dict[str, Any] = {"checked_at": time.time(), "read_only": True}
    try:
        out["shopify"] = shopify_access.status()
    except Exception as exc:
        out["shopify"] = {"error": getattr(exc, "code", "shopify_live_check_failed"),
                          "detail": getattr(exc, "detail", str(exc))}
    try:
        out["mcp"] = mcp_access_approvals.list_access()
    except Exception as exc:
        out["mcp"] = {"error": type(exc).__name__, "gateways": []}
    try:
        out["training"] = training_run_approval.view()
    except Exception as exc:
        out["training"] = {"error": getattr(exc, "code", "proposal_invalid"),
                           "detail": getattr(exc, "detail", str(exc)), "present": False, "history": []}
    try:
        out["live"] = _live_status_payload()
    except Exception as exc:
        out["live"] = {"error": getattr(exc, "code", "live_unavailable"),
                       "detail": getattr(exc, "detail", str(exc)), "live_enabled": False}
    try:
        items = pending_agent_tool_approvals(AGENT_TOOL_APPROVAL_NAMES)
        out["agent_tools"] = {
            "authority": "core.modules.approval_authority",
            "items": items, "count": len(items),
        }
    except Exception as exc:
        out["agent_tools"] = {"authority": "core.modules.approval_authority",
                              "items": [], "count": 0, "error": type(exc).__name__}
    return out


@router.get("/shopify/status")
def shopify_status(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return shopify_access.status()
    except Exception as exc:
        raise _fail(request, "approvals.shopify.recheck", "shopify", exc) from exc


@router.post("/shopify/recheck")
def shopify_recheck(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return _ok(request, "approvals.shopify.recheck", "shopify", {"status": shopify_access.status(recheck=True)})
    except Exception as exc:
        raise _fail(request, "approvals.shopify.recheck", "shopify", exc) from exc


@router.post("/shopify/drafts/{draft_id}/decision")
def shopify_decision(draft_id: str, payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    decision = "approve" if payload.approve else "reject"
    _require_approve(request, f"approvals.shopify.{decision}", draft_id, payload.approve if decision == "approve" else True)
    try:
        result = shopify_access.decide_draft(draft_id, decision, note=payload.note,
                                             expected_payload_hash=payload.payload_hash)
    except Exception as exc:
        raise _fail(request, f"approvals.shopify.{decision}", draft_id, exc) from exc
    return _ok(request, f"approvals.shopify.{decision}", draft_id, result)


@router.get("/mcp")
def mcp_list(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return mcp_access_approvals.list_access()
    except Exception as exc:
        raise _fail(request, "approvals.mcp.list", "mcp", exc) from exc


@router.post("/mcp/{gateway}/requests/{request_id}/decision")
def mcp_decision(gateway: str, request_id: str, payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    decision = "approve" if payload.approve else "deny"
    if decision == "approve":
        _require_approve(request, "approvals.mcp.approve", f"{gateway}/{request_id}", payload.approve)
    try:
        result = mcp_access_approvals.decide(
            gateway, request_id, decision, expected_client_id=payload.expected_client_id,
            expected_scopes=payload.scopes)
    except Exception as exc:
        raise _fail(request, f"approvals.mcp.{decision}", f"{gateway}/{request_id}", exc) from exc
    return _ok(request, f"approvals.mcp.{decision}", f"{gateway}/{request_id}", result)


@router.post("/mcp/approve-all")
def mcp_approve_all(payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    _require_approve(request, "approvals.mcp.approve_all", "mcp", payload.approve)
    try:
        result = mcp_access_approvals.approve_all()
    except Exception as exc:
        raise _fail(request, "approvals.mcp.approve_all", "mcp", exc) from exc
    return _ok(request, "approvals.mcp.approve_all", "mcp", result)


@router.post("/mcp/afk")
def mcp_afk(payload: AfkIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    action = "approvals.mcp.afk_on" if payload.enabled else "approvals.mcp.afk_off"
    if payload.enabled:
        _require_approve(request, action, "mcp-afk", payload.approve)
    try:
        result = mcp_access_approvals.set_afk(payload.enabled, payload.hours)
    except Exception as exc:
        raise _fail(request, action, "mcp-afk", exc) from exc
    return _ok(request, action, "mcp-afk", result)


@router.get("/training")
def training_view(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return training_run_approval.view()
    except Exception as exc:
        raise _fail(request, "approvals.training.view", "training", exc) from exc


@router.post("/training/issue")
def training_issue(payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    _require_approve(request, "approvals.training.issue", "training", payload.approve)
    try:
        result = training_run_approval.issue()
    except Exception as exc:
        raise _fail(request, "approvals.training.issue", "training", exc) from exc
    return _ok(request, "approvals.training.issue", "training", result)


@router.post("/training/{approval_id}/decision")
def training_decision(approval_id: str, payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    decision = "approve" if payload.approve else "deny"
    if decision == "approve":
        _require_approve(request, "approvals.training.approve", approval_id, payload.approve)
    try:
        if decision == "approve":
            result = training_run_approval.approve(approval_id, expected_action_digest=payload.action_digest, note=payload.note)
        else:
            result = training_run_approval.deny(approval_id, expected_action_digest=payload.action_digest, note=payload.note)
    except Exception as exc:
        raise _fail(request, f"approvals.training.{decision}", approval_id, exc) from exc
    return _ok(request, f"approvals.training.{decision}", approval_id, result)


def _live_status_payload() -> dict[str, Any]:
    path = trade_path.live_status()
    base: dict[str, Any] = {}
    try:
        base = live_order_approval.status()
    except Exception:
        base = {}
    enabled = bool(path.get("live_enabled"))
    return {
        **base,
        **path,
        "live_enabled": enabled,
        "live_status": {**(base.get("live_status") or {}), "live_enabled": enabled,
                        "policy": {**(base.get("live_status") or {}).get("policy", {}),
                                   "max_volume": trade_path.LIVE_MAX_VOLUME,
                                   "max_open_live_positions": trade_path.LIVE_MAX_OPEN_POSITIONS,
                                   "max_orders_per_day": trade_path.LIVE_MAX_ORDERS_PER_DAY,
                                   "same_symbol_cooldown_seconds": trade_path.LIVE_SAME_SYMBOL_COOLDOWN_SECONDS}},
        "confirm_path": "core_trade_ticket_then_core_lease_then_cloud_executor",
        "demo_routes_unchanged": ["/api/mt5/preview", "/api/mt5/confirm"],
    }


@router.get("/live/status")
def live_status(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return _live_status_payload()
    except Exception as exc:
        raise _fail(request, "approvals.live.status", "live", exc) from exc


@router.post("/live/preview")
def live_preview(payload: PreviewIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    body = payload.model_dump(exclude={"approve"}, exclude_none=True)
    body["environment"] = "live"
    try:
        result = trade_path.preview(body)
    except trade_path.TradePathError as exc:
        raise _refuse(request, "approvals.live.preview", "live", exc.code, exc.detail, exc.status)
    except Exception as exc:
        raise _fail(request, "approvals.live.preview", "live", exc) from exc
    return _ok(request, "approvals.live.preview", result.get("ticket") or "live", result)


@router.post("/live/confirm")
def live_confirm(payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    _require_approve(request, "approvals.live.confirm", "live", payload.approve)
    ticket_id = payload.ticket_id or payload.approval_id
    actor = (request.headers.get("x-niblit-actor") or "human.local_operator").strip()[:128]
    try:
        result = trade_path.confirm(
            ticket_id, expected_action_digest=payload.action_digest,
            approve=True, actor=actor or "human.local_operator")
    except trade_path.TradePathError as exc:
        raise _refuse(request, "approvals.live.confirm", ticket_id or "live", exc.code, exc.detail, exc.status)
    except Exception as exc:
        raise _fail(request, "approvals.live.confirm", ticket_id or "live", exc) from exc
    return _ok(request, "approvals.live.confirm", ticket_id or "live", result)


@router.post("/live/deny")
def live_deny(payload: DenyIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    ticket_id = payload.ticket_id or payload.approval_id
    actor = (request.headers.get("x-niblit-actor") or "human.local_operator").strip()[:128]
    try:
        result = trade_path.deny(ticket_id, expected_action_digest=payload.action_digest,
                                 note=payload.note, actor=actor or "human.local_operator")
    except trade_path.TradePathError as exc:
        raise _refuse(request, "approvals.live.deny", ticket_id or "live", exc.code, exc.detail, exc.status)
    except Exception as exc:
        raise _fail(request, "approvals.live.deny", ticket_id or "live", exc) from exc
    return _ok(request, "approvals.live.deny", ticket_id or "live", result)


@router.get("/agent-tools")
def agent_tool_approvals(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        items = pending_agent_tool_approvals(AGENT_TOOL_APPROVAL_NAMES)
    except Exception as exc:
        raise _fail(request, "approvals.agent_tools.list", "agent-tools", exc) from exc
    return {
        "contract": "niblit.core-approvals/1",
        "authority": "core.modules.approval_authority",
        "items": items,
        "count": len(items),
    }


@router.post("/agent-tools/{approval_id}/decision")
def agent_tool_decision(approval_id: str, payload: DecisionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    decision = "approve" if payload.approve else "deny"
    if decision == "approve":
        _require_approve(request, "approvals.agent_tools.approve", approval_id, payload.approve)
    approved_by = (request.headers.get("x-niblit-actor") or "human.local_operator").strip()[:128]
    try:
        result = decide_agent_tool_approval(
            approval_id, approve=payload.approve,
            approved_by=approved_by or "human.local_operator",
            approver_role="niblit.operator", channel="operator_ui",
        )
    except Exception as exc:
        raise _fail(request, f"approvals.agent_tools.{decision}", approval_id, exc) from exc
    return _ok(request, f"approvals.agent_tools.{decision}", approval_id, result)
