"""Niblit mobile control service: loopback-only, Client-Portal-authenticated.

Runs as a second FastAPI listener *inside* packaged niblit.exe when Core API
starts. A private TLS/Tailscale proxy may forward to 127.0.0.1:8214.
Never exposes raw Core API, arbitrary shell commands or funded trading.
"""
from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Literal
import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from modules.runtime_doctor import system_doctor, reconcile_cloud_identity

from modules.mobile_portal_session import (
    portal_login, portal_logout, portal_session, portal_signup,
)

app = FastAPI(title="Niblit private Android gateway", docs_url=None,
              redoc_url=None, openapi_url=None)
OWNER_ROLES = frozenset({"owner", "admin", "administrator", "superadmin"})
CLOUD_SERVER_URL = os.getenv("NIBLIT_CLOUD_SERVER_URL", "http://127.0.0.1:8791").rstrip("/")
MOBILE_MODEL_ALLOWLIST = frozenset({"qwen2.5-0.5b", "qwen2.5-coder-3b"})
ALLOWED_SYMBOLS = frozenset({"ETHUSDm", "BTCUSDm", "EURUSD", "EURUSDm"})


def require_local(request: Request):
    if request.client is None or request.client.host not in {"127.0.0.1", "::1", "testclient"}:
        raise HTTPException(403, "Use the private TLS mobile proxy")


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
    if path not in {"/health", "/v1/models", "/v1/models/detail", "/v1/chat/completions"}:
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
    rows=[]
    for item in detail.get("models",[]):
        if not isinstance(item,dict):
            continue
        model_id=item.get("id")
        if isinstance(model_id,str) and model_id in MOBILE_MODEL_ALLOWLIST:
            rows.append({"id":model_id,"object":"model","loaded":bool(item.get("loaded"))})
    return {"object":"list","data":rows,"providers":detail.get("providers",{}),
            "runtime_profile":"native-windows-vulkan"}

@app.post("/mobile/chat")
def chat(body:Chat,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization)
    if body.model not in MOBILE_MODEL_ALLOWLIST:
        raise HTTPException(400,"Model is not permitted on the native mobile inference surface")
    detail=cloud_json("/v1/models/detail")
    loaded={item.get("id") for item in detail.get("models",[])
            if isinstance(item,dict) and item.get("loaded") is True}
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
    raw=core_json("/api/trading/sessions/activate",body={
        "id":body.id,"spec_hash":body.spec_hash,"acknowledgement":"ACTIVATE_BOUNDED_DEMO_SESSION"})
    return {"id":raw.get("id"),"state":raw.get("state"),
            "symbol":(raw.get("spec") or {}).get("symbol"),
            "expires":raw.get("expires"),"real_money_enabled":False}


@app.post("/mobile/trading/stop")
def stop(body:StopSession,request:Request,authorization:str|None=Header(default=None)):
    authorized(request,authorization,control=True)
    raw=core_json("/api/trading/sessions/stop",body={"id":body.id})
    return {"state":raw.get("state"),"observation_continues":raw.get("observation_continues",False)}


@app.get("/mobile/apk")
def apk(request:Request):
    require_local(request)
    apk_path=Path(os.getenv("NIBLIT_MOBILE_APK_PATH", r"D:\NiblitAIOS\releases\mobile\NiblitAIOS-Android-v0.5.1-r49-debug.apk"))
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
async def mobile_venue_approve_intent(intent_id: str, request: Request):
    if not intent_id.startswith("ti_") or len(intent_id) > 40:
        raise HTTPException(400, "Invalid intent reference")
    body = await request.json()
    return venue_proxy(request, f"/api/venues/mt5/intents/{intent_id}/approve",
                       method="POST", body=body, control=True)


@app.post("/mobile/venues/mt5/intents/{intent_id}/execute")
async def mobile_venue_execute_intent(intent_id: str, request: Request):
    if not intent_id.startswith("ti_") or len(intent_id) > 40:
        raise HTTPException(400, "Invalid intent reference")
    body = await request.json()
    return venue_proxy(request, f"/api/venues/mt5/intents/{intent_id}/execute",
                       method="POST", body=body, control=True)


@app.post("/mobile/venues/mt5/positions/{ticket}/close")
async def mobile_venue_close_position(ticket: int, request: Request):
    body = await request.json()
    return venue_proxy(request, f"/api/venues/mt5/positions/{ticket}/close",
                       method="POST", body=body, control=True)


@app.post("/mobile/venues/emergency-stop")
async def mobile_venue_emergency_stop(request: Request):
    body = await request.json()
    return venue_proxy(request, "/api/venues/emergency-stop", method="POST",
                       body=body, control=True)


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
