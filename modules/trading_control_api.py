"""Core proxy for Cloud's governed trading control surface.

Cloud refuses control requests without a service token, and the browser must
never hold one. Core is the trusted local process: the desktop/mirror calls
these routes (guarded by Core's own control guard), and Core forwards to the
loopback Cloud with the token read from the server environment. The token is
never returned, logged or written into a response.
"""

from __future__ import annotations

import os
from typing import Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request

from modules import control_api as control

router = APIRouter(prefix="/api/trading/governed", tags=["trading-governed"])

TOKEN_ENVS = ("NIBLIT_TRADING_SERVICE_TOKEN", "NIBLIT_SERVICE_TOKEN")
CLOUD_URL_ENV = "NIBLIT_CLOUD_SERVER_URL"
DEFAULT_CLOUD = "http://127.0.0.1:8791"


def cloud_post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    """POST one JSON request to Cloud with the local service identity."""
    base = _cloud_base()
    token = _service_token()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        with httpx.Client(timeout=60.0, trust_env=False, follow_redirects=False) as client:
            response = client.post(base + path, json=body, headers=headers)
    except httpx.HTTPError as exc:
        raise HTTPException(
            503,
            detail={"code": "governed_control_unavailable", "detail": "Cloud governance is unreachable."},
        ) from exc
    if response.status_code >= 400:
        detail: Any = {"code": f"governed_control_http_{response.status_code}"}
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("detail") is not None:
                detail = payload["detail"]
        except ValueError:
            pass
        raise HTTPException(response.status_code, detail=detail)
    try:
        result = response.json()
    except ValueError as exc:
        raise HTTPException(502, detail={"code": "governed_control_invalid_response"}) from exc
    if not isinstance(result, dict):
        raise HTTPException(502, detail={"code": "governed_control_invalid_response"})
    result["proxied_by"] = "niblit-core"
    result.pop("token", None)
    result.pop("service_token", None)
    return result


def _cloud_base() -> str:
    raw = (os.getenv(CLOUD_URL_ENV) or DEFAULT_CLOUD).strip().rstrip("/")
    parts = urlsplit(raw)
    if parts.scheme != "http" or parts.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise HTTPException(
            503,
            detail={
                "code": "governed_control_misconfigured",
                "detail": "Cloud must be a loopback http origin for governed control.",
            },
        )
    return raw


def _service_token() -> str:
    for name in TOKEN_ENVS:
        value = (os.getenv(name) or "").strip()
        if len(value) >= 24:
            return value
    raise HTTPException(
        503,
        detail={
            "code": "governed_control_not_configured",
            "detail": "No Cloud service token is configured on this Core; governed control is unavailable.",
        },
    )


def _forward(method: str, path: str, *, body: dict[str, Any] | None = None) -> dict[str, Any]:
    base = _cloud_base()
    token = _service_token()
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        with httpx.Client(timeout=20.0, trust_env=False, follow_redirects=False) as client:
            response = client.request(
                method,
                base + path,
                json=body if method != "GET" else None,
                headers=headers,
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            503,
            detail={"code": "governed_control_unavailable", "detail": "Cloud governance is unreachable."},
        ) from exc

    if response.status_code >= 400:
        detail: Any = {"code": f"governed_control_http_{response.status_code}"}
        try:
            payload = response.json()
            if isinstance(payload, dict) and payload.get("detail") is not None:
                detail = payload["detail"]
        except ValueError:
            pass
        raise HTTPException(response.status_code, detail=detail)

    try:
        result = response.json()
    except ValueError as exc:
        raise HTTPException(502, detail={"code": "governed_control_invalid_response"}) from exc
    if not isinstance(result, dict):
        raise HTTPException(502, detail={"code": "governed_control_invalid_response"})
    result["proxied_by"] = "niblit-core"
    # Defence in depth: a governed response never carries authority material.
    result.pop("token", None)
    result.pop("service_token", None)
    return result


@router.get("/mode")
def governed_mode(request: Request) -> dict[str, Any]:
    control.guard(request)
    return _forward("GET", "/trading/governed/mode")


@router.get("/readiness")
def governed_readiness(request: Request) -> dict[str, Any]:
    control.guard(request)
    return _forward("GET", "/trading/governed/readiness")


@router.post("/mode")
def governed_set_mode(body: dict[str, Any], request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    mode = str(body.get("mode") or "").strip().lower()
    if mode not in {"paper", "demo", "live"}:
        raise HTTPException(400, detail={"code": "mode_invalid"})
    payload = {"mode": mode, "confirm_live": bool(body.get("confirm_live", False)),
               "actor": control._actor(request)}
    result = _forward("POST", "/trading/governed/mode", body=payload)
    control.audit(request, "trading.governed.mode", mode, "ok", {"persisted": result.get("persisted")})
    return result


@router.post("/approval")
def governed_approval(body: dict[str, Any], request: Request) -> dict[str, Any]:
    """Issue the broker-ticket approval in Core; Cloud cannot mint authority."""
    from modules.executor_api import ExecutorAuthorityError, issue_approval, require_operator_approval_auth
    require_operator_approval_auth(request)
    supplied = body.get("ticket")
    if not isinstance(supplied, dict):
        order_request = body.get("order_request")
        if not isinstance(order_request, dict) or not order_request:
            raise HTTPException(422, detail={"code": "order_request_required"})
        supplied = {
            "symbol": order_request.get("symbol"),
            "side": order_request.get("side") or order_request.get("type"),
            "volume": order_request.get("volume"),
            "price": order_request.get("price"),
            "sl": order_request.get("sl", order_request.get("stop_loss")),
            "tp": order_request.get("tp", order_request.get("take_profit")),
            "executing_identity": body.get("executing_identity"),
        }
    action_digest = str(body.get("action_digest") or "").strip()
    timeframe = str(body.get("timeframe") or "").strip()
    trace_id = str(body.get("trace_id") or "").strip()
    if not trace_id:
        raise HTTPException(422, detail={"code": "trace_id_required"})
    if str(body.get("environment") or "demo").strip().lower() != "demo":
        raise HTTPException(403, detail={"code": "demo_only_executor_approval"})
    from modules.executor_api import ExecutorAuthorityError, issue_approval
    try:
        result = issue_approval(
            ticket_payload=supplied,
            trace_id=trace_id,
            ttl_seconds=int(body.get("ttl_seconds", 120)),
        )
    except ExecutorAuthorityError as exc:
        raise HTTPException(422, detail={"code": exc.code, "detail": exc.detail}) from exc
    # The operator's action digest and timeframe travel with the approval, so the
    # caller can hand both to Cloud dispatch unchanged.
    result["action_digest"] = action_digest
    result["timeframe"] = timeframe
    control.audit(request, "trading.governed.approval", supplied.get("symbol", ""), "issued",
                  {"approval_id": result.get("approval_id"), "trace_id": trace_id,
                   "binding_digest": result.get("binding_digest"),
                   "action_digest": action_digest, "timeframe": timeframe})
    return result


@router.post("/dispatch")
def governed_dispatch(body: dict[str, Any], request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    order_request = body.get("order_request")
    if not isinstance(order_request, dict) or not order_request:
        raise HTTPException(422, detail={"code": "order_request_required"})
    trace_id = str(body.get("trace_id") or "").strip()
    approval_id = str(body.get("approval_id") or "").strip()
    ticket = body.get("ticket")
    if not isinstance(ticket, dict):
        ticket = {
            "symbol": order_request.get("symbol"),
            "side": order_request.get("side") or order_request.get("type"),
            "volume": order_request.get("volume"),
            "price": order_request.get("price"),
            "sl": order_request.get("sl", order_request.get("stop_loss")),
            "tp": order_request.get("tp", order_request.get("take_profit")),
            "executing_identity": body.get("executing_identity"),
        }
    if not trace_id or not approval_id:
        raise HTTPException(422, detail={"code": "trace_id_and_core_approval_required"})
    if str(body.get("environment") or "demo").strip().lower() != "demo":
        raise HTTPException(403, detail={"code": "demo_only_executor_dispatch"})
    payload = {
        "environment": "demo",
        "approval_id": approval_id,
        "order_request": order_request,
        "ticket": ticket,
        "trace_id": trace_id,
        "executing_identity": str(ticket.get("executing_identity") or ""),
        "actor": control._actor(request),
        # Cloud binds its view evidence to these two values. Dropping them here
        # left the Cloud unable to match the approval it is asked to honour.
        "action_digest": str(body.get("action_digest") or "").strip(),
        "timeframe": str(body.get("timeframe") or "").strip(),
    }
    result = _forward("POST", "/trading/governed/dispatch", body=payload)
    control.audit(request, "trading.governed.dispatch", order_request.get("symbol", ""),
                  "dispatched" if result.get("dispatched") else "refused",
                  {"approval_id": approval_id, "trace_id": trace_id,
                   "action_digest": payload["action_digest"],
                   "timeframe": payload["timeframe"]})
    return result
