"""HTTP surface for the Internet Manager, hosted by the existing Core app.

Route ownership is Core's; this router is mounted on `server.app` next to the
R19 control/market routers. Authentication and authorisation reuse
`modules.control_api.guard`, so there is one policy (bearer token, else loopback
plus approved UI origins, with the read-only switch) rather than a second one.

Problems are returned as RFC 9457 `application/problem+json` documents with a
stable `type`, so a client can branch on the failure class without parsing a
message.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from modules.control_api import guard
from modules.internet.orchestrator import ResearchOrchestrator
from modules.internet.store import InternetStoreError

router = APIRouter(prefix="/internet", tags=["internet"])

_orchestrator: ResearchOrchestrator | None = None


def get_orchestrator() -> ResearchOrchestrator:
    global _orchestrator
    if _orchestrator is None:
        _orchestrator = ResearchOrchestrator()
    return _orchestrator


class ResearchRequestIn(BaseModel):
    objective: str = Field(min_length=8, max_length=2000)
    subjects: list[str] = Field(default_factory=list, max_length=6)
    facets: list[str] = Field(default_factory=list, max_length=12)
    seed_urls: list[str] = Field(default_factory=list, max_length=10)
    provider_ids: list[str] = Field(default_factory=list, max_length=8)
    budget: dict[str, Any] = Field(default_factory=dict)
    retrieval: dict[str, Any] = Field(default_factory=dict)
    wait: bool = True


class ResearchQueryIn(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    research_id: str | None = None
    limit: int = Field(default=10, ge=1, le=50)
    mode: Literal["lexical", "semantic", "hybrid"] = "lexical"
    relevant: list[str] = Field(default_factory=list, max_length=200)
    content_hashes: list[str] = Field(default_factory=list, max_length=200)
    label_version: str = Field(default="caller/1", max_length=80)


def problem(status: int, problem_type: str, title: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, media_type="application/problem+json", content={
        "type": f"https://niblit.local/problems/{problem_type}",
        "title": title, "status": status, "detail": detail,
    })


@router.get("/capabilities")
def capabilities(request: Request) -> dict[str, Any]:
    guard(request)
    return get_orchestrator().capabilities()


@router.post("/research", status_code=201)
def start_research(payload: ResearchRequestIn, request: Request,
                   background: BackgroundTasks) -> Any:
    guard(request, mutation=True)
    orchestrator = get_orchestrator()
    budget = dict(payload.budget)
    known_providers = {provider.provider_id for provider in orchestrator.providers} | {"webz.io"}
    unknown_providers = sorted(set(payload.provider_ids) - known_providers)
    if unknown_providers:
        return problem(422, "unknown-provider", "Unknown research provider",
                       ", ".join(unknown_providers))
    if "webz.io" in payload.provider_ids:
        webz_credits = budget.get("webz_credits", 0)
        if (isinstance(webz_credits, bool) or not isinstance(webz_credits, int)
                or not 1 <= webz_credits <= 20):
            return problem(422, "invalid-provider-budget", "Invalid provider budget",
                           "Selecting webz.io requires budget.webz_credits between 1 and 20")
    # Seeds are request-scoped: `ResearchOrchestrator._run` builds a per-run
    # registry from the stored request. Replacing the shared provider list here
    # leaked one caller's seeds into every later search (R22 defect).
    try:
        record = orchestrator.submit(
            objective=payload.objective,
            request={"objective": payload.objective, "subjects": payload.subjects,
                     "facets": payload.facets, "seed_urls": payload.seed_urls,
                     "provider_ids": payload.provider_ids,
                     "retrieval": payload.retrieval},
            budget=budget)
    except ValueError as exc:
        return problem(422, "invalid-request", "Invalid research request", str(exc))
    if payload.wait:
        result = orchestrator.run(record["research_id"])
        return {"research_id": record["research_id"], "status": result.get("status"),
                "result": result}
    background.add_task(orchestrator.run, record["research_id"])
    return {"research_id": record["research_id"], "status": "accepted",
            "poll": f"/internet/research/{record['research_id']}"}


@router.get("/research")
def list_research(request: Request, limit: int = Query(default=25, ge=1, le=200)) -> dict[str, Any]:
    guard(request)
    return {"contract": "niblit.internet-research-index/1",
            "records": get_orchestrator().store.list_research(limit=limit)}


@router.get("/research/{research_id}")
def get_research(research_id: str, request: Request) -> Any:
    guard(request)
    try:
        result = get_orchestrator().result(research_id)
    except InternetStoreError as exc:
        return problem(404, "research-not-found", "Unknown research", str(exc))
    return result


@router.get("/research/{research_id}/events")
def research_events(research_id: str, request: Request) -> Any:
    guard(request)
    store = get_orchestrator().store
    try:
        store.get_research(research_id)
    except InternetStoreError as exc:
        return problem(404, "research-not-found", "Unknown research", str(exc))
    return {"research_id": research_id, "events": store.events(research_id)}


@router.post("/research/{research_id}/resume")
def resume_research(research_id: str, request: Request, background: BackgroundTasks) -> Any:
    guard(request, mutation=True)
    orchestrator = get_orchestrator()
    try:
        record = orchestrator.store.get_research(research_id)
    except InternetStoreError as exc:
        return problem(404, "research-not-found", "Unknown research", str(exc))
    if record["status"] in ("completed", "partial"):
        return {"research_id": research_id, "status": record["status"],
                "result": record["result"], "resumed": False}
    background.add_task(orchestrator.run, research_id)
    return {"research_id": research_id, "status": "accepted", "resumed": True}


@router.delete("/research/{research_id}")
def delete_research(research_id: str, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_orchestrator().store.delete_research(research_id)
    except InternetStoreError as exc:
        return problem(404, "research-not-found", "Unknown research", str(exc))


@router.post("/search")
def search(payload: ResearchQueryIn, request: Request) -> dict[str, Any]:
    guard(request)
    return get_orchestrator().search(payload.query, research_id=payload.research_id,
                                     limit=payload.limit, mode=payload.mode,
                                     relevant=payload.relevant,
                                     content_hashes=payload.content_hashes,
                                     label_version=payload.label_version)


class DiscoverIn(BaseModel):
    query: str = Field(min_length=2, max_length=500)
    limit: int = Field(default=10, ge=1, le=30)
    mode: Literal["lexical", "semantic", "hybrid"] = "lexical"
    max_sources: int = Field(default=6, ge=1, le=10)
    max_queries: int = Field(default=3, ge=1, le=8)
    deadline_ms: int = Field(default=90_000, ge=5_000, le=180_000)


@router.post("/search/discover")
def search_discover(payload: DiscoverIn, request: Request) -> Any:
    """Real Internet discovery for the Search workspace.

    Uses the existing Internet Manager pipeline; no second search backend and
    no sample data. A provider or acquisition failure is reported in
    ``incomplete_stages`` instead of being replaced with invented results.
    """
    guard(request, mutation=True)
    try:
        return get_orchestrator().discover(
            payload.query, limit=payload.limit, mode=payload.mode,
            max_sources=payload.max_sources, max_queries=payload.max_queries,
            deadline_ms=payload.deadline_ms)
    except ValueError as exc:
        return problem(422, "invalid-search", "Invalid search request", str(exc))
