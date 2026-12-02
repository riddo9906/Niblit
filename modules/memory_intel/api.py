"""HTTP surface for Memory Intelligence, hosted by the existing Core app.

Memory lifecycle is Core's authority. These routes call the engine directly (no
second service, no second database server) and reuse `control_api.guard` for the
same authentication policy as the rest of Core.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from modules.control_api import guard
from modules.internet.store import InternetStore, InternetStoreError
from modules.memory_intel.engine import MemoryEngine, MemoryValidationError
from modules.memory_intel.store import MemoryStoreError

router = APIRouter(prefix="/memory", tags=["memory"])

_engine: MemoryEngine | None = None


def get_engine() -> MemoryEngine:
    global _engine
    if _engine is None:
        _engine = MemoryEngine()
    return _engine


class SubjectIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    entity_type: str | None = Field(default=None, max_length=64)
    entity_id: str | None = None
    aliases: list[str] = Field(default_factory=list, max_length=10)


class MemoryCreateIn(BaseModel):
    memory_type: Literal["working", "episodic", "semantic", "procedural", "prospective", "evidence"]
    subject: SubjectIn
    predicate: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")
    object: dict[str, Any]
    validity: dict[str, Any] = Field(default_factory=dict)
    epistemic: dict[str, Any] = Field(default_factory=dict)
    provenance: dict[str, Any] = Field(default_factory=dict)
    evidence: list[dict[str, Any]] = Field(default_factory=list, max_length=20)


class LifecycleIn(BaseModel):
    action: Literal["archive", "expire", "restore", "delete"]
    reason: str = Field(default="", max_length=500)


class ContradictionResolveIn(BaseModel):
    resolution: dict[str, Any] = Field(default_factory=dict)
    status: Literal["resolved", "dismissed"] = "resolved"


@router.get("/capabilities")
def capabilities(request: Request) -> dict[str, Any]:
    guard(request)
    return get_engine().capabilities()


@router.get("/search")
def search(request: Request, q: str = Query(min_length=1, max_length=500),
           memory_types: str = Query(default=""),
           lifecycle_status: str = Query(default="active"),
           entities: str = Query(default=""),
           include_history: bool = False, include_provenance: bool = True,
           as_of: float | None = None,
           mode: Literal["lexical", "semantic", "hybrid"] = "lexical",
           limit: int = Query(default=20, ge=1, le=100)) -> dict[str, Any]:
    guard(request)
    filters = {
        "memory_types": [item for item in memory_types.split(",") if item],
        "lifecycle_status": [item for item in lifecycle_status.split(",") if item],
        "entities": [item for item in entities.split(",") if item],
    }
    return get_engine().retrieve(q, filters=filters, include_provenance=include_provenance,
                                 include_history=include_history, limit=limit, as_of=as_of,
                                 mode=mode)


@router.get("/contradictions")
def contradictions(request: Request, status: str = Query(default=""),
                   limit: int = Query(default=25, ge=1, le=100)) -> dict[str, Any]:
    guard(request)
    store = get_engine().store
    records = store.contradictions(status=status or None, limit=limit)
    return {"contract": "niblit.memory-contradiction/1", "count": len(records),
            "contradictions": records}


@router.get("/contradictions/{contradiction_id}")
def contradiction(contradiction_id: str, request: Request) -> Any:
    guard(request)
    record = get_engine().store.contradiction(contradiction_id)
    if record is None:
        return _problem(404, "contradiction-not-found", "contradiction_not_found",
                        contradiction_id)
    return record


@router.post("/contradictions/{contradiction_id}/resolve")
def resolve_contradiction(contradiction_id: str, payload: ContradictionResolveIn,
                          request: Request) -> Any:
    guard(request, mutation=True)
    store = get_engine().store
    if store.contradiction(contradiction_id) is None:
        return _problem(404, "contradiction-not-found", "contradiction_not_found",
                        contradiction_id)
    record = store.resolve_contradiction(contradiction_id, resolution=payload.resolution,
                                         status=payload.status)
    store.event("contradiction_resolved", detail={"contradiction_id": contradiction_id,
                                                  "status": payload.status,
                                                  "resolution": payload.resolution})
    return {"contradiction": record}


@router.get("/records/{memory_id}")
def get_record(memory_id: str, request: Request,
               version: int | None = None,
               history: bool = False) -> Any:
    guard(request)
    engine = get_engine()
    record = engine.store.get(memory_id, version)
    if record is None:
        raise HTTPException(status_code=404, detail={"type": "memory-not-found",
                                                     "memory_id": memory_id})
    if history:
        record["history"] = engine.store.history(memory_id)
    record["relations"] = engine.store.relations(memory_id)
    return record


@router.get("/records/{memory_id}/events")
def record_events(memory_id: str, request: Request) -> dict[str, Any]:
    guard(request)
    return {"memory_id": memory_id, "events": get_engine().store.events(memory_id)}


@router.get("/entities")
def entities(request: Request) -> dict[str, Any]:
    guard(request)
    return {"entities": get_engine().store.entities()}


@router.get("/due")
def due(request: Request, before: float | None = None) -> dict[str, Any]:
    guard(request)
    records = get_engine().store.due(before)
    return {"count": len(records), "records": records,
            "scheduler": "core.existing_scheduler",
            "note": "this is a query; it does not dispatch work"}


@router.get("/events")
def events(request: Request, limit: int = Query(default=50, ge=1, le=500)) -> dict[str, Any]:
    guard(request)
    return {"events": get_engine().store.events(limit=limit)}


@router.get("/types")
def types(request: Request) -> dict[str, Any]:
    guard(request)
    engine = get_engine()
    return {"memory_types": engine.capabilities()["memory_types"],
            "counts": engine.store.all_types()}


@router.post("/records", status_code=201)
def create_record(payload: MemoryCreateIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_engine().create(
            memory_type=payload.memory_type, subject=payload.subject.model_dump(),
            predicate=payload.predicate, object_value=payload.object,
            validity=payload.validity, epistemic=payload.epistemic,
            provenance=payload.provenance, evidence=payload.evidence)
    except MemoryValidationError as exc:
        return _problem(422, "memory-validation", exc.code, exc.detail)


@router.post("/ingest/research/{research_id}", status_code=201)
def ingest_research(research_id: str, request: Request, dry_run: bool = False) -> Any:
    guard(request, mutation=True)
    engine = get_engine()
    try:
        research = InternetStore().get_research(research_id)
    except InternetStoreError as exc:
        return _problem(404, "research-not-found", "research_not_found", str(exc))
    result = research.get("result")
    if not result:
        return _problem(409, "research-incomplete", "research_incomplete",
                        "research has no stored result to ingest")
    summary = engine.ingest_research(result, dry_run=dry_run)
    return {"research_id": research_id, "dry_run": dry_run, **summary}


@router.post("/records/{memory_id}/lifecycle")
def lifecycle(memory_id: str, payload: LifecycleIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_engine().lifecycle(memory_id, payload.action, reason=payload.reason)
    except MemoryStoreError as exc:
        return _problem(404, "memory-not-found", "memory_not_found", str(exc))
    except MemoryValidationError as exc:
        return _problem(409, "memory-transition", exc.code, exc.detail)


@router.delete("/records/{memory_id}")
def delete_record(memory_id: str, request: Request) -> Any:
    guard(request, mutation=True)
    return get_engine().store.purge(memory_id)


def _problem(status: int, problem_type: str, title: str, detail: str):
    from fastapi.responses import JSONResponse

    return JSONResponse(status_code=status, media_type="application/problem+json", content={
        "type": f"https://niblit.local/problems/{problem_type}", "title": title,
        "status": status, "detail": detail})
