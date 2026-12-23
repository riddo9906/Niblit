"""Niblit mobile control service: loopback-only, Client-Portal-authenticated.

Runs as a second FastAPI listener *inside* packaged niblit.exe when Core API
starts. A private TLS/Tailscale proxy may forward to 127.0.0.1:8214.
Never exposes raw Core API, arbitrary shell commands or funded trading.
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Literal
import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from modules.runtime_doctor import system_doctor, reconcile_cloud_identity

from modules.mobile_portal_session import (
    portal_login, portal_logout, portal_session, portal_signup,
)

app = FastAPI(title="Niblit private Android gateway", docs_url=None,
              redoc_url=None, openapi_url=None)
from modules.loopback_guard import LoopbackOnlyMiddleware, is_loopback_host as _is_loopback_host
app.add_middleware(LoopbackOnlyMiddleware)
OWNER_ROLES = frozenset({"owner", "admin", "administrator", "superadmin"})
CLOUD_SERVER_URL = os.getenv("NIBLIT_CLOUD_SERVER_URL", "http://127.0.0.1:8791").rstrip("/")
MOBILE_MODEL_ALLOWLIST = frozenset({"qwen2.5-0.5b", "qwen2.5-coder-3b"})
ALLOWED_SYMBOLS = frozenset({"ETHUSDm", "BTCUSDm", "EURUSD", "EURUSDm"})


def require_local(request: Request):
    if request.client is None or not _is_loopback_host(request.client.host):
        raise HTTPException(403, {"error": "loopback_required", "detail": "Use the private TLS mobile proxy"})


def authorized(request: Request, authorization: str | None, *, control=False) -> dict:
    require_local(request)
    account = portal_session(authorization)
    if control and account.get("role", "").lower() not in OWNER_ROLES:
        raise HTTPException(403, "Client Portal administrator role required for trading controls")
    return account


def core_url() -> str:
    value = os.getenv("NIBLIT_API_PORT", "5000")
    if not value.isascii() or not value.isdigit() or not 1024 <= int(value) <= 65535:
        raise HTTPException(503, "Core API port unavailable")
    return f"http://127.0.0.1:{int(value)}"



def cloud_json(path: str, *, body: dict | None = None) -> dict:
    """Call only the fixed loopback Cloud inference and catalog routes."""
    if path not in {"/health", "/v1/models", "/v1/models/detail", "/v1/runtime/model/active", "/v1/chat/completions"}:
        raise HTTPException(500, "Cloud route is not permitted on the mobile surface")
    with httpx.Client(timeout=240 if path.endswith("chat/completions") else 8,
                      trust_env=False, follow_redirects=False) as client:
        try:
            if body is None:
                response = client.get(CLOUD_SERVER_URL + path)
            else:
                response = client.post(CLOUD_SERVER_URL + path, json=body)
            response.raise_for_status()
            result = response.json()
            if not isinstance(result, dict):
                raise HTTPException(502, "Invalid Cloud response")
            return result
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            raise HTTPException(code if code in (400, 401, 403, 409, 422, 429, 503) else 502,
                                "Niblit Cloud declined the inference request") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(503, "Niblit Cloud inference is unavailable") from exc
def core_json(path: str, *, body: dict | None = None) -> dict:
    # Only fixed routes authored below. No user-supplied API path.
    with httpx.Client(timeout=30, trust_env=False, follow_redirects=False) as client:
        try:
            if body is None:
                r = client.get(core_url() + path)
            else:
                # Operator nonce is exclusively obtained on local loopback and never
                # returned to the mobile client.
                session = client.get(core_url() + "/api/trading/sessions")
                session.raise_for_status()
                nonce = session.json().get("operator_nonce")
                if not isinstance(nonce, str) or len(nonce) < 20:
                    raise HTTPException(503, "Core operator session unavailable")
                r = client.post(core_url() + path, json=body,
                                headers={"Origin":core_url(), "x-niblit-trading-nonce":nonce})
            r.raise_for_status()
            result = r.json()
            if not isinstance(result, dict):
                raise HTTPException(502, "Invalid Core response")
            return result
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            raise HTTPException(code if code in (400, 401, 403, 404, 409, 422, 429, 503) else 502,
                                "Niblit Core declined the requested operation") from exc
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise HTTPException(503, "Niblit Core is unavailable") from exc


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=80, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=12, max_length=256)


class Signup(Credentials):
    shared_workspace_acknowledged: bool = False


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: Literal["system","user","assistant"]
    content: str = Field(min_length=1, max_length=6000)


class Chat(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    messages: list[ChatMessage] = Field(min_length=1, max_length=12)
    max_tokens: int = Field(default=384, ge=1, le=768)


class DemoConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    symbol: Literal["ETHUSDm","BTCUSDm","EURUSD","EURUSDm"]
    minutes: int = Field(ge=15, le=240)
    volume_lots: float = Field(gt=0, le=.10)
    max_trades: int = Field(ge=1, le=10)
    max_positions: int = Field(ge=1, le=5)
    risk_pct: float = Field(gt=0, le=.25)
    risk_cash: float = Field(gt=0, le=25)


class Activation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(min_length=32,max_length=32,pattern=r"^[0-9a-f]{32}$")
    spec_hash: str = Field(min_length=16,max_length=128)


class StopSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = Field(default=None,max_length=64)


class StackApprovalDecision(BaseModel):
    model_config = ConfigDict(extra = "forbid")
    approve: bool
    note: str = Field(default="", max_length=500)


def stack_core_call(path: str, *, body: dict | None = None, timeout: float = 30.0) -> tuple[int, dict]:
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        try:
            if body is None:
                r = client.get(core_url() + path)
            else:
                r = client.post(core_url() + path, json=body)
            try:
                data = r.json()
            except ValueError:
                data = {"error": "invalid_core_response"}
            return r.status_code, data if isinstance(data, dict) else {"data": data}
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Niblit Core is unavailable") from exc


class DoctorRepair(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["reconcile-cloud-identity"]


def validated_scope(body: DemoConfiguration) -> dict:
    # Broker precision, minimum step and cumulative risk are also checked
    # downstream by Core's native MT5 session review.
    return {
        "adapter":"mt5", "symbol":body.symbol, "seconds":body.minutes * 60,
        "limits":{
            "max_volume":body.volume_lots,
            "max_entries":body.max_trades,
            "max_positions":body.max_positions,
            "risk_fraction":body.risk_pct / 100.0,
            "risk_cash":body.risk_cash,
        },
    }


@app.get("/mobile/stack/status")
def mobile_stack_status(request: Request, authorization: str | None = Header(default=None)):
    authorized(request, authorization)
    sc, status = stack_core_call("/api/stack/status")
    ac, approvals = stack_core_call("/api/stack/apps/approvals?state=pending")
    return {"ok": sc == 200,
            "status": status if sc == 200 else {"error": "core_status_unavailable", "code": sc},
            "approvals": approvals if ac == 200 else {"error": "core_approvals_unavailable", "code": ac}}


@app.get("/mobile/approvals")
def mobile_approvals(request: Request, state: str = "pending", authorization: str | None = Header(default=None)):
    authorized(request, authorization)
    if state not in ("pending", "all"):
        state = "pending"
    code, data = stack_core_call("/api/stack/apps/approvals?state=" + state)
    return JSONResponse(data, status_code=code)


@app.post("/mobile/approvals/{request_id}/decision")
def mobile_approval_decision(request_id: str, body: StackApprovalDecision, request: Request,
                             authorization: str | None = Header(default=None)):
    user = authorized(request, authorization, control=True)
    if len(request_id) > 40 or not request_id.startswith("req-"):
        raise HTTPException(400, "Invalid approval request id")
    username = str(user.get("username") or user.get("name") or "operator")
    code, data = stack_core_call(
        f"/api/stack/apps/approvals/{request_id}/decision",
        body={"approve": body.approve, "approver": "operator." + username[:60],
              "channel": "phone", "note": body.note})
    return JSONResponse(data, status_code=code)


@app.get("/mobile/health")
def health(request:Request):
    require_local(request)
    return {"status":"ok", "service":"niblit-mobile-in-core", "binding":"127.0.0.1",
            "core_port":int(os.getenv("NIBLIT_API_PORT", "5000"))}


@app.post("/mobile/signup", status_code=202)
def signup(body:Signup,request:Request):
    require_local(request)
    return portal_signup(body.username,body.password,body.shared_workspace_acknowledged)


@app.post("/mobile/login")
def login(body:Credentials,request:Request):
    require_local(request)
    return portal_login(body.username,body.password)


@app.get("/mobile/me")
def me(request:Request,authorization:str|None=Header(default=None)):
    return authorized(request,authorization)


@app.post("/mobile/logout")
def logout(request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization)
    return portal_logout(authorization)


@app.get("/mobile/system")
def system(request:Request,authorization:str|None=Header(default=None)):
    user=authorized(request,authorization)
    try:
        status=core_json("/health")
        core_online=True
    except HTTPException:
        status={}
        core_online=False
    try:
        cloud=cloud_json("/health")
        cloud_online=cloud.get("status")=="ready"
    except HTTPException:
        cloud={}
        cloud_online=False
    return {"core_online":core_online,"cloud_online":cloud_online,
            "inference_ready":bool(cloud.get("inference_ready",cloud_online)),
            "runtime":"native-windows-vulkan","service":"niblit-mobile-gateway",
            "role":user.get("role","viewer"),
            "demo_controls_available":user.get("role","").lower() in OWNER_ROLES,
            "core_health":status.get("status","unavailable"),
            "cloud_health":cloud.get("status","unavailable")}


@app.get("/mobile/doctor")
def mobile_doctor(request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization)
    try:
        return system_doctor()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(503,"Niblit runtime doctor is unavailable") from exc


@app.post("/mobile/doctor/repair")
def mobile_doctor_repair(body:DoctorRepair,request:Request,
                         authorization:str|None=Header(default=None)):
    authorized(request,authorization,control=True)
    if body.action != "reconcile-cloud-identity":
        raise HTTPException(400,"Repair action is not permitted")
    try:
        result=reconcile_cloud_identity()
        return {"status":"repaired","action":result["action"],
                "restarted":False,"cloud":result["cloud"],"doctor":system_doctor()}
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        raise HTTPException(409,"The requested safe runtime repair could not be verified") from exc

@app.get("/mobile/models")
def models(request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization)
    detail=cloud_json("/v1/models/detail")
    active=cloud_json("/v1/runtime/model/active").get("active_model")
    rows=[]
    for item in detail.get("models",[]):
        if not isinstance(item,dict):
            continue
        model_id=item.get("id")
        if isinstance(model_id,str) and model_id in MOBILE_MODEL_ALLOWLIST:
            rows.append({"id":model_id,"object":"model","loaded":bool(item.get("loaded")) or model_id==active})
    return {"object":"list","data":rows,"providers":detail.get("providers",{}),
            "runtime_profile":"native-windows-vulkan"}

@app.post("/mobile/chat")
def chat(body:Chat,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization)
    if body.model not in MOBILE_MODEL_ALLOWLIST:
        raise HTTPException(400,"Model is not permitted on the native mobile inference surface")
    detail=cloud_json("/v1/models/detail")
    active=cloud_json("/v1/runtime/model/active").get("active_model")
    loaded={item.get("id") for item in detail.get("models",[])
            if isinstance(item,dict) and item.get("loaded") is True}
    if isinstance(active,str) and active:
        loaded.add(active)
    if body.model not in loaded:
        raise HTTPException(409,"Selected native model is not currently loaded on desktop Cloud")
    result=cloud_json("/v1/chat/completions",body={
        "model":body.model,
        "messages":[message.model_dump() for message in body.messages],
        "max_tokens":body.max_tokens,
        "stream":False,
        "temperature":0.2,
    })
    choices=result.get("choices")
    if result.get("model") not in (None,body.model) or not isinstance(choices,list) or not choices:
        raise HTTPException(502,"Cloud response did not match the requested model")
    message=(choices[0] or {}).get("message",{}) if isinstance(choices[0],dict) else {}
    answer=message.get("content") if isinstance(message,dict) else None
    if not isinstance(answer,str) or not answer.strip():
        raise HTTPException(502,"Cloud returned no assistant content")
    model_data=result.get("niblit_model") if isinstance(result.get("niblit_model"),dict) else {}
    manifest=model_data.get("model_manifest") if isinstance(model_data.get("model_manifest"),dict) else {}
    runtime=model_data.get("runtime_descriptor") if isinstance(model_data.get("runtime_descriptor"),dict) else {}
    engine=runtime.get("engine") if isinstance(runtime.get("engine"),dict) else {}
    return {"model":body.model,
            "choices":[{"message":{"role":"assistant","content":answer}}],
            "niblit_model":{"model_id":body.model,"manifest_id":manifest.get("manifest_id"),
                            "runtime_profile":"native-windows-vulkan","engine":engine.get("backend")}}

@app.get("/mobile/observations")
def observations(request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization)
    status=core_json("/api/trading/sessions")
    rows=[]
    for row in status.get("observers",[])[:50]:
        if not isinstance(row,dict):continue
        assessment=row.get("assessment") or {}
        rows.append({
            "adapter":str(row.get("adapter",""))[:24],
            "symbol":str(row.get("symbol",""))[:80],
            "running":row.get("running") is True,
            "side":assessment.get("side","wait") if isinstance(assessment,dict) else "wait",
            "error":str(row.get("error") or "")[:160],
        })
    return {"observers":rows,"execution_available":False}


@app.get("/mobile/trading/sessions")
def sessions(request:Request,authorization:str|None=Header(default=None)):
    user=authorized(request,authorization)
    raw=core_json("/api/trading/sessions")
    active=[{"id":x.get("id"),"state":x.get("state"),"expires":x.get("expires"),
             "adapter":(x.get("spec") or {}).get("adapter"),
             "symbol":(x.get("spec") or {}).get("symbol"),
             "duration_seconds":(x.get("spec") or {}).get("seconds")}
            for x in raw.get("sessions",[])[:30] if isinstance(x,dict)]
    positions=[{"symbol":x.get("symbol"),"state":x.get("state"),"action":x.get("action"),
                "updated":x.get("updated")} for x in raw.get("orders",[])[:40]
               if isinstance(x,dict) and x.get("adapter")=="mt5"]
    return {"sessions":active,"orders":positions,"real_money_enabled":False,
            "can_control_demo":user.get("role","").lower() in OWNER_ROLES}


@app.post("/mobile/trading/readiness")
def readiness(body:DemoConfiguration,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization,control=True)
    review=core_json("/api/trading/sessions/readiness",body=validated_scope(body))
    return {"activation_eligible":review.get("activation_eligible",False),
            "blockers":[{"code":str(x.get("code",""))[:64],
                         "reason":str(x.get("reason",""))[:240]}
                        for x in review.get("blockers",[]) if isinstance(x,dict)],
            "requested":body.model_dump(),"execution_performed":False}


@app.post("/mobile/trading/propose")
def propose(body:DemoConfiguration,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization,control=True)
    raw=core_json("/api/trading/sessions/propose",body=validated_scope(body))
    return {"id":raw.get("id"),"spec_hash":raw.get("spec_hash"),"state":raw.get("state"),
            "symbol":(raw.get("spec") or {}).get("symbol"),"duration_seconds":(raw.get("spec") or {}).get("seconds"),
            "execution_performed":False}


@app.post("/mobile/trading/activate")
def activate(body:Activation,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization,control=True)
    raise HTTPException(403, detail={
        "code": "signed_p256_demo_approval_required",
        "detail": "Demo activation is unavailable until Core consumes an expiring, single-use P-256 TRADING_DEMO_DISPATCH approval.",
        "backend_default": "paper", "dispatched": False,
    })


@app.post("/mobile/trading/stop")
def stop(body:StopSession,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization,control=True)
    raw=core_json("/api/trading/sessions/stop",body={"id":body.id})
    return {"state":raw.get("state"),"observation_continues":raw.get("observation_continues",False)}


@app.get("/mobile/apk")
def apk(request:Request):
    require_local(request)
    apk_path=Path(os.getenv("NIBLIT_MOBILE_APK_PATH", r"D:\NiblitAIOS\releases\mobile\NiblitAIOS-Android-v0.5.5-r53-debug.apk"))
    if not apk_path.is_file(): raise HTTPException(503,"Mobile APK not yet built")
    return FileResponse(apk_path, filename=apk_path.name,
                        media_type="application/vnd.android.package-archive",
                        headers={"Cache-Control":"no-store","X-Content-Type-Options":"nosniff"})


# --------------------------------------------------------------------------- #
# R24 multi-venue operator surface. Android never holds broker/exchange
# credentials and never talks to a venue directly: every call is authenticated
# here and forwarded to Core's governed /api/venues surface on loopback.
# --------------------------------------------------------------------------- #
VENUE_SYMBOLS = frozenset({"BTCUSDm", "ETHUSDm", "XAUUSDm", "EURUSDm"})


def venue_proxy(request: Request, path: str, *, method: str = "GET",
                body: dict | None = None, control: bool = False) -> dict:
    require_local(request)
    account = authorized(request, request.headers.get("authorization"), control=control)
    if not path.startswith("/api/venues"):
        raise HTTPException(500, "Venue proxy path rejected")
    with httpx.Client(timeout=45, trust_env=False, follow_redirects=False) as client:
        try:
            if method == "GET":
                response = client.get(core_url() + path)
            else:
                response = client.request(method, core_url() + path, json=body or {})
        except httpx.HTTPError as exc:
            raise HTTPException(503, f"Core venue service unreachable: {type(exc).__name__}") from exc
    if response.status_code >= 400:
        detail = "venue request rejected"
        try:
            payload = response.json()
            detail = payload.get("detail", detail) if isinstance(payload, dict) else detail
        except ValueError:
            pass
        raise HTTPException(response.status_code, detail)
    data = response.json()
    if isinstance(data, dict):
        data["operator"] = {"account_id": account.get("account_id"),
                            "role": account.get("role"), "via": "mobile_gateway"}
    return data


@app.get("/mobile/venues/overview")
def mobile_venue_overview(request: Request):
    """Account-safe venue summary: no credentials, no broker identifiers."""
    data = venue_proxy(request, "/api/venues/overview")
    mt5 = data.get("venues", {}).get("mt5", {})
    for key in ("server", "adapter_url"):
        mt5.pop(key, None)
    return data


@app.get("/mobile/venues/mt5/market")
def mobile_venue_market(request: Request, symbol: str = "BTCUSDm",
                        timeframe: str = "M15", count: int = 60):
    if symbol not in VENUE_SYMBOLS:
        raise HTTPException(400, "Symbol not permitted on the mobile venue surface")
    count = max(10, min(count, 200))
    return venue_proxy(request, f"/api/venues/mt5/market?symbol={symbol}"
                                f"&timeframe={timeframe}&count={count}")


@app.get("/mobile/venues/mt5/positions")
def mobile_venue_positions(request: Request):
    return venue_proxy(request, "/api/venues/mt5/positions")


@app.get("/mobile/venues/mt5/intents")
def mobile_venue_intents(request: Request):
    return venue_proxy(request, "/api/venues/mt5/intents?limit=20")


@app.post("/mobile/venues/mt5/intents")
async def mobile_venue_create_intent(request: Request):
    body = await request.json()
    return venue_proxy(request, "/api/venues/mt5/intents", method="POST", body=body, control=True)


@app.post("/mobile/venues/mt5/intents/{intent_id}/approve")
def mobile_venue_approve_intent(intent_id: str, request: Request):
    if not intent_id.startswith("ti_") or len(intent_id) > 40:
        raise HTTPException(400, "Invalid intent reference")
    authorized(request, request.headers.get("authorization"), control=True)
    raise HTTPException(403, detail={
        "code": "signed_p256_demo_approval_required",
        "detail": "Plan-hash approval is not dispatch authority; Core requires a signed, single-use P-256 demo-dispatch approval.",
        "backend_default": "paper", "dispatched": False,
    })


@app.post("/mobile/venues/mt5/intents/{intent_id}/execute")
def mobile_venue_execute_intent(intent_id: str, request: Request):
    if not intent_id.startswith("ti_") or len(intent_id) > 40:
        raise HTTPException(400, "Invalid intent reference")
    authorized(request, request.headers.get("authorization"), control=True)
    raise HTTPException(403, detail={
        "code": "signed_p256_demo_approval_required",
        "detail": "Mobile demo dispatch is blocked until the exact intent, account, adapter, and arguments are bound to a consumed P-256 approval.",
        "backend_default": "paper", "dispatched": False,
    })


def protected_broker_tickets() -> frozenset[str]:
    """The protected broker tickets, read from Core's own authority.

    The gateway keeps no copy of a ticket number. Core supplies the set. When
    Core supplies none, a position action is refused with a clear reason rather
    than allowed through.
    """
    from modules.market_api import protected_broker_ticket_ids

    tickets = protected_broker_ticket_ids()
    if not tickets:
        raise HTTPException(503, detail={
            "code": "protected_position_unknown",
            "detail": "Core did not report a protected broker position, so this position action is refused.",
            "backend_default": "paper", "dispatched": False,
        })
    return tickets


@app.post("/mobile/venues/mt5/positions/{ticket}/close")
def mobile_venue_close_position(ticket: int, request: Request):
    authorized(request, request.headers.get("authorization"), control=True)
    if str(ticket) in protected_broker_tickets():
        raise HTTPException(403, detail="Protected broker position is excluded from mobile controls")
    raise HTTPException(403, detail={
        "code": "signed_p256_demo_approval_required",
        "detail": "Position actions are blocked until Core consumes a signed, single-use P-256 approval bound to the exact position and action.",
        "backend_default": "paper", "dispatched": False,
    })


# --------------------------------------------------------------------------- #
# Authenticated Market Desk proxy. The Android app never calls Core's /market
# surface directly: Portal identity is checked here, then Core's own control
# guard is exercised over a loopback HTTP request. Only explicit routes below
# are reachable; no arbitrary path forwarding or broker credential passthrough.
# --------------------------------------------------------------------------- #
MARKET_READ_ROUTES = frozenset({
    "/market/overview", "/market/account", "/market/policy",
    "/market/policy/history", "/market/strategies", "/market/orders",
    "/market/positions", "/market/history", "/market/correlation",
    "/market/snapshot", "/market/exposure", "/market/evaluations",
    "/market/policies",
})
MARKET_CONTROL_ROUTES = {
    ("PUT", "/market/policy"),
    ("PATCH", "/market/strategies/{strategy_id}"),
    ("POST", "/market/observe"),
    ("POST", "/market/session/stop"),
}


def _mentions_protected(value, tickets: frozenset[str]) -> bool:
    text = str(value)
    return any(ticket in text for ticket in tickets)


def _market_has_protected_position(value, tickets: frozenset[str]) -> bool:
    if isinstance(value, dict):
        return any(_mentions_protected(key, tickets)
                   or _market_has_protected_position(item, tickets)
                   for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_market_has_protected_position(item, tickets) for item in value)
    return isinstance(value, (str, int)) and _mentions_protected(value, tickets)


def _market_filter_protected(value, tickets: frozenset[str] | None = None):
    if tickets is None:
        tickets = protected_broker_tickets()
    if isinstance(value, list):
        return [_market_filter_protected(item, tickets) for item in value
                if not _market_has_protected_position(item, tickets)]
    if isinstance(value, dict):
        if any(str(key).casefold() in {"ticket", "position_id", "position_ticket", "identifier"}
               and _mentions_protected(item, tickets) for key, item in value.items()):
            return None
        result = {}
        for key, item in value.items():
            if _mentions_protected(key, tickets) or (
                isinstance(item, (str, int)) and _mentions_protected(item, tickets)
            ):
                continue
            cleaned = _market_filter_protected(item, tickets)
            if cleaned is not None:
                result[key] = cleaned
        return result
    if isinstance(value, str) and _mentions_protected(value, tickets):
        return "[protected position redacted]"
    return value


def market_proxy(request: Request, path: str, *, method: str = "GET",
                 body: dict | None = None, strategy_id: str | None = None) -> dict:
    require_local(request)
    account = authorized(request, request.headers.get("authorization"),
                         control=(method, path) in MARKET_CONTROL_ROUTES
                         or path == "/market/strategies/{strategy_id}")
    if method == "GET":
        if path not in MARKET_READ_ROUTES:
            raise HTTPException(404, "Market route is not available on the mobile gateway")
    elif (method, path) not in MARKET_CONTROL_ROUTES and path != "/market/strategies/{strategy_id}":
        raise HTTPException(404, "Market control route is not available on the mobile gateway")
    target = path.format(strategy_id=strategy_id) if strategy_id else path
    headers = {
        "x-niblit-actor": str(account.get("name") or "mobile-operator")[:80],
        "x-niblit-portal-account": str(account.get("account_id") or "")[:80],
    }
    with httpx.Client(timeout=45, trust_env=False, follow_redirects=False) as client:
        try:
            response = client.request(
                method, core_url() + target,
                params=dict(request.query_params) if method == "GET" else None,
                json=body if method != "GET" else None,
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Core Market Desk is unavailable") from exc
    if response.status_code >= 400:
        detail = "Core Market Desk declined the request"
        try:
            payload = response.json()
            if isinstance(payload, dict):
                detail = payload.get("detail", detail)
        except ValueError:
            pass
        raise HTTPException(response.status_code, detail)
    try:
        result = response.json()
    except ValueError as exc:
        raise HTTPException(502, "Core Market Desk returned invalid JSON") from exc
    if not isinstance(result, dict):
        raise HTTPException(502, "Core Market Desk returned an invalid response")
    filtered = _market_filter_protected(result)
    filtered["operator"] = {
        "name": str(account.get("name") or "mobile-operator")[:80],
        "role": str(account.get("role") or "viewer")[:32],
        "via": "authenticated_mobile_gateway",
    }
    filtered["backend_default"] = "paper"
    filtered["dispatched"] = False
    return filtered


@app.get("/market/overview")
def mobile_market_overview(request: Request):
    return market_proxy(request, "/market/overview")


@app.get("/market/account")
def mobile_market_account(request: Request):
    return market_proxy(request, "/market/account")


@app.get("/market/policy")
def mobile_market_policy(request: Request):
    return market_proxy(request, "/market/policy")


@app.get("/market/policy/history")
def mobile_market_policy_history(request: Request):
    return market_proxy(request, "/market/policy/history")


@app.get("/market/strategies")
def mobile_market_strategies(request: Request):
    return market_proxy(request, "/market/strategies")


@app.get("/market/orders")
def mobile_market_orders(request: Request):
    return market_proxy(request, "/market/orders")


@app.get("/market/positions")
def mobile_market_positions(request: Request):
    return market_proxy(request, "/market/positions")


@app.get("/market/history")
def mobile_market_history(request: Request):
    return market_proxy(request, "/market/history")


@app.get("/market/correlation")
def mobile_market_correlation(request: Request):
    return market_proxy(request, "/market/correlation")


@app.get("/market/snapshot")
def mobile_market_snapshot(request: Request):
    return market_proxy(request, "/market/snapshot")


@app.get("/market/exposure")
def mobile_market_exposure(request: Request):
    return market_proxy(request, "/market/exposure")


@app.get("/market/evaluations")
def mobile_market_evaluations(request: Request):
    return market_proxy(request, "/market/evaluations")


@app.get("/market/policies")
def mobile_market_policies(request: Request):
    return market_proxy(request, "/market/policies")


@app.put("/market/policy")
async def mobile_market_update_policy(request: Request):
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Market policy body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(422, "Market policy body must be an object")
    return market_proxy(request, "/market/policy", method="PUT", body=body)


@app.patch("/market/strategies/{strategy_id}")
async def mobile_market_patch_strategy(strategy_id: str, request: Request):
    if not strategy_id or len(strategy_id) > 80 or not strategy_id.replace("-", "").replace("_", "").isalnum():
        raise HTTPException(422, "Invalid strategy identifier")
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Strategy patch body must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(422, "Strategy patch body must be an object")
    return market_proxy(request, "/market/strategies/{strategy_id}", method="PATCH",
                        body=body, strategy_id=strategy_id)


@app.post("/market/observe")
async def mobile_market_observe(request: Request):
    try:
        body = await request.json()
    except ValueError as exc:
        raise HTTPException(400, "Observation request must be JSON") from exc
    if not isinstance(body, dict):
        raise HTTPException(422, "Observation request must be an object")
    return market_proxy(request, "/market/observe", method="POST", body=body)


@app.post("/market/session/stop")
def mobile_market_stop(request: Request):
    return market_proxy(request, "/market/session/stop", method="POST", body={})


# ── Live Remote Desktop (through Core, under the same lease rules) ──────────
# The phone is a client of Core, not of the desktop app. It reads at observe
# level, and it needs a control lease before any input, exactly like the UI.
# The old path called the desktop app directly with the operator token; that was
# a second door with weaker locks and it is gone.
PHONE_TOKEN_FILE = Path(os.getenv(
    "NIBLIT_NDC_PHONE_TOKEN_FILE", r"D:\NiblitAIOS\runtime-state\ndc-phone.token"))


def core_live_url() -> str:
    return core_url() + "/api/ndc/live"


def _phone_headers() -> dict[str, str]:
    if not PHONE_TOKEN_FILE.is_file():
        raise HTTPException(503, "Phone client credential is unavailable")
    token = PHONE_TOKEN_FILE.read_text(encoding="utf-8").strip()
    if not token:
        raise HTTPException(503, "Phone client credential is empty")
    return {"Authorization": f"Bearer {token}"}


class DesktopControl(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=3, max_length=64)
    params: dict = Field(default_factory=dict)
    lease_id: str | None = Field(default=None, max_length=64)
    holder_id: str | None = Field(default=None, max_length=128)
    session_label: str | None = Field(default=None, max_length=128)


class LeaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(default="acquire", pattern="^(acquire|heartbeat|release)$")
    holder_id: str | None = Field(default=None, max_length=128)
    session_label: str | None = Field(default=None, max_length=128)
    lease_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="disconnect", max_length=64)


def _core_live_json(path: str, *, method: str = "GET", body: dict | None = None) -> Response:
    """Forward one fixed live route to Core with the phone identity.

    Core's status and its Retry-After are kept, so a refused view or a missing
    lease reads on the phone exactly as it reads on the desktop.
    """
    try:
        with httpx.Client(timeout=15, trust_env=False, follow_redirects=False) as client:
            r = client.request(method, core_live_url() + path, json=body, headers=_phone_headers())
            status = r.status_code
            content = r.content
            content_type = r.headers.get("content-type", "application/json")
            retry_after = r.headers.get("retry-after")
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Niblit Core live desktop path is unavailable") from exc
    headers = {"Retry-After": retry_after} if retry_after else {}
    try:
        data = json.loads(content) if content else None
    except ValueError:
        data = None
    if isinstance(data, (dict, list)):
        return JSONResponse(status_code=status, content=data, headers=headers)
    return Response(content=content, status_code=status, media_type=content_type, headers=headers)


@app.get("/mobile/desktop/state")
def mobile_desktop_state(request: Request, authorization: str | None = Header(default=None)):
    authorized(request, authorization, control=True)
    return _core_live_json("/state")


@app.get("/mobile/desktop/overlay")
def mobile_desktop_overlay(request: Request, authorization: str | None = Header(default=None)):
    authorized(request, authorization, control=True)
    return _core_live_json("/overlay")


@app.get("/mobile/desktop/frame")
def mobile_desktop_frame(
    request: Request,
    monitor: int = 0,
    max_width: int = 960,
    quality: int = 40,
    authorization: str | None = Header(default=None),
):
    authorized(request, authorization, control=True)
    try:
        with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
            r = client.get(
                core_live_url() + "/frame",
                params={"monitor": monitor, "max_width": max_width, "quality": quality},
                headers=_phone_headers(),
            )
            status = r.status_code
            content = r.content
            pass_headers = {
                k: v for k, v in r.headers.items()
                if k.lower().startswith("x-monitor-") or k.lower().startswith("x-capture-")
            }
    except httpx.HTTPError as exc:
        raise HTTPException(503, "Live view frame is unavailable") from exc
    if status >= 400:
        return Response(content=content, status_code=status, media_type="application/json")
    pass_headers["Cache-Control"] = "no-store"
    return Response(content=content, media_type="image/jpeg", headers=pass_headers)


@app.get("/mobile/desktop/live/stream")
async def mobile_desktop_live_stream(
    request: Request,
    monitor: int = 0,
    fps: int = 60,
    max_width: int = 960,
    quality: int = 40,
    holder_id: str | None = None,
    session_label: str | None = None,
    authorization: str | None = Header(default=None),
):
    """Carry the one live view to the phone.

    The view slot lives in Core and covers both viewers, so this request is
    refused with 429 and Retry-After when the desktop already holds the view.
    """
    # The portal session check is a blocking HTTP call. This route is async and
    # long-lived, so the check runs in a worker thread and never stalls the loop.
    # https://www.starlette.io/concurrency/
    from starlette.concurrency import run_in_threadpool

    await run_in_threadpool(authorized, request, authorization, control=True)
    client = httpx.AsyncClient(timeout=None, trust_env=False, follow_redirects=False)
    try:
        upstream = await client.send(
            client.build_request(
                "GET",
                core_live_url() + "/stream",
                params={
                    "monitor": monitor, "fps": fps, "max_width": max_width,
                    "quality": quality, "holder_id": holder_id,
                    "session_label": session_label,
                },
                headers=_phone_headers(),
            ),
            stream=True,
        )
    except httpx.HTTPError as exc:
        await client.aclose()
        raise HTTPException(503, "Live view stream is unavailable") from exc

    if upstream.status_code >= 400:
        try:
            content = await upstream.aread()
            content_type = upstream.headers.get("content-type", "application/json")
            retry_after = upstream.headers.get("retry-after")
        finally:
            await upstream.aclose()
            await client.aclose()
        headers = {"Retry-After": retry_after} if retry_after else {}
        try:
            data = json.loads(content) if content else None
        except ValueError:
            data = None
        if isinstance(data, (dict, list)):
            return JSONResponse(status_code=upstream.status_code, content=data, headers=headers)
        return Response(content=content, status_code=upstream.status_code,
                        media_type=content_type, headers=headers)

    async def frames():
        try:
            async for chunk in upstream.aiter_bytes():
                # The phone closing its view is a disconnect. Notice it here so
                # Core ends the session at once instead of after a silence.
                if await request.is_disconnected():
                    break
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        frames(),
        media_type=upstream.headers.get("content-type", "multipart/x-mixed-replace; boundary=frame"),
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@app.post("/mobile/desktop/lease")
def mobile_desktop_lease(
    body: LeaseRequest, request: Request, authorization: str | None = Header(default=None),
):
    authorized(request, authorization, control=True)
    return _core_live_json("/lease", method="POST", body=body.model_dump(exclude_none=True))


@app.get("/mobile/desktop/lease")
def mobile_desktop_lease_state(request: Request, authorization: str | None = Header(default=None)):
    authorized(request, authorization, control=True)
    return _core_live_json("/lease")


@app.get("/mobile/desktop/sessions")
def mobile_desktop_sessions(request: Request, authorization: str | None = Header(default=None)):
    authorized(request, authorization, control=True)
    return _core_live_json("/sessions?limit=25")


@app.post("/mobile/desktop/control")
def mobile_desktop_control(
    body: DesktopControl,
    request: Request,
    authorization: str | None = Header(default=None),
):
    authorized(request, authorization, control=True)
    return _core_live_json("/control", method="POST", body=body.model_dump(exclude_none=True))


def start_mobile_gateway(*,emit=print,port:int=8214):
    """Start packaged Portal + mobile API under the same desktop Core process."""
    import threading,uvicorn
    if os.getenv("NIBLIT_MOBILE_GATEWAY_AUTOSTART","0")!="1":
        return None
    if port!=8214: raise ValueError("Mobile port is fixed to private loopback 8214")
    # Restore only the approved Client Portal mail configuration in memory.
    mail_file=Path(r"D:\NiblitAIOS\config\client-portal\portal-mail.env")
    if mail_file.is_file():
        keys={"NIBLIT_PORTAL_ADMIN_EMAIL", "NIBLIT_PORTAL_SMTP_USERNAME",
              "NIBLIT_PORTAL_SMTP_HOST", "NIBLIT_PORTAL_SMTP_PORT",
              "NIBLIT_PORTAL_SMTP_PASSWORD_FILE", "NIBLIT_PORTAL_REVIEW_ORIGIN"}
        for line in mail_file.read_text(encoding="utf-8").splitlines():
            if "=" in line:
                key,value=line.split("=",1)
                if key in keys and value.strip():
                    os.environ.setdefault(key,value.strip())
    # A normal main niblit.exe boot now owns the Portal too; no extra Python
    # command or independently maintained mobile backend is needed.
    from modules.server_manager import create_app
    from modules.server_manager import ServerManager
    portal_db=Path(os.getenv("NIBLIT_PORTAL_DB_PATH",""))
    if not portal_db.is_file():
        raise RuntimeError("Original approved Client Portal database is missing")
    portal_app=create_app(manager=ServerManager(portal_db))
    portal=uvicorn.Server(uvicorn.Config(portal_app,host="127.0.0.1",port=8768,
                             log_level="warning",access_log=False,proxy_headers=False))
    portal_thread=threading.Thread(target=portal.run,name="NiblitClientPortal",daemon=True)
    portal_thread.start()
    server=uvicorn.Server(uvicorn.Config(app,host="127.0.0.1",port=port,
                              log_level="warning",access_log=False,proxy_headers=False))
    thread=threading.Thread(target=server.run,name="NiblitMobileGateway",daemon=True)
    thread.start()
    emit("Niblit Client Portal and Android gateway starting on private loopback")
    # A reference keeps the Portal server tied to this Core's lifecycle.
    server._niblit_portal_server=portal
    server._niblit_portal_thread=portal_thread
    return server,thread
