"""R27: versioned REST/OpenAPI adapter for external Niblit capability access.

This is a transport, not an authority. Every route resolves a capability through
:class:`modules.external_capability_facade.CapabilityFacade`, which applies the
same policy the MCP gateway applies and dispatches through Core's single governed
command path.

Contract notes
--------------
* Authentication is ``Authorization: Bearer <token>`` and is mandatory on every
  route. There is no anonymous or loopback bypass; with no verifier configured
  the router answers ``503 identity_not_configured``.
* Errors use RFC 9457 problem details (``application/problem+json``) with a
  stable ``code``.
* Mutations accept ``Idempotency-Key``; replaying the same key with different
  contents is a ``409`` and is never re-executed.
* Requests are bounded in size, per-principal rate (default 120/minute) and
  per-principal daily quota (default 2000); exceeding either is a ``429`` with
  ``Retry-After`` and code ``rate_limited`` or ``quota_exceeded``. A timeout is
  reported as a timeout, and for a mutation it is explicitly *not* proof that
  nothing happened.
* The one exception to the bearer rule is ``GET /metrics``: loopback peers only,
  no credential, read-only, and containing no request data — see
  :mod:`modules.external_metrics`.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from typing import Any, Iterable, Literal, Mapping

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

CONTRACT = "niblit.external-rest/1"
ROUTER_PREFIX = "/v1/external"
MAX_BODY_BYTES = int(os.environ.get("NIBLIT_EXTERNAL_MAX_BODY_BYTES") or 1024 * 1024)

router = APIRouter(prefix=ROUTER_PREFIX, tags=["external"])

_PROBLEM_BASE = "https://niblit.local/problems/"


# ── problem details ──────────────────────────────────────────────────────────
def problem(status: int, code: str, detail: str, *, request_id: str = "",
            extra: dict[str, Any] | None = None) -> JSONResponse:
    payload: dict[str, Any] = {
        "type": _PROBLEM_BASE + code,
        "title": code.replace("_", " "),
        "status": status,
        "detail": detail,
        "code": code,
        "request_id": request_id,
    }
    if extra:
        payload.update(extra)
    return JSONResponse(payload, status_code=status,
                        media_type="application/problem+json",
                        headers={"X-Request-Id": request_id} if request_id else None)


# ── authentication dependency ────────────────────────────────────────────────
class Caller:
    __slots__ = ("principal", "request_id", "token")

    def __init__(self, principal: Any, request_id: str, token: str) -> None:
        self.principal = principal
        self.request_id = request_id
        self.token = token


def _request_id(request: Request) -> str:
    supplied = (request.headers.get("x-request-id") or "").strip()
    return supplied[:128] if supplied else uuid.uuid4().hex


_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})


def _loopback_peer(request: Request) -> bool:
    """Whether the TCP peer is this machine.

    ``X-Forwarded-For`` is deliberately ignored: the header is caller-supplied and
    the shipped runtime binds Core to ``127.0.0.1`` anyway, so the socket address
    is the only peer statement worth trusting.
    """
    peer = getattr(request.client, "host", None)
    return bool(peer) and peer in _LOOPBACK_PEERS


def _surface(request: Request) -> str:
    """``mcp`` for gateway-forwarded calls, ``rest`` otherwise.

    Advisory only: the gateway tags its forwards with ``X-Niblit-Client: mcp:<id>``
    and a caller could forge the same header. It labels a metric, and no decision
    anywhere reads it.
    """
    client = (request.headers.get("x-niblit-client") or "").strip().lower()
    return "mcp" if client.startswith("mcp:") else "rest"


def _limit_refusal(decision: Any, request_id: str,
                   principal_id: str = "") -> JSONResponse:
    """A 429 for a rate or quota refusal, with the numbers and Retry-After."""
    from modules import external_metrics

    external_metrics.record_limit_hit(decision.window, principal_id)
    refusal = problem(429, decision.reason or "rate_limited", decision.detail,
                      request_id=request_id,
                      extra={"window": decision.window, "limit": decision.limit,
                             "used": decision.used,
                             "retry_after_seconds": decision.retry_after})
    refusal.headers["Retry-After"] = str(decision.retry_after)
    return refusal


def authenticate_request(request: Request, *, charge_quota: bool = True) -> Caller:
    """Resolve the caller or raise a problem response.

    Returns a :class:`Caller`; on failure returns a ``JSONResponse`` instead. The
    caller checks the type, which keeps the route bodies linear and the refusal
    paths explicit.
    """
    from modules.external_identity import AuthError, principal_from_authorization_header

    request_id = _request_id(request)
    try:
        principal = principal_from_authorization_header(
            request.headers.get("authorization"))
    except AuthError as exc:
        return problem(exc.status, exc.code, exc.detail or exc.code, request_id=request_id)
    except Exception as exc:  # a verifier defect must refuse, never allow
        return problem(503, "identity_unavailable", type(exc).__name__, request_id=request_id)
    from modules import external_limits

    # Tool calls carry their cost when the tool is known (see ``_invoke``); other
    # endpoints cost one unit. Either way a request consumes one minute slot.
    decision = external_limits.check(principal.principal_id,
                                     cost=1 if charge_quota else 0)
    if not decision.allowed:
        return _limit_refusal(decision, request_id, principal.principal_id)
    header = request.headers.get("authorization") or ""
    return Caller(principal, request_id, header.partition(" ")[2].strip())


def _facade():
    from modules.external_capability_facade import get_facade

    return get_facade()


def _origin_refused(request: Request) -> JSONResponse | None:
    """Refuse a browser-originated mutation from an unknown origin.

    Non-browser clients (Freebuff, ChatGPT backends, curl) send no Origin. When
    one is present it must match Core's configured UI origins or the connector's
    own public origin, so a web page cannot drive the connector with a cookie or
    ambient credential.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return None
    allowed = {item.strip() for item in
               (os.environ.get("NIBLIT_EXTERNAL_ALLOWED_ORIGINS") or "").split(",")
               if item.strip()}
    try:
        from modules.control_api import UI_ORIGINS

        allowed |= set(UI_ORIGINS)
    except Exception:
        pass
    if origin in allowed:
        return None
    return problem(403, "origin_refused", f"origin {origin!r} is not permitted",
                   request_id=_request_id(request))


def _content_length_refused(request: Request) -> JSONResponse | None:
    raw = request.headers.get("content-length")
    if not raw:
        return None
    try:
        length = int(raw)
    except ValueError:
        return problem(400, "malformed_request", "Content-Length is not a number",
                       request_id=_request_id(request))
    if length > MAX_BODY_BYTES:
        return problem(413, "request_too_large",
                       f"body exceeds {MAX_BODY_BYTES} bytes",
                       request_id=_request_id(request))
    return None


# ── models ───────────────────────────────────────────────────────────────────
class InvokeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool: str | None = Field(default=None, max_length=120)
    capability_id: str | None = Field(default=None, max_length=160)
    arguments: dict[str, Any] = Field(default_factory=dict)
    workspace_id: str | None = Field(default=None, max_length=64)
    client_profile_id: str | None = Field(default=None, max_length=120)


class TaskStepIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    capability: str = Field(min_length=1, max_length=160)
    arguments: dict[str, Any] = Field(default_factory=dict)


class TaskCreateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    intent: str = Field(min_length=3, max_length=2000)
    objective: str = Field(default="", max_length=4000)
    steps: list[TaskStepIn] = Field(min_length=1, max_length=40)


class TaskControlIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["authorize", "approve", "run", "resume", "pause", "cancel", "recover", "expire"]
    step: int | None = None


# ── helpers ──────────────────────────────────────────────────────────────────
def _json(status: int, payload: dict[str, Any], request_id: str) -> JSONResponse:
    return JSONResponse(payload, status_code=status,
                        headers={"X-Request-Id": request_id})


def _refusal(exc: Exception, request_id: str) -> JSONResponse:
    from modules.external_capability_facade import FacadeError

    if isinstance(exc, FacadeError):
        return problem(exc.status, exc.code, exc.detail or exc.code,
                       request_id=request_id)
    return problem(500, "internal_error", type(exc).__name__, request_id=request_id)


# ── discovery ────────────────────────────────────────────────────────────────
@router.get("/metrics", include_in_schema=False)
def external_metrics_endpoint(request: Request) -> Any:
    """Prometheus text exposition for the external boundary.

    Unlike every other route this one takes no bearer token: a scraper holds no
    principal, and the endpoint carries no caller data, only aggregate counters.
    The socket peer must be loopback, so publishing Core wider than this machine
    does not publish the metrics with it.
    """
    from modules import external_metrics

    if not _loopback_peer(request):
        return problem(403, "loopback_only",
                       "the metrics endpoint is available to loopback peers only")
    return Response(external_metrics.render(), media_type=external_metrics.CONTENT_TYPE,
                    headers={"Cache-Control": "no-store"})


@router.get("/health")
def external_health(request: Request) -> Any:
    from modules import external_limits, external_retention

    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    facade = _facade()
    reconciled = facade.reconciled()
    executable = [item for item in reconciled if item.get("executable")]
    return _json(200, {
        "contract": CONTRACT,
        "status": "ready" if executable else "degraded",
        "principal": caller.principal.as_dict(),
        "tools": {"declared": len(reconciled), "executable": len(executable)},
        "core_bound": facade.core_bound(),
        # Startup warm-up: whether Core and the governed loop were built ahead of
        # the first external request, and how long each stage took.
        "warmup": facade.warmup_state(),
        "limits": external_limits.peek(caller.principal.principal_id),
        "retention": external_retention.state(),
        "request_id": caller.request_id,
    }, caller.request_id)


@router.get("/capabilities")
def external_capabilities(request: Request, workspace_id: str = "") -> Any:
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    catalog = _facade().catalog(caller.principal)
    if workspace_id:
        catalog["approved"] = [item for item in catalog["approved"]
                               if not item["workspaces"] or workspace_id in item["workspaces"]]
        catalog["approved_count"] = len(catalog["approved"])
        catalog["workspace_id"] = workspace_id
    return _json(200, catalog, caller.request_id)


@router.get("/workspaces")
def external_workspaces(request: Request, refresh: bool = False) -> Any:
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    return _json(200, _facade().workspaces(caller.principal, refresh=refresh),
                 caller.request_id)


@router.get("/security/status")
def external_security_status(request: Request) -> Any:
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    return _json(200, _facade().security(caller.principal), caller.request_id)


@router.get("/system/status")
async def external_system_status(request: Request) -> Any:
    # No workspace is forced: the facade picks the first one the caller may use,
    # so a principal without the control workspace is not refused a read.
    return await _invoke(request, tool="niblit_system_status", arguments={},
                         workspace_id=None, idempotency_key="")


@router.get("/openapi.json")
def external_openapi_document(request: Request) -> Any:
    """The external contract, including every exposed tool's argument schema."""
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    return _json(200, external_openapi(request.app, _facade().reconciled()),
                 caller.request_id)


@router.get("/calls")
def external_calls(request: Request, limit: int = 50) -> Any:
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    return _json(200, {"calls": _facade().recent_calls(limit),
                       "stats": _facade().stats()}, caller.request_id)


# ── invocation ───────────────────────────────────────────────────────────────
async def _invoke(request: Request, *, tool: str | None, arguments: dict[str, Any],
                  workspace_id: str | None, idempotency_key: str,
                  capability_id: str | None = None,
                  client_profile_id: str | None = None) -> Any:
    from modules import external_limits

    refused = _origin_refused(request) or _content_length_refused(request)
    caller = authenticate_request(request, charge_quota=False)
    if isinstance(caller, JSONResponse):
        return caller
    if refused is not None:
        return refused
    from modules import external_metrics

    facade = _facade()
    record = (facade.tool(tool) if tool else facade.capability(capability_id or "")) or {}
    # The tool's weight, not the request count, is what the daily quota measures.
    weight = int(record.get("quota_weight") or 1)
    decision = external_limits.check(caller.principal.principal_id, cost=weight,
                                     count_request=False)
    if not decision.allowed:
        return _limit_refusal(decision, caller.request_id, caller.principal.principal_id)
    # Labels come from the resolved record, never from the request body, so a
    # caller cannot mint a tool series by inventing a name.
    tool_label = str(record.get("tool_name") or "unknown")
    surface = _surface(request)
    started = time.perf_counter()
    # Wait for an in-flight startup warm-up before the per-tool execution
    # timeout begins. A cold Core build is readiness, not tool execution, so it
    # must not surface as capability_timeout for the first call.
    wait_for_warmup = getattr(facade, "wait_for_warmup", None)
    if callable(wait_for_warmup) and not await asyncio.to_thread(wait_for_warmup):
        external_metrics.record_call(surface, tool_label, "timeout",
                                     time.perf_counter() - started)
        return problem(503, "capability_warming_up",
                       f"{tool or capability_id} is still waiting for Core's external surface to warm up; retry shortly",
                       request_id=caller.request_id,
                       extra={"capability_id": record.get("capability_id"),
                              "warmup": facade.warmup_state()})
    timeout = float(record.get("timeout_seconds") or 60)
    try:
        from modules import telemetry

        with telemetry.use_remote_context(request.headers):
            envelope = await asyncio.wait_for(
                asyncio.to_thread(
                    facade.invoke, caller.principal, tool_name=tool or "",
                    capability_id=capability_id or "", arguments=arguments,
                    workspace_id=workspace_id or "", request_id=caller.request_id,
                    idempotency_key=idempotency_key,
                    client_profile_id=client_profile_id),
                timeout=timeout)
    except asyncio.TimeoutError:
        external_metrics.record_call(surface, tool_label, "timeout",
                                     time.perf_counter() - started)
        mutating = str(record.get("side_effect_level") or "") != "read_only"
        detail = f"{tool or capability_id} exceeded {timeout:.0f}s"
        if mutating:
            detail += ("; this is a timeout, not proof the operation did not occur. "
                       "Re-query state before retrying with the same Idempotency-Key.")
        return problem(504, "capability_timeout", detail, request_id=caller.request_id,
                       extra={"capability_id": record.get("capability_id"),
                              "uncertain_execution": mutating})
    except Exception as exc:
        external_metrics.record_call(surface, tool_label, "error",
                                     time.perf_counter() - started)
        return _refusal(exc, caller.request_id)
    elapsed = time.perf_counter() - started
    outcome = "ok" if envelope.get("ok") else "refused"
    if not envelope.get("ok") and str(envelope.get("status") or "") == "error":
        outcome = "error"
    external_metrics.record_call(surface, tool_label, outcome, elapsed)
    if envelope.get("ok"):
        return _json(200, envelope, caller.request_id)
    status_code = {
        "denied": 403, "rejected": 400, "unavailable": 503,
        "approval_required": 409, "conflict": 409, "error": 500,
    }.get(str(envelope.get("status")), 400)
    if str(envelope.get("status") or "") != "error":
        # Denied, unavailable or approval-gated: nothing ran, so nothing is billed.
        external_limits.release(caller.principal.principal_id, weight)
        external_metrics.record_refusal(
            tool_label, str(envelope.get("reason_code") or envelope.get("status")
                            or "refused"))
    # A refusal is a problem document (RFC 9457) that still carries the machine
    # readable envelope fields, so a client never has to parse prose.
    return problem(
        status_code,
        str(envelope.get("reason_code") or envelope.get("status") or "refused"),
        str(envelope.get("error") or "the capability refused this request"),
        request_id=caller.request_id,
        extra={
            "execution_status": envelope.get("status"),
            "capability_id": envelope.get("capability_id"),
            "tool_name": envelope.get("tool_name"),
            "trace_id": envelope.get("trace_id"),
            "principal_id": envelope.get("principal_id"),
            "audit_recorded": envelope.get("audit_recorded"),
            **{key: envelope[key] for key in (
                "approval_id", "action_digest", "approval_expires_at", "target_path",
            ) if key in envelope},
            "governance": envelope.get("governance"),
        })


@router.post("/invoke")
async def external_invoke(body: InvokeIn, request: Request) -> Any:
    if not body.tool and not body.capability_id:
        return problem(400, "malformed_request", "tool or capability_id is required",
                       request_id=_request_id(request))
    if body.tool and body.capability_id:
        return problem(400, "malformed_request",
                       "supply exactly one of tool or capability_id",
                       request_id=_request_id(request))
    return await _invoke(request, tool=body.tool, capability_id=body.capability_id,
                         arguments=body.arguments, workspace_id=body.workspace_id,
                         client_profile_id=body.client_profile_id,
                         idempotency_key=(request.headers.get("idempotency-key") or "").strip()[:200])


@router.post("/market/analyse")
async def external_market_analyse(request: Request) -> Any:
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    workspace = str(body.pop("workspace_id", "market"))
    return await _invoke(request, tool="niblit_analyse_market",
                         arguments=body, workspace_id=workspace,
                         idempotency_key="")


@router.post("/memory/search")
async def external_memory_search(request: Request) -> Any:
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    workspace = str(body.pop("workspace_id", "chat"))
    return await _invoke(request, tool="niblit_search_memory", arguments=body,
                         workspace_id=workspace, idempotency_key="")


@router.post("/research/search")
async def external_research_search(request: Request) -> Any:
    body = await _json_body(request)
    if isinstance(body, JSONResponse):
        return body
    workspace = str(body.pop("workspace_id", "research"))
    return await _invoke(request, tool="niblit_search_research", arguments=body,
                         workspace_id=workspace,
                         idempotency_key=(request.headers.get("idempotency-key") or "").strip()[:200])


async def _json_body(request: Request) -> Any:
    refused = _origin_refused(request) or _content_length_refused(request)
    if refused is not None:
        return refused
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        return problem(413, "request_too_large", f"body exceeds {MAX_BODY_BYTES} bytes",
                       request_id=_request_id(request))
    if not raw:
        return {}
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return problem(400, "malformed_json", "the request body is not valid JSON",
                       request_id=_request_id(request))
    if not isinstance(parsed, dict):
        return problem(400, "malformed_json", "the request body must be a JSON object",
                       request_id=_request_id(request))
    return parsed


# ── tasks ────────────────────────────────────────────────────────────────────
@router.post("/tasks")
async def external_task_create(body: TaskCreateIn, request: Request) -> Any:
    refused = _origin_refused(request) or _content_length_refused(request)
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    if refused is not None:
        return refused
    try:
        envelope = await asyncio.to_thread(
            _facade().invoke, caller.principal, tool_name="niblit_create_task",
            arguments={"intent": body.intent, "objective": body.objective,
                       "steps": [step.model_dump() for step in body.steps]},
            workspace_id="planning", request_id=caller.request_id,
            idempotency_key=(request.headers.get("idempotency-key") or "").strip()[:200])
    except Exception as exc:
        return _refusal(exc, caller.request_id)
    return _json(201 if envelope.get("ok") else
                 (403 if envelope.get("status") == "denied" else 400),
                 envelope, caller.request_id)


@router.get("/tasks")
def external_tasks(request: Request, limit: int = 25) -> Any:
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    return _json(200, {"tasks": _facade().list_tasks(caller.principal, limit)},
                 caller.request_id)


@router.get("/tasks/{task_id}")
def external_task(request: Request, task_id: str) -> Any:
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    envelope = _facade().invoke(caller.principal, tool_name="niblit_get_task",
                               arguments={"task_id": task_id}, workspace_id="planning",
                               request_id=caller.request_id)
    status_code = 200 if envelope.get("ok") else 404 if "task_not_found" in str(
        envelope.get("error")) else 403
    return _json(status_code, envelope, caller.request_id)


@router.post("/tasks/{task_id}/control")
async def external_task_control(task_id: str, body: TaskControlIn, request: Request) -> Any:
    refused = _origin_refused(request) or _content_length_refused(request)
    caller = authenticate_request(request)
    if isinstance(caller, JSONResponse):
        return caller
    if refused is not None:
        return refused
    try:
        task = await asyncio.to_thread(_facade().control_task, caller.principal, task_id,
                                       body.action, step=body.step)
    except Exception as exc:
        return _refusal(exc, caller.request_id)
    return _json(200, {"ok": True, "task": task, "request_id": caller.request_id},
                 caller.request_id)


# ── OpenAPI ──────────────────────────────────────────────────────────────────
def external_openapi(app: Any,
                    tools: Iterable[Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """The OpenAPI 3.1 document restricted to this adapter's paths.

    ``tools`` adds the exposed tool surface as ``x-niblit-tools``, carrying the
    same argument schemas the MCP gateway publishes, so a generated client never
    has to guess a capability's arguments.
    """
    document = app.openapi()
    document["openapi"] = "3.1.0"
    external_paths = {path: item for path, item in (document.get("paths") or {}).items()
                      if path.startswith(ROUTER_PREFIX)}
    document["paths"] = external_paths
    document["info"] = {"title": "Niblit External Capability API",
                        "version": "1.0.0",
                        "description": ("Governed access to Niblit capabilities. Bearer "
                                        "authentication is required; every call resolves a "
                                        "canonical Niblit capability and is audited.")}
    document.setdefault("components", {}).setdefault("securitySchemes", {})["bearerAuth"] = {
        "type": "http", "scheme": "bearer"}
    document["security"] = [{"bearerAuth": []}]
    if tools is not None:
        document["x-niblit-tools"] = [
            {
                "tool_name": tool["tool_name"],
                "capability_id": tool["capability_id"],
                "input_schema": (tool.get("input_schema")
                                 or {"type": "object", "properties": {}}),
            }
            for tool in tools
        ]
    return document


__all__ = ["CONTRACT", "ROUTER_PREFIX", "external_openapi", "problem", "router"]
