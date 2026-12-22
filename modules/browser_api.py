"""HTTP surface for the Browser Workspace, hosted by the existing Core app.

Same authentication policy as the rest of Core (`control_api.guard`) and the
same RFC 9457 problem documents. The Desktop renderer reports what it did; Core
validates it, records it, and performs the two privileged operations itself.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from modules.browser.session import BrowserError, get_browser_manager
from modules.browser.settings import BrowserSettingsError, get_browser_settings
from modules.browser.history import get_browser_history
from modules.browser.vault import VaultError, get_browser_vault
from modules.browser.action import get_browser_action_store
from modules.control_api import guard
from modules.internet.api import get_orchestrator
from modules.internet.plan import SeedUrlProvider, build_registry
from modules.memory_intel.api import get_engine
from modules import telemetry

router = APIRouter(prefix="/browser", tags=["browser"])

RESEARCH_CONTRACT = "niblit.internet-research/1"


def _problem(status: int, problem_type: str, title: str, detail: str) -> JSONResponse:
    return JSONResponse(status_code=status, media_type="application/problem+json", content={
        "type": f"https://niblit.local/problems/{problem_type}",
        "title": title, "status": status, "detail": detail,
        "niblit_pillar": "core",
    })


class SessionIn(BaseModel):
    profile: str = Field(default="default", max_length=32)
    label: str = Field(default="", max_length=120)


class TabIn(BaseModel):
    url: str | None = Field(default=None, max_length=2048)
    title: str | None = Field(default=None, max_length=200)


class TabStateIn(BaseModel):
    state: Literal["creating", "loading", "ready", "error", "closed"] | None = None
    url: str | None = Field(default=None, max_length=2048)
    title: str | None = Field(default=None, max_length=200)
    error: str | None = Field(default=None, max_length=500)
    event: str | None = Field(default=None, max_length=80)


class EventIn(BaseModel):
    event: str = Field(min_length=3, max_length=80)
    data: dict[str, Any] = Field(default_factory=dict)


class InspectionIn(BaseModel):
    session_id: str
    tab_id: str
    request_id: str = Field(default="", max_length=120)
    url: str = Field(default="", max_length=2048)
    title: str = Field(default="", max_length=200)
    ready_state: str = Field(default="", max_length=32)
    selected_text: str = Field(default="", max_length=20000)
    main_text: str = Field(default="", max_length=20000)
    links: list[dict[str, Any]] = Field(default_factory=list, max_length=40)
    metadata: dict[str, Any] = Field(default_factory=dict)
    interactive: list[dict[str, Any]] = Field(default_factory=list, max_length=80)
    flash: list[dict[str, Any]] = Field(default_factory=list, max_length=20)
    screenshot_path: str = Field(default="", max_length=1024)
    scroll_x: int = 0
    scroll_y: int = 0


class HistoryIn(BaseModel):
    url: str = Field(min_length=1, max_length=2048)
    title: str = Field(default="", max_length=200)
    profile: str = Field(default="default", max_length=32)
    session_id: str = Field(default="", max_length=120)
    tab_id: str = Field(default="", max_length=120)


class VaultSaveIn(BaseModel):
    site_url: str = Field(min_length=1, max_length=2048)
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=1024)


class VaultFillTicketIn(BaseModel):
    site_url: str = Field(default="", max_length=2048)


class VaultConsumeIn(BaseModel):
    ticket: str = Field(min_length=1, max_length=200)


class ActionReportIn(BaseModel):
    observation: dict[str, Any] = Field(default_factory=dict)
    error: str = Field(default="", max_length=500)
    status: Literal["completed", "failed"] = "completed"


class ResearchFromPageIn(BaseModel):
    session_id: str
    tab_id: str
    objective: str = Field(default="", max_length=2000)
    retrieval: dict[str, Any] = Field(default_factory=dict)
    wait: bool = False


class MemoryProposalIn(BaseModel):
    session_id: str
    tab_id: str
    quote: str = Field(min_length=1, max_length=4000)
    note: str = Field(default="", max_length=500)


class MemoryAdmitIn(BaseModel):
    proposal: dict[str, Any]
    reviewed: bool = False


@router.get("/capabilities")
def capabilities(request: Request) -> dict[str, Any]:
    guard(request)
    manager = get_browser_manager()
    return {
        "contract": "niblit.browser-workspace/1",
        "renderer": {"owner": "desktop", "engine": "platform_webview",
                     "note": "Core never renders or proxies page content"},
        "coordination": {"sessions": True, "tabs": True, "events": True,
                         "inspection_records": True,
                         "event_types": list(__import__(
                             "modules.browser.session", fromlist=["EVENT_TYPES"]).EVENT_TYPES)},
        "operations": {
            "research_this_page": "core re-acquires the URL through the Internet Manager",
            "save_selection": "proposal → review → admission as user_supplied evidence",
            "inspect": "renderer report, stored as untrusted observation with text digest",
            "history": "core-owned SQLite history under the Niblit data directory",
            "settings": "core-owned browser settings incl. adblock toggle and allow list",
            "vault": "passwords encrypted with Windows DPAPI; listing never returns a password",
            "actions": "model browser actions need a one-time Core approval; renderer reports observation",
        },
        "sessions": manager.list_sessions(),
    }


@router.post("/sessions", status_code=201)
def open_session(payload: SessionIn, request: Request) -> dict[str, Any]:
    guard(request, mutation=True)
    return get_browser_manager().open_session(profile=payload.profile, label=payload.label)


@router.get("/sessions")
def list_sessions(request: Request) -> dict[str, Any]:
    guard(request)
    return {"contract": "niblit.browser-workspace/1",
            "sessions": get_browser_manager().list_sessions()}


@router.get("/sessions/{session_id}")
def get_session(session_id: str, request: Request) -> Any:
    guard(request)
    try:
        return get_browser_manager().snapshot(session_id)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser session error",
                        exc.detail)


@router.post("/sessions/{session_id}/tabs", status_code=201)
def create_tab(session_id: str, payload: TabIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_browser_manager().create_tab(session_id, url=payload.url,
                                                title=payload.title)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser tab error", exc.detail)


@router.post("/sessions/{session_id}/tabs/{tab_id}/activate")
def activate_tab(session_id: str, tab_id: str, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_browser_manager().activate_tab(session_id, tab_id)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser tab error", exc.detail)


@router.delete("/sessions/{session_id}/tabs/{tab_id}")
def close_tab(session_id: str, tab_id: str, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_browser_manager().close_tab(session_id, tab_id)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser tab error", exc.detail)


@router.post("/sessions/{session_id}/tabs/{tab_id}/state")
def update_tab_state(session_id: str, tab_id: str, payload: TabStateIn,
                     request: Request) -> Any:
    guard(request, mutation=True)
    manager = get_browser_manager()
    try:
        tab = manager.update_tab(session_id, tab_id, state=payload.state, url=payload.url,
                                 title=payload.title, error=payload.error)
        if payload.event:
            manager.record_event(session_id, payload.event,
                                 {"tab_id": tab_id, "url": tab.get("url"),
                                  "title": tab.get("title")})
        return tab
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser tab error", exc.detail)


@router.get("/sessions/{session_id}/events")
def session_events(session_id: str, request: Request, limit: int = 100) -> Any:
    guard(request)
    try:
        return {"contract": "niblit.browser-workspace/1",
                "events": get_browser_manager().events(session_id, limit=limit)}
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser session error",
                        exc.detail)


@router.post("/sessions/{session_id}/events", status_code=201)
def record_event(session_id: str, payload: EventIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_browser_manager().record_event(session_id, payload.event, payload.data)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser event error", exc.detail)


@router.post("/inspect", status_code=201)
def inspect(payload: InspectionIn, request: Request) -> Any:
    guard(request, mutation=True)
    manager = get_browser_manager()
    try:
        manager.record_event(payload.session_id, "browser.inspection.requested",
                             {"tab_id": payload.tab_id, "request_id": payload.request_id})
        record = manager.record_inspection(
            payload.session_id, payload.tab_id,
            payload={"request_id": payload.request_id, "url": payload.url,
                     "title": payload.title, "ready_state": payload.ready_state,
                     "selected_text": payload.selected_text, "main_text": payload.main_text,
                     "links": payload.links, "metadata": payload.metadata,
                     "interactive": payload.interactive, "flash": payload.flash,
                     "screenshot_path": payload.screenshot_path,
                     "scroll_x": payload.scroll_x, "scroll_y": payload.scroll_y})
        return record
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("-", "-").replace("_", "-"),
                        "Browser inspection error", exc.detail)


@router.get("/inspections/{request_id}")
def get_inspection(request_id: str, request: Request) -> Any:
    guard(request)
    try:
        record = get_browser_manager().inspection(request_id)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Inspection not found",
                        exc.detail)
    return {key: value for key, value in record.items() if key != "main_text"} | {
        "main_text_excerpt": (record.get("main_text") or "")[:2000],
        "main_text_retained": "process memory only; digest is the durable record",
    }


@router.post("/research", status_code=202)
def research_page(payload: ResearchFromPageIn, request: Request,
                  background: BackgroundTasks) -> Any:
    """Research the active page. Core acquires the source itself."""
    guard(request, mutation=True)
    manager = get_browser_manager()
    try:
        seed = manager.research_seed(payload.session_id, payload.tab_id,
                                     objective=payload.objective)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Browser research error",
                        exc.detail)
    orchestrator = get_orchestrator()
    orchestrator._providers = [SeedUrlProvider([seed["url"]]), *[
        provider for provider in build_registry() if provider.provider_id != "seed_urls"]]
    trace_id = telemetry.current_trace_id()
    record = orchestrator.submit(
        objective=seed["objective"],
        request={"objective": seed["objective"], "subjects": [], "facets": [],
                 "seed_urls": [seed["url"]], "retrieval": payload.retrieval,
                 "browser": {"session_id": payload.session_id, "tab_id": payload.tab_id,
                             "page_url": seed["url"], "page_title": seed["title"]}},
        budget={"max_queries": 2, "max_sources": 2, "per_query_results": 1,
                "deadline_ms": 120_000},
        trace_id=trace_id)
    manager.record_event(payload.session_id, "browser.research.accepted",
                         {"tab_id": payload.tab_id, "research_id": record["research_id"],
                          "trace_id": trace_id})
    if payload.wait:
        result = orchestrator.run(record["research_id"])
        return {"research_id": record["research_id"], "status": result.get("status"),
                "result": result, "browser": {"session_id": payload.session_id,
                                              "tab_id": payload.tab_id}}
    background.add_task(orchestrator.run, record["research_id"])
    return {"research_id": record["research_id"], "status": "accepted",
            "trace_id": trace_id,
            "poll": f"/internet/research/{record['research_id']}",
            "browser": {"session_id": payload.session_id, "tab_id": payload.tab_id}}


@router.post("/memory-proposal", status_code=201)
def memory_proposal(payload: MemoryProposalIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        return get_browser_manager().memory_proposal(
            session_id=payload.session_id, tab_id=payload.tab_id,
            quote=payload.quote, note=payload.note)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Memory proposal error",
                        exc.detail)


@router.post("/memory-proposal/admit", status_code=201)
def admit_memory(payload: MemoryAdmitIn, request: Request) -> Any:
    """Second step: admit a reviewed proposal as `user_supplied` evidence."""
    guard(request, mutation=True)
    proposal = payload.proposal or {}
    manager = get_browser_manager()
    quote = str(proposal.get("quote") or "")
    if not quote:
        return _problem(422, "empty-selection", "Nothing selected", "proposal.quote is empty")
    from modules.browser.session import _sha

    if proposal.get("quote_sha256") and proposal["quote_sha256"] != _sha(quote):
        return _problem(409, "proposal-tampered", "Proposal changed",
                        "quote does not match the recorded digest; create a new proposal")
    if not payload.reviewed:
        return _problem(409, "review-required", "Review required",
                        "the operator must review the proposal before admission")
    engine = get_engine()
    evidence = [{
        "evidence_id": None,
        "source_id": "browser:" + _sha(str(proposal.get("source_url") or ""))[:16],
        "relationship": "user_selected",
        "quote": quote,
        "content_sha256": _sha(quote),
    }]
    try:
        record = engine.create(
            memory_type="evidence",
            subject={"name": str(proposal.get("subject") or "browser page")[:200]},
            predicate="observed_on_page",
            object_value={"property": "observed_on_page", "kind": "selection",
                          "text": quote, "source_url": proposal.get("source_url"),
                          "page_title": proposal.get("page_title"),
                          "content_sha256": _sha(quote)},
            validity={"valid_from": None, "valid_until": None},
            epistemic={"classification": "user_supplied",
                       "confidence_method": "operator_selection",
                       "limitations": ["selected from a rendered page; not a validated claim"]},
            provenance={"research_id": None, "source_ids": [], "evidence_ids": [],
                        "trace_id": telemetry.current_trace_id(),
                        "browser": {"session_id": proposal.get("session_id"),
                                    "tab_id": proposal.get("tab_id"),
                                    "source_url": proposal.get("source_url"),
                                    "proposal_id": proposal.get("proposal_id")}},
            evidence=evidence, actor="browser")
    except Exception as exc:  # MemoryValidationError and policy refusals
        return _problem(409, "memory-admission-refused", "Memory admission refused",
                        f"{type(exc).__name__}: {exc}"[:400])
    try:
        manager.record_event(str(proposal.get("session_id") or ""), "browser.memory.admitted",
                             {"tab_id": proposal.get("tab_id"),
                              "memory_id": record["memory_id"]})
    except BrowserError:
        pass  # the memory record stands even if the session is gone
    return {"memory": record, "proposal_id": proposal.get("proposal_id"),
            "classification": "user_supplied",
            "note": "stored as a user-supplied observation, not a source-supported claim"}


# ── settings ───────────────────────────────────────────────────────────────
@router.get("/settings")
def get_settings(request: Request) -> Any:
    guard(request)
    return {"contract": "niblit.browser-workspace/1", "settings": get_browser_settings().load()}


@router.put("/settings")
def put_settings(payload: dict[str, Any], request: Request) -> Any:
    guard(request, mutation=True)
    try:
        settings = get_browser_settings().update(payload)
    except BrowserSettingsError as exc:
        return _problem(422, exc.code.replace("_", "-"), "Invalid browser setting", exc.detail)
    return {"contract": "niblit.browser-workspace/1", "settings": settings}


# ── history ────────────────────────────────────────────────────────────────
@router.post("/history", status_code=201)
def record_history(payload: HistoryIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        entry = get_browser_history().record(
            payload.url, title=payload.title, profile=payload.profile,
            session_id=payload.session_id, tab_id=payload.tab_id)
    except BrowserError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "History error", exc.detail)
    try:
        get_browser_manager().record_event(
            payload.session_id, "browser.history.recorded",
            {"tab_id": payload.tab_id, "url": entry["url"], "history_id": entry["id"]})
    except BrowserError:
        pass
    return {"contract": "niblit.browser-workspace/1", "entry": entry}


@router.get("/history")
def list_history(request: Request, q: str = "", limit: int = 100, profile: str | None = None) -> Any:
    guard(request)
    entries = get_browser_history().list(query=q, limit=limit, profile=profile)
    return {"contract": "niblit.browser-workspace/1", "entries": entries, "count": len(entries)}


@router.delete("/history")
def clear_history(request: Request, profile: str | None = None, session_id: str = "") -> Any:
    guard(request, mutation=True)
    removed = get_browser_history().clear(profile=profile)
    if session_id:
        try:
            get_browser_manager().record_event(session_id, "browser.history.cleared", {"removed": removed})
        except BrowserError:
            pass
    return {"contract": "niblit.browser-workspace/1", "removed": removed}


@router.delete("/history/{entry_id}")
def delete_history_entry(entry_id: int, request: Request) -> Any:
    guard(request, mutation=True)
    removed = get_browser_history().delete(entry_id)
    if not removed:
        return _problem(404, "history-entry-not-found", "History entry not found", str(entry_id))
    return {"contract": "niblit.browser-workspace/1", "deleted": entry_id}


# ── password vault (OS secure store) ───────────────────────────────────────
@router.get("/vault")
def list_vault(request: Request) -> Any:
    guard(request)
    vault = get_browser_vault()
    entries = vault.list_entries()
    return {"contract": "niblit.browser-workspace/1", "entries": entries, "count": len(entries),
            "protector": vault.protector.name,
            "note": "passwords are encrypted with the OS store; listing never returns a password"}


@router.post("/vault", status_code=201)
def save_vault(payload: VaultSaveIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        entry = get_browser_vault().save(
            site_url=payload.site_url, username=payload.username, password=payload.password)
    except VaultError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Vault error", exc.detail)
    return {"contract": "niblit.browser-workspace/1", "entry": entry,
            "note": "stored encrypted with the OS secure store"}


@router.delete("/vault/{entry_id}")
def delete_vault_entry(entry_id: int, request: Request) -> Any:
    guard(request, mutation=True)
    if not get_browser_vault().delete(entry_id):
        return _problem(404, "vault-entry-not-found", "Vault entry not found", str(entry_id))
    return {"contract": "niblit.browser-workspace/1", "deleted": entry_id}


@router.post("/vault/{entry_id}/fill-ticket", status_code=201)
def vault_fill_ticket(entry_id: int, payload: VaultFillTicketIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        ticket = get_browser_vault().issue_fill_ticket(entry_id, origin_url=payload.site_url)
    except VaultError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Vault error", exc.detail)
    return {"contract": "niblit.browser-workspace/1", **ticket}


@router.post("/vault/fill/consume")
def vault_fill_consume(payload: VaultConsumeIn, request: Request) -> Any:
    guard(request, mutation=True)
    try:
        credentials = get_browser_vault().consume_fill_ticket(payload.ticket)
    except VaultError as exc:
        return _problem(exc.status, exc.code.replace("_", "-"), "Vault error", exc.detail)
    return {"contract": "niblit.browser-workspace/1", **credentials}


# ── approved browser actions (renderer execution + observation) ────────────
@router.get("/actions")
def list_actions(request: Request, session_id: str | None = None, status: str = "pending",
                 limit: int = 50) -> Any:
    guard(request)
    actions = get_browser_action_store().list(
        session_id=session_id, status=status or None, limit=limit)
    return {"contract": "niblit.browser-workspace/1", "actions": actions, "count": len(actions)}


@router.post("/actions/{action_id}/result")
def report_action_result(action_id: str, payload: ActionReportIn, request: Request) -> Any:
    guard(request, mutation=True)
    store = get_browser_action_store()
    try:
        action = store.complete(
            action_id, observation=payload.observation,
            error=payload.error, status=payload.status)
    except KeyError:
        return _problem(404, "action-not-found", "Browser action not found", action_id)
    except ValueError as exc:
        return _problem(409, "action-already-resolved", "Browser action already resolved", str(exc))
    try:
        get_browser_manager().record_event(
            action["session_id"], "browser.action.completed",
            {"tab_id": action["tab_id"], "action_id": action_id,
             "action": action["action"], "status": action["status"]})
    except BrowserError:
        pass
    return {"contract": "niblit.browser-workspace/1", "action": action}
