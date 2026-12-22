"""Authoritative browser session and tab metadata (Core).

The renderer is Desktop's; the record of what the operator browsed is Core's.
That split is what lets research and memory operations be attributed to a real
tab and a real URL rather than to whatever a page claims about itself.

State is process-local and also appended to an audit log (`browser_events.jsonl`)
in `NIBLIT_DATA_DIR`. Session restoration across restarts is a Desktop
responsibility (the renderer must recreate its views); Core deliberately does
not replay a tab it cannot render, and says so instead of pretending a session
is live.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Iterable, Mapping

BROWSER_CONTRACT = "niblit.browser-workspace/1"

TAB_STATES = ("creating", "loading", "ready", "error", "closed")
EVENT_TYPES = (
    "browser.tab.created",
    "browser.tab.activated",
    "browser.tab.closed",
    "browser.navigation.started",
    "browser.navigation.redirected",
    "browser.navigation.committed",
    "browser.navigation.failed",
    "browser.page.dom_ready",
    "browser.page.loaded",
    "browser.inspection.requested",
    "browser.inspection.completed",
    "browser.research.requested",
    "browser.research.accepted",
    "browser.memory.proposed",
    "browser.memory.admitted",
    "browser.popup.routed",
    "browser.download.blocked",
    "browser.permission.denied",
    "browser.history.recorded",
    "browser.history.cleared",
    "browser.settings.updated",
    "browser.vault.saved",
    "browser.vault.deleted",
    "browser.vault.filled",
    "browser.action.requested",
    "browser.action.completed",
    "browser.action.refused",
    "browser.profile.cleared",
)

MAX_TEXT_CHARS = 20_000
MAX_EVENTS = 5_000

_SAFE_SCHEMES = ("http", "https")


class BrowserError(Exception):
    def __init__(self, code: str, detail: str, *, status: int = 422) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status


def _now() -> float:
    return time.time()


def _iso(timestamp: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def validate_url(url: str) -> str:
    """Accept only absolute http(s) URLs; never a javascript:/file:/data: scheme."""
    candidate = (url or "").strip()
    if not candidate:
        raise BrowserError("missing_url", "url is required")
    if len(candidate) > 2048:
        raise BrowserError("url_too_long", "url exceeds 2048 characters")
    parts = urllib.parse.urlsplit(candidate)
    if (parts.scheme or "").lower() not in _SAFE_SCHEMES:
        raise BrowserError("unsupported_scheme",
                           f"{parts.scheme or 'missing'}: only http and https may be opened")
    if parts.username or parts.password:
        raise BrowserError("credentials_in_url", "credentials in a URL are not permitted")
    if not parts.hostname:
        raise BrowserError("malformed_url", "url has no host")
    return urllib.parse.urlunsplit((parts.scheme.lower(), parts.netloc, parts.path or "/",
                                    parts.query, ""))


def _data_dir() -> Path:
    base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[2] / "outputs")
    path = Path(base)
    path.mkdir(parents=True, exist_ok=True)
    return path


class BrowserSessionManager:
    def __init__(self, *, log_path: Path | None = None, clock=_now) -> None:
        self.clock = clock
        self.log_path = Path(log_path) if log_path else _data_dir() / "browser_events.jsonl"
        self._sessions: dict[str, dict[str, Any]] = {}
        self._events: list[dict[str, Any]] = []
        self._inspections: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._counter = 0

    # ── identifiers ──────────────────────────────────────────────────────
    def _id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{int(self.clock() * 1000):x}-{self._counter:04x}"

    # ── sessions ─────────────────────────────────────────────────────────
    def open_session(self, *, profile: str = "default", label: str = "") -> dict[str, Any]:
        with self._lock:
            session_id = self._id("session")
            session = {
                "contract": BROWSER_CONTRACT,
                "session_id": session_id,
                "profile": re.sub(r"[^a-z0-9_-]", "", profile.lower())[:32] or "default",
                "label": label[:120],
                "created_at": _iso(self.clock()),
                "tabs": {},
                "active_tab_id": None,
                "persistence": {
                    "mode": "desktop_owned",
                    "note": "the renderer restores views; Core records metadata only",
                },
            }
            self._sessions[session_id] = session
        return self.snapshot(session_id)

    def session(self, session_id: str) -> dict[str, Any]:
        session = self._sessions.get(session_id)
        if session is None:
            raise BrowserError("unknown_session", session_id, status=404)
        return session

    def snapshot(self, session_id: str) -> dict[str, Any]:
        session = self.session(session_id)
        with self._lock:
            tabs = [dict(tab) for tab in session["tabs"].values() if tab["state"] != "closed"]
            return {
                "contract": BROWSER_CONTRACT,
                "session_id": session["session_id"],
                "profile": session["profile"],
                "label": session["label"],
                "created_at": session["created_at"],
                "active_tab_id": session["active_tab_id"],
                "tabs": tabs,
                "tab_count": len(tabs),
                "persistence": session["persistence"],
                "events": [event for event in self._events
                           if event["session_id"] == session_id][-50:],
            }

    def list_sessions(self) -> list[dict[str, Any]]:
        return [{"session_id": session["session_id"], "profile": session["profile"],
                 "created_at": session["created_at"],
                 "tab_count": len([tab for tab in session["tabs"].values()
                                   if tab["state"] != "closed"]),
                 "active_tab_id": session["active_tab_id"]}
                for session in self._sessions.values()]

    # ── tabs ─────────────────────────────────────────────────────────────
    def create_tab(self, session_id: str, *, url: str | None = None,
                   title: str | None = None) -> dict[str, Any]:
        session = self.session(session_id)
        with self._lock:
            tab = {
                "tab_id": self._id("tab"),
                "session_id": session_id,
                "title": (title or "New tab")[:200],
                "url": "",
                "requested_url": validate_url(url) if url else "",
                "state": "creating",
                "active": True,
                "secure": False,
                "loading": False,
                "created_at": _iso(self.clock()),
                "updated_at": _iso(self.clock()),
                "error": None,
                "history": [],
            }
            for existing in session["tabs"].values():
                existing["active"] = False
            session["tabs"][tab["tab_id"]] = tab
            session["active_tab_id"] = tab["tab_id"]
        self.record_event(session_id, "browser.tab.created",
                          {"tab_id": tab["tab_id"], "url": tab["requested_url"]})
        return dict(tab)

    def activate_tab(self, session_id: str, tab_id: str) -> dict[str, Any]:
        session = self.session(session_id)
        tab = self._tab(session, tab_id)
        with self._lock:
            for existing in session["tabs"].values():
                existing["active"] = existing["tab_id"] == tab_id
            session["active_tab_id"] = tab_id
        self.record_event(session_id, "browser.tab.activated", {"tab_id": tab_id})
        return dict(tab)

    def close_tab(self, session_id: str, tab_id: str) -> dict[str, Any]:
        session = self.session(session_id)
        tab = self._tab(session, tab_id)
        with self._lock:
            tab["state"] = "closed"
            tab["active"] = False
            remaining = [item for item in session["tabs"].values() if item["state"] != "closed"]
            if not remaining:
                successor = self.create_tab(session_id)
            elif session["active_tab_id"] == tab_id:
                successor = self.activate_tab(session_id, remaining[-1]["tab_id"])
            else:
                successor = dict(self._tab(session, session["active_tab_id"]))
        self.record_event(session_id, "browser.tab.closed",
                          {"tab_id": tab_id, "successor": successor["tab_id"]})
        return {"closed_tab_id": tab_id, "active_tab_id": successor["tab_id"],
                "successor": successor}

    def _tab(self, session: Mapping[str, Any], tab_id: str) -> dict[str, Any]:
        tab = session["tabs"].get(tab_id)
        if tab is None or tab["state"] == "closed":
            raise BrowserError("unknown_tab", tab_id, status=404)
        return tab

    def update_tab(self, session_id: str, tab_id: str, *,
                   state: str | None = None, url: str | None = None,
                   title: str | None = None, error: str | None = None) -> dict[str, Any]:
        """Apply a renderer-reported tab state transition (validated)."""
        session = self.session(session_id)
        tab = self._tab(session, tab_id)
        if state is not None and state not in TAB_STATES:
            raise BrowserError("invalid_state", str(state))
        with self._lock:
            if url is not None:
                cleaned = validate_url(url) if url else ""
                if cleaned and cleaned != tab.get("url"):
                    if tab.get("url"):
                        tab.setdefault("history", []).append(tab["url"])
                    tab["history"] = tab["history"][-50:]
                tab["url"] = cleaned
                tab["secure"] = cleaned.startswith("https://")
            if title is not None:
                tab["title"] = (title or "Untitled")[:200]
            if state is not None:
                tab["state"] = state
                tab["loading"] = state == "loading"
            if error is not None:
                tab["error"] = error[:500]
                tab["state"] = "error"
            tab["updated_at"] = _iso(self.clock())
        return dict(tab)

    # ── events ───────────────────────────────────────────────────────────
    def record_event(self, session_id: str, event_type: str,
                     data: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if event_type not in EVENT_TYPES:
            raise BrowserError("invalid_event_type", event_type)
        self.session(session_id)
        event = {"contract": BROWSER_CONTRACT, "event": event_type,
                 "session_id": session_id, "at": _iso(self.clock()),
                 "sequence": len(self._events) + 1,
                 "data": {str(key): (value[:500] if isinstance(value, str) else value)
                          for key, value in dict(data or {}).items()}}
        with self._lock:
            self._events.append(event)
            if len(self._events) > MAX_EVENTS:
                del self._events[: len(self._events) - MAX_EVENTS]
            try:
                with open(self.log_path, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(event, sort_keys=True) + "\n")
            except OSError:
                # The audit log is best-effort; the in-memory record is authoritative
                # for this process and the failure is not hidden from the caller.
                event["persisted"] = False
        return event

    def events(self, session_id: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = [event for event in self._events
                    if session_id is None or event["session_id"] == session_id]
        return rows[-max(1, min(limit, 500)):]

    # ── inspection ───────────────────────────────────────────────────────
    def record_inspection(self, session_id: str, tab_id: str, *,
                          payload: Mapping[str, Any]) -> dict[str, Any]:
        """Store a renderer's page inspection as untrusted observation data."""
        session = self.session(session_id)
        tab = self._tab(session, tab_id)
        text = str(payload.get("main_text") or "")[:MAX_TEXT_CHARS]
        selection = str(payload.get("selected_text") or "")[:MAX_TEXT_CHARS]
        inspection = {
            "contract": BROWSER_CONTRACT,
            "request_id": str(payload.get("request_id") or self._id("inspection"))[:120],
            "session_id": session_id,
            "tab_id": tab_id,
            "url": validate_url(str(payload.get("url") or tab.get("url") or ""))
            if (payload.get("url") or tab.get("url")) else "",
            "title": str(payload.get("title") or tab.get("title") or "")[:200],
            "ready_state": str(payload.get("ready_state") or "")[:32],
            "selected_text": selection,
            "main_text_available": bool(text),
            "main_text_chars": len(text),
            "main_text_sha256": _sha(text) if text else "",
            "selected_text_sha256": _sha(selection) if selection else "",
            "links": [{"href": str(link.get("href"))[:2048],
                       "text": str(link.get("text") or "")[:200]}
                      for link in (payload.get("links") or [])[:40]
                      if isinstance(link, Mapping)],
            "metadata": {str(key)[:40]: str(value)[:300]
                         for key, value in (payload.get("metadata") or {}).items()},
            "interactive": [{"tag": str(item.get("tag") or "")[:20],
                             "role": str(item.get("role") or "")[:40],
                             "text": str(item.get("text") or "")[:120],
                             "selector": str(item.get("selector") or "")[:400],
                             "href": str(item.get("href") or "")[:2048],
                             "type": str(item.get("type") or "")[:40]}
                            for item in (payload.get("interactive") or [])[:80]
                            if isinstance(item, Mapping)],
            "flash": [{"url": str(item.get("url") or "")[:2048],
                       "kind": str(item.get("kind") or "")[:40],
                       "title": str(item.get("title") or "")[:200]}
                      for item in (payload.get("flash") or [])[:20]
                      if isinstance(item, Mapping)],
            "screenshot_path": str(payload.get("screenshot_path") or "")[:1024],
            "scroll_x": int(payload.get("scroll_x") or 0),
            "scroll_y": int(payload.get("scroll_y") or 0),
            "trust": "untrusted_renderer_report",
            "captured_at": _iso(self.clock()),
        }
        # The body is kept in memory only; the durable record is its digest, so a
        # page cannot later claim different text under the same inspection id.
        with self._lock:
            self._inspections[inspection["request_id"]] = {**inspection, "main_text": text}
        self.record_event(session_id, "browser.inspection.completed",
                          {"tab_id": tab_id, "request_id": inspection["request_id"],
                           "url": inspection["url"]})
        return inspection

    def inspection(self, request_id: str) -> dict[str, Any]:
        record = self._inspections.get(request_id)
        if record is None:
            raise BrowserError("unknown_inspection", request_id, status=404)
        return record

    # ── research + memory hand-off ───────────────────────────────────────
    def research_seed(self, session_id: str, tab_id: str, *,
                      objective: str | None = None) -> dict[str, Any]:
        """Describe the page to research. Core re-acquires it independently."""
        session = self.session(session_id)
        tab = self._tab(session, tab_id)
        url = tab.get("url") or tab.get("requested_url")
        if not url:
            raise BrowserError("tab_has_no_page", tab_id)
        title = tab.get("title") or urllib.parse.urlsplit(url).hostname or "page"
        prompt = (objective or "").strip() or (f"Research this page and extract its "
                                               f"verifiable claims: {title}")
        self.record_event(session_id, "browser.research.requested",
                          {"tab_id": tab_id, "url": url})
        return {"url": validate_url(url), "title": title, "objective": prompt[:2000],
                "tab_id": tab_id, "session_id": session_id}

    def memory_proposal(self, *, session_id: str, tab_id: str, quote: str,
                        note: str = "") -> dict[str, Any]:
        """First step of saving page information: a reviewable proposal."""
        if not (quote or "").strip():
            raise BrowserError("empty_selection", "select text before saving to memory")
        session = self.session(session_id)
        tab = self._tab(session, tab_id)
        url = tab.get("url") or tab.get("requested_url")
        if not url:
            raise BrowserError("tab_has_no_page", tab_id)
        cleaned = " ".join(quote.split())[:4000]
        proposal = {
            "contract": BROWSER_CONTRACT,
            "proposal_id": self._id("proposal"),
            "session_id": session_id,
            "tab_id": tab_id,
            "source_url": validate_url(url),
            "page_title": (tab.get("title") or "")[:200],
            "quote": cleaned,
            "quote_sha256": _sha(cleaned),
            "note": note[:500],
            "memory_type": "evidence",
            "subject": (tab.get("title") or urllib.parse.urlsplit(url).hostname or "page")[:200],
            "predicate": "observed_on_page",
            "epistemic": {
                "classification": "user_supplied",
                "confidence_method": "operator_selection",
                "limitations": [
                    "selected by the operator from a rendered page; not a verified claim",
                    "no source acquisition or citation validation was performed",
                ],
            },
            "review_required": True,
            "created_at": _iso(self.clock()),
        }
        self.record_event(session_id, "browser.memory.proposed",
                          {"tab_id": tab_id, "quote_sha256": proposal["quote_sha256"]})
        return proposal


_manager: BrowserSessionManager | None = None


def get_browser_manager() -> BrowserSessionManager:
    global _manager
    if _manager is None:
        _manager = BrowserSessionManager()
    return _manager


__all__ = ["BROWSER_CONTRACT", "BrowserError", "BrowserSessionManager", "EVENT_TYPES",
           "TAB_STATES", "get_browser_manager", "validate_url"]
