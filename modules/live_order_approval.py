"""Core-only live MT5 preflight, preview approval and confirm over the single LiveOrders."""
from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from modules import approval_authority

TOOL_NAME = "mt5.live_order_confirm"
WORKSPACE = "mt5-live-orders"
PRINCIPAL = "human.local_operator"
APPROVER_ROLE = "niblit.operator"
CHANNEL = "operator_ui"


class LiveApprovalError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def _orders():
    from modules import trading_session_api
    hosted = trading_session_api.hosted_market_desk()
    if hosted is None:
        raise LiveApprovalError("live_desk_unavailable", "Hosted market desk is not registered.")
    desk = hosted.instance()
    live = getattr(getattr(desk, "state", None), "mt5_live_orders", None)
    if live is None:
        raise LiveApprovalError("live_orders_unavailable", "LiveOrders is not mounted on the market desk.")
    return live


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _action_from_preview(preview: dict[str, Any]) -> dict[str, Any]:
    return {
        "tool": TOOL_NAME, "ticket": preview.get("ticket"),
        "intent": preview.get("intent"), "request": preview.get("request"),
        "review": preview.get("review"),
    }


def preview_digest(preview: dict[str, Any]) -> str:
    return approval_authority.canonical_action_digest(
        principal_id=PRINCIPAL, tool_name=TOOL_NAME, workspace_root=WORKSPACE,
        action=_action_from_preview(preview))


def _history() -> list[dict[str, Any]]:
    now = time.time()
    rows = approval_authority.approval_history(TOOL_NAME, limit=50)
    result = []
    for row in rows:
        item = dict(row)
        status = str(item.get("status") or "pending")
        if status == "pending" and item.get("consumed_at") is None and float(item.get("expires_at") or 0) <= now:
            status = "expired"
        item["effective_status"] = status
        result.append(item)
    return result


def status() -> dict[str, Any]:
    live = _orders()
    return {
        "live_enabled": bool(getattr(live, "live_enabled", False)),
        "live_status": live.status(),
        "demo_routes_unchanged": ["/api/mt5/preview", "/api/mt5/confirm"],
        "confirm_path": "core_approval_consume_then_live_orders_confirm",
        "approval_tool": TOOL_NAME,
        "pending_approvals": [r for r in _history() if r.get("effective_status") == "pending"],
        "checked_at": time.time(),
    }


def _find_pending(approval_id: str, digest: str) -> dict[str, Any]:
    for row in _history():
        if str(row.get("id") or "") == str(approval_id):
            if row.get("action_digest") != digest:
                raise LiveApprovalError("binding_mismatch", "Approval is not bound to this exact preview.")
            if row.get("effective_status") != "pending":
                raise LiveApprovalError("approval_not_pending", "Approval is already decided, consumed or expired.")
            return row
    raise LiveApprovalError("approval_unknown", "Approval record not found.")


def preview(body: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(body, dict):
        raise LiveApprovalError("preview_invalid", "Preview body must be an object.")
    allowed = {"action", "symbol", "side", "volume", "stop_loss", "take_profit", "position_ticket", "comment"}
    if set(body) - allowed:
        raise LiveApprovalError("preview_invalid", "Unexpected preview field.")
    live = _orders()
    result = live.preview(dict(body))
    ticket = str(result["ticket"])
    stored = live.ticket_review(ticket)
    if stored is None:
        raise LiveApprovalError("preview_missing", "Preview ticket was not stored.")
    action = _action_from_preview(stored)
    digest = preview_digest(stored)
    record = approval_authority.issue_approval(
        principal_id=PRINCIPAL, tool_name=TOOL_NAME, workspace_root=WORKSPACE,
        action=action, ttl_seconds=120,
    )
    return {
        "ticket": ticket, "review": result.get("review"), "expires_in": result.get("expires_in"),
        "preview": stored, "action_digest": digest,
        "approval": record, "approval_id": record.get("approval_id") if isinstance(record, dict) else None,
        "live_enabled": bool(getattr(live, "live_enabled", False)),
    }


def deny(approval_id: str, *, ticket_id: str = "", expected_action_digest: str = "", note: str = "") -> dict[str, Any]:
    live = _orders()
    preview_row = live.ticket_review(str(ticket_id or "")) if ticket_id else None
    if ticket_id and preview_row is None:
        raise LiveApprovalError("ticket_unknown", "Preview ticket not found.")
    digest = expected_action_digest
    if not digest and preview_row is not None:
        digest = preview_digest(preview_row)
    if not digest:
        raise LiveApprovalError("binding_missing", "Preview action digest is required.")
    if preview_row is None:
        raise LiveApprovalError("ticket_required", "A stored preview ticket is required to deny a live order.")
    action = _action_from_preview(preview_row)
    record = _find_pending(approval_id, digest)
    updated = approval_authority.deny_approval(
        approval_id=str(record["id"]), principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=WORKSPACE, action=action, denied_by=PRINCIPAL,
        denied_role=APPROVER_ROLE, channel=CHANNEL,
    )
    return {"approval": updated, "action_digest": digest, "sent": False}


def confirm(approval_id: str, ticket_id: str, *, expected_action_digest: str, note: str = "") -> dict[str, Any]:
    live = _orders()
    preview_row = live.ticket_review(str(ticket_id))
    if preview_row is None:
        raise LiveApprovalError("ticket_unknown", "Preview ticket not found.")
    rebuilt = preview_digest(preview_row)
    if not expected_action_digest or expected_action_digest != rebuilt:
        raise LiveApprovalError("binding_mismatch", "Stored preview does not match the approved action.")
    action = _action_from_preview(preview_row)
    record = _find_pending(approval_id, rebuilt)
    approval_authority.approve_approval(
        approval_id=str(record["id"]), principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=WORKSPACE, action=action, approved_by=PRINCIPAL,
        approver_role=APPROVER_ROLE, channel=CHANNEL,
    )
    consumed = approval_authority.consume_approval(
        approval_id=str(record["id"]), principal_id=PRINCIPAL, tool_name=TOOL_NAME,
        workspace_root=WORKSPACE, action=action,
    )
    if not consumed:
        raise LiveApprovalError("consume_refused", "Core approval could not be consumed; nothing was sent.")
    try:
        result = live.confirm(str(ticket_id))
    except Exception as exc:
        raise LiveApprovalError("live_confirm_failed", f"Core approval consumed; LiveOrders refused or failed: {type(exc).__name__}: {exc}") from exc
    return {"approval_id": str(record["id"]), "action_digest": rebuilt,
            "approval_consumed": True, "result": result}
