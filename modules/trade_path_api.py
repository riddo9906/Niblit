"""Core routes for the one thin trade path and its explicit live switch."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from modules import control_api, trade_path

router = APIRouter(prefix="/api/trading/trade", tags=["trade-path"])


class PreviewIn(BaseModel):
    environment: str = Field(default="demo", max_length=10)
    symbol: str = Field(min_length=1, max_length=40)
    side: str = Field(min_length=3, max_length=10)
    volume: float = Field(gt=0)
    stop_loss: float | None = None
    take_profit: float | None = None


class ConfirmIn(BaseModel):
    ticket_id: str = Field(default="", max_length=200)
    approval_id: str = Field(default="", max_length=200)
    action_digest: str = Field(default="", max_length=128)
    approve: bool = False
    note: str = Field(default="", max_length=500)


class LiveSwitchIn(BaseModel):
    enabled: bool = False
    confirm: str = Field(default="", max_length=80)


def _fail(request: Request, action: str, code: str, detail: str, status: int) -> HTTPException:
    control_api.audit(request, action, "trade", "refused", {"code": code, "detail": detail})
    return HTTPException(status, detail={"code": code, "detail": detail})


def _ok(request: Request, action: str, target: str, result: dict[str, Any]) -> dict[str, Any]:
    recorded = control_api.audit(request, action, target, "ok", {
        "ticket_id": result.get("ticket_id"),
        "environment": result.get("environment"),
        "dispatched": result.get("dispatched"),
        "trace_id": result.get("trace_id"),
    })
    return {**result, "audit_recorded": bool(recorded)}


@router.get("/status")
def trade_status(request: Request) -> dict[str, Any]:
    control_api.guard(request)
    return trade_path.live_status()


@router.post("/preview")
def trade_preview(payload: PreviewIn, request: Request) -> dict[str, Any]:
    control_api.guard(request, mutation=True)
    body = payload.model_dump(exclude_none=True)
    try:
        result = trade_path.preview(body)
    except trade_path.TradePathError as exc:
        raise _fail(request, "trading.trade.preview", exc.code, exc.detail, exc.status) from exc
    control_api.audit(request, "trading.trade.preview", str(body.get("symbol") or ""), "issued", {
        "ticket_id": result.get("ticket_id"),
        "environment": result.get("environment"),
        "action_digest": result.get("action_digest"),
    })
    return result


@router.post("/confirm")
def trade_confirm(payload: ConfirmIn, request: Request) -> dict[str, Any]:
    control_api.guard(request, mutation=True)
    ticket_id = payload.ticket_id or payload.approval_id
    actor = control_api._actor(request)
    try:
        result = trade_path.confirm(
            ticket_id,
            expected_action_digest=payload.action_digest,
            approve=payload.approve,
            actor=actor,
        )
    except trade_path.TradePathError as exc:
        raise _fail(request, "trading.trade.confirm", exc.code, exc.detail, exc.status) from exc
    return _ok(request, "trading.trade.confirm", ticket_id or "trade", result)


@router.post("/deny")
def trade_deny(payload: ConfirmIn, request: Request) -> dict[str, Any]:
    control_api.guard(request, mutation=True)
    ticket_id = payload.ticket_id or payload.approval_id
    actor = control_api._actor(request)
    try:
        result = trade_path.deny(
            ticket_id,
            expected_action_digest=payload.action_digest,
            note=payload.note,
            actor=actor,
        )
    except trade_path.TradePathError as exc:
        raise _fail(request, "trading.trade.deny", exc.code, exc.detail, exc.status) from exc
    return _ok(request, "trading.trade.deny", ticket_id or "trade", result)


@router.post("/live/switch")
def trade_live_switch(payload: LiveSwitchIn, request: Request) -> dict[str, Any]:
    control_api.guard(request, mutation=True)
    actor = control_api._actor(request)
    try:
        state = trade_path.set_live_enabled(payload.enabled, confirm=payload.confirm, actor=actor)
    except trade_path.TradePathError as exc:
        raise _fail(request, "trading.trade.live_switch", exc.code, exc.detail, exc.status) from exc
    control_api.audit(request, "trading.trade.live_switch", "live", "ok", {
        "enabled": state.get("enabled"), "set_by": state.get("set_by"),
    })
    return state
