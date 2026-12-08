"""Core-governed /api/v1/* endpoints for native LLM, resources, embeddings & memory."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from typing import Any, AsyncIterator, Iterator

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from starlette.concurrency import iterate_in_threadpool
from pydantic import BaseModel, ConfigDict, Field

from modules.control_api import audit, guard
from modules.inference_resource_manager import check_model_fit, get_resource_snapshot
from modules.native_embedding_provider import EmbeddingUnavailable, get_reranker_registry
from modules.native_inference_gateway import (
    DEFAULT_NEW_TOKENS,
    InferenceError,
    get_native_inference_gateway,
)
from modules.native_llm_registry import NativeModelRegistry, RegistryError
from modules.native_memory_service import MemoryGovernanceError, NativeMemoryService

router = APIRouter(prefix="/api/v1", tags=["native-llm"])

_REGISTRY: NativeModelRegistry | None = None
_MEMORY: NativeMemoryService | None = None


def get_native_registry() -> NativeModelRegistry:
    global _REGISTRY
    if _REGISTRY is None:
        _REGISTRY = NativeModelRegistry()
    return _REGISTRY


def get_native_memory() -> NativeMemoryService:
    global _MEMORY
    if _MEMORY is None:
        _MEMORY = NativeMemoryService()
    return _MEMORY


def _inference_http_error(exc: InferenceError) -> HTTPException:
    return HTTPException(exc.status_code, detail=exc.to_dict())


def _memory_http_error(exc: MemoryGovernanceError) -> HTTPException:
    """A blocked store is 503; an invalid request stays 400."""
    text = str(exc)
    status = 503 if text.startswith("qdrant_unavailable") else 400
    return HTTPException(status, detail={"code": "memory_governance_error", "detail": text})


class RegisterModelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    model_id: str = Field(min_length=1, max_length=160)
    name: str = ""
    file_path: str = ""
    model_format: str = "gguf"
    family: str = ""
    source_provenance: str = "local"
    license: str = "unknown"
    capabilities: list[str] = Field(default_factory=lambda: ["chat"])
    validate_now: bool = False
    expected_sha256: str | None = None


class ValidateModelBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_sha256: str | None = None
    compute_hash: bool = True


class ProfileBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ctx_size: int = 4096
    n_threads: int = 4
    n_gpu_layers: int = -1
    n_batch: int = 1024
    n_ubatch: int = 512
    kv_cache_k: str = "f16"
    kv_cache_v: str = "f16"


class ActivateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profile_id: str | None = None
    allow_cpu_fallback: bool = False
    sync_cloud: bool = True


class EmbeddingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input: str | list[str]
    model: str = "e5-small-onnx-384"
    input_type: str = "text"


class RerankBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str
    documents: list[str]
    top_n: int | None = None
    model: str | None = None


class MemoryUpsertBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str = "knowledge"
    text: str = Field(min_length=1, max_length=32000)
    source_ref: str = "operator"
    scope: str = "workspace"
    metadata: dict[str, Any] = Field(default_factory=dict)


class MemorySearchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str = "knowledge"
    query: str = Field(min_length=1, max_length=4000)
    limit: int = 5
    scope: str | None = None


class MemoryReembedBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str = "knowledge"
    source_profile_id: str = Field(min_length=1, max_length=80)
    target_profile_id: str = Field(min_length=1, max_length=80)
    limit: int = Field(default=256, ge=1, le=1024)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(min_length=1, max_length=16)
    content: str = Field(min_length=1, max_length=32000)


class ChatBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    messages: list[ChatMessage] = Field(min_length=1, max_length=32)
    max_tokens: int = Field(default=DEFAULT_NEW_TOKENS, ge=1, le=1024)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    timeout_seconds: int = Field(default=120, ge=1, le=300)
    stream: bool = False
    correlation_id: str | None = Field(default=None, max_length=80)
    #: Consult a specific registered model instead of the active one. Only a
    #: ``role: expert`` model is reachable this way; the gateway refuses any
    #: other non-active id with ``model_not_active``.
    expected_model_id: str | None = Field(default=None, max_length=160)


@router.get("/models")
def api_list_models(request: Request) -> dict[str, Any]:
    guard(request)
    return {"models": get_native_registry().list_models()}


@router.get("/models/{model_id}")
def api_get_model(model_id: str, request: Request) -> dict[str, Any]:
    guard(request)
    rec = get_native_registry().get_model(model_id)
    if not rec:
        raise HTTPException(404, detail={"code": "unknown_model", "model_id": model_id})
    return rec


@router.post("/models/discover")
def api_discover_models(request: Request, validate: bool = False) -> dict[str, Any]:
    guard(request, mutation=True)
    items = get_native_registry().discover_local_ggufs(validate=validate)
    audit(request, "native_models.discover", "local_gguf", "ok",
          {"count": len(items), "validated": validate})
    return {"discovered": len(items), "models": items}


@router.post("/models/register")
def api_register_model(body: RegisterModelBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        rec = get_native_registry().register_model(**body.model_dump())
    except RegistryError as exc:
        raise HTTPException(400, detail={"code": "register_failed", "detail": str(exc)}) from exc
    audit(request, "native_models.register", body.model_id, "ok")
    return rec


@router.post("/models/{model_id}/validate")
def api_validate_model(model_id: str, body: ValidateModelBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        res = get_native_registry().validate_model(
            model_id, expected_sha256=body.expected_sha256, compute_hash=body.compute_hash,
        )
    except RegistryError as exc:
        raise HTTPException(404, detail={"code": "unknown_model", "detail": str(exc)}) from exc
    audit(request, "native_models.validate", model_id, "ok" if res.get("valid") else "failed")
    return res


@router.post("/models/{model_id}/profiles")
def api_create_profile(model_id: str, body: ProfileBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        prof = get_native_registry().create_profile(model_id, **body.model_dump())
    except RegistryError as exc:
        raise HTTPException(400, detail={"code": "profile_failed", "detail": str(exc)}) from exc
    audit(request, "native_models.profile_create", model_id, "ok")
    return prof


@router.post("/models/{model_id}/activate")
def api_activate_model(model_id: str, body: ActivateBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    reg = get_native_registry()
    rec = reg.get_model(model_id)
    if not rec:
        raise HTTPException(404, detail={"code": "unknown_model", "model_id": model_id})
    active_ids = [m["model_id"] for m in reg.list_models() if m.get("active") and m["model_id"] != model_id]
    fit = check_model_fit(
        file_size_bytes=int(rec.get("file_size") or 0),
        ctx_size=int(rec.get("context_window") or 4096),
        active_loaded_models=active_ids,
        allow_cpu_fallback=body.allow_cpu_fallback,
    )
    if not fit.allowed:
        raise HTTPException(409, detail={"code": "resource_admission_denied", "detail": fit.reason, "resource": fit.to_dict()})
    try:
        updated = reg.activate_model(model_id, profile_id=body.profile_id)
    except RegistryError as exc:
        raise HTTPException(400, detail={"code": "activation_failed", "detail": str(exc)}) from exc

    # Pin the executing runtime identity onto the now-active profile so an
    # answer can be traced to model + profile + runtime.
    try:
        runtime_version = get_native_inference_gateway().runtime_version()
        updated = reg.record_runtime_identity(model_id, runtime_version)
    except RegistryError:
        runtime_version = ""

    cloud_sync = {"skipped": True}
    if body.sync_cloud:
        cloud_url = os.getenv("NIBLIT_CLOUD_SERVER_URL", "http://127.0.0.1:8791").rstrip("/")
        try:
            with httpx.Client(timeout=30.0, trust_env=False) as client:
                r = client.post(f"{cloud_url}/v1/runtime/model/switch", json={"model_id": model_id})
                cloud_sync = {"status_code": r.status_code, "ok": r.is_success}
        except httpx.HTTPError as exc:
            cloud_sync = {"ok": False, "error": str(exc)}
    audit(request, "native_models.activate", model_id, "ok",
          {"backend": fit.backend, "cloud_sync": cloud_sync, "runtime_version": runtime_version})
    return {"model": updated, "resource": fit.to_dict(), "cloud_sync": cloud_sync,
            "runtime_version": runtime_version}


@router.post("/models/{model_id}/deactivate")
def api_deactivate_model(model_id: str, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        updated = get_native_registry().deactivate_model(model_id)
    except RegistryError as exc:
        raise HTTPException(404, detail={"code": "unknown_model", "detail": str(exc)}) from exc
    audit(request, "native_models.deactivate", model_id, "ok")
    return updated


@router.post("/models/{model_id}/rollback")
def api_rollback_model(model_id: str, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        updated = get_native_registry().rollback_profile(model_id)
    except RegistryError as exc:
        raise HTTPException(400, detail={"code": "rollback_failed", "detail": str(exc)}) from exc
    audit(request, "native_models.rollback", model_id, "ok")
    return updated


@router.get("/inference/resources")
def api_inference_resources(request: Request) -> dict[str, Any]:
    guard(request)
    active = [m["model_id"] for m in get_native_registry().list_models() if m.get("active")]
    return get_resource_snapshot(active_models=active)


@router.get("/inference/health")
def api_inference_health(request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return get_native_inference_gateway().health()
    except Exception as exc:  # diagnostics must answer, not 500
        return {
            "contract": "niblit.native-inference/1",
            "ready": False,
            "error": {"code": "health_probe_failed", "detail": type(exc).__name__},
        }


@router.post("/inference/chat")
def api_inference_chat(body: ChatBody, request: Request):
    guard(request)
    messages = [m.model_dump() for m in body.messages]
    gateway = get_native_inference_gateway()
    if not body.stream:
        try:
            return gateway.chat(
                messages,
                max_tokens=body.max_tokens,
                temperature=body.temperature,
                timeout_seconds=body.timeout_seconds,
                correlation_id=body.correlation_id,
                expected_model_id=body.expected_model_id,
            )
        except InferenceError as exc:
            # The gateway already wrote this call's single audit row.
            raise _inference_http_error(exc) from exc

    async def _events() -> AsyncIterator[str]:
        emitted = False
        inner = gateway.stream_chat(
            messages,
            max_tokens=body.max_tokens,
            temperature=body.temperature,
            timeout_seconds=body.timeout_seconds,
            correlation_id=body.correlation_id,
        )
        iterator = iterate_in_threadpool(inner)
        try:
            async for event in iterator:
                emitted = True
                yield f"data: {json.dumps(event)}\n\n"
        except InferenceError as exc:
            # Before the first event there is no gateway error frame to relay,
            # so send one; afterwards the gateway already sent it and audited.
            if not emitted:
                yield f"data: {json.dumps({'event': 'error', **exc.to_dict()})}\n\n"
        finally:
            # A client hang-up cancels this generator. Closing the gateway stream
            # here is what records the `cancelled` audit row and drops the
            # upstream connection now, instead of whenever the abandoned
            # iterator happens to be collected. Close the sync gateway first:
            # it cannot raise CancelledError, so the audit row is written even
            # while a cancellation is unwinding.
            with contextlib.suppress(Exception):
                inner.close()
            # The gateway row is already written above. Awaiting the iterator
            # close can still raise the cancellation that is unwinding this
            # task, so suppress exactly that (plus ordinary errors) rather than
            # every BaseException, which would also swallow KeyboardInterrupt
            # and SystemExit.
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await iterator.aclose()

    return StreamingResponse(_events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@router.post("/inference/embeddings")
def api_inference_embeddings(body: EmbeddingsBody, request: Request) -> dict[str, Any]:
    guard(request)
    texts = [body.input] if isinstance(body.input, str) else list(body.input)
    try:
        vectors, prof, disclosure = get_native_memory().embed_with_disclosure(
            texts, input_type=body.input_type, profile_id=body.model,
        )
    except MemoryGovernanceError as exc:
        raise HTTPException(503, detail={"code": "embeddings_unavailable", "detail": str(exc)}) from exc
    return {
        "object": "list",
        "model": prof.profile_id,
        "dimensions": prof.dimensions,
        "provider": disclosure.get("provider"),
        "local": disclosure.get("local"),
        "fallback_used": disclosure.get("fallback_used", False),
        "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)],
    }


@router.post("/inference/rerank")
def api_inference_rerank(body: RerankBody, request: Request) -> dict[str, Any]:
    """Local cross-encoder only; there is no silent Cloud fallback."""
    guard(request)
    documents = list(body.documents)
    if not documents:
        raise HTTPException(400, detail={"code": "documents_required"})
    try:
        reranker = get_reranker_registry().resolve(body.model)
        scores = reranker.score(body.query, documents)
    except EmbeddingUnavailable as exc:
        raise HTTPException(503, detail={"code": exc.code, "detail": exc.detail,
                                         "remote_fallback": False}) from exc
    ranked = sorted(
        ({"index": i, "score": float(score), "document": documents[i]} for i, score in enumerate(scores)),
        key=lambda item: item["score"],
        reverse=True,
    )
    top_n = body.top_n if body.top_n and body.top_n > 0 else len(ranked)
    return {
        "object": "list",
        "provider": getattr(reranker, "provider", "local_only"),
        "remote_fallback": False,
        "results": ranked[:top_n],
    }


@router.post("/memory/reembed")
def api_memory_reembed(body: MemoryReembedBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        res = get_native_memory().reembed_domain(
            domain=body.domain,
            source_profile_id=body.source_profile_id,
            target_profile_id=body.target_profile_id,
            limit=body.limit,
        )
    except MemoryGovernanceError as exc:
        raise _memory_http_error(exc) from exc
    audit(request, "native_memory.reembed", body.domain, "ok",
          {"scanned": res.get("scanned"), "written": res.get("written")})
    return res


@router.get("/memory/health")
def api_memory_health(request: Request) -> dict[str, Any]:
    guard(request)
    return get_native_memory().health()


@router.post("/memory/upsert")
def api_memory_upsert(body: MemoryUpsertBody, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    try:
        res = get_native_memory().upsert_document(
            domain=body.domain, text=body.text, source_ref=body.source_ref,
            scope=body.scope, metadata=body.metadata,
        )
    except MemoryGovernanceError as exc:
        raise _memory_http_error(exc) from exc
    audit(request, "native_memory.upsert", body.domain, "ok",
          {"collection": res.get("collection"), "deduplicated": res.get("deduplicated")})
    return res


@router.post("/memory/search")
def api_memory_search(body: MemorySearchBody, request: Request) -> dict[str, Any]:
    guard(request)
    try:
        return get_native_memory().search_documents(
            domain=body.domain, query=body.query, limit=body.limit, scope=body.scope,
        )
    except MemoryGovernanceError as exc:
        raise _memory_http_error(exc) from exc
