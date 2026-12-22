"""HTTP surface for the local inference layer on Core port 8801."""
from __future__ import annotations
import logging
from typing import Any, Optional

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from .contract import HarnessError, error_envelope, sse_line
from .layer import LocalInferenceLayer, get_layer

log = logging.getLogger("niblit.local_inference.router")
router = APIRouter(prefix="/v1/local-inference", tags=["local-inference"])


class ChatBody(BaseModel):
    model: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    backend: Optional[str] = None
    stream: bool = False
    temperature: float = 0.2
    max_tokens: int = 512
    tools: Optional[list[Any]] = None
    tool_choice: Any = None
    response_format: Any = None
    num_ctx: Optional[int] = None
    request_id: Optional[str] = None


def _caller(request: Request) -> tuple[str, str]:
    client = getattr(request, "client", None)
    host = getattr(client, "host", "") if client is not None else ""
    return host or "", request.headers.get("host", "") or ""


def _guard_call(request: Request, layer: LocalInferenceLayer) -> tuple[str, str]:
    host, header = _caller(request)
    layer.guard.check_caller(client_host=host, host_header=header)
    return host, header


@router.get("/health")
async def layer_health(request: Request):
    layer = get_layer()
    try:
        _guard_call(request, layer)
        return JSONResponse(await layer.health())
    except HarnessError as err:
        return JSONResponse(error_envelope(err), status_code=err.status)


@router.get("/models")
async def layer_models(request: Request):
    layer = get_layer()
    try:
        _guard_call(request, layer)
        return JSONResponse(await layer.models())
    except HarnessError as err:
        return JSONResponse(error_envelope(err), status_code=err.status)


@router.post("/chat")
async def layer_chat(body: ChatBody, request: Request):
    layer = get_layer()
    try:
        host, header = _guard_call(request, layer)
        result = await layer.chat(
            body=body.model_dump(), ip=host or "127.0.0.1", host=header or host or "127.0.0.1",
            session_id=request.headers.get("x-niblit-research-session", ""),
        )
    except HarnessError as err:
        return JSONResponse(error_envelope(err), status_code=err.status)
    if body.stream and hasattr(result, "__aiter__"):
        async def gen():
            try:
                async for ev in result:
                    yield sse_line(ev)
            except HarnessError as err:
                yield sse_line({"schema": "niblit.inference-harness.event/1", "type": "error",
                                "error": error_envelope(err)["error"]})
            yield sse_line("[DONE]")
        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    return JSONResponse(result)
