"""modules/ndc_live_proxy.py — Core proxy for Niblit Desktop Commander live feed."""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from pathlib import Path

from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

NDC_URL = os.getenv("NIBLIT_NDC_URL", "http://127.0.0.1:8796").rstrip("/")
# Observation and operator control deliberately use different NDC identities.
NIBLIT_TOKEN_FILE = Path(
    os.getenv("NIBLIT_NDC_CLIENT_TOKEN_FILE", r"D:\NiblitAIOS\runtime-state\ndc-niblit.token")
)
OPERATOR_TOKEN_FILE = Path(
    os.getenv("NIBLIT_NDC_LOOPBACK_TOKEN_FILE", r"D:\NiblitAIOS\runtime-state\ndc-loopback.token")
)
# The phone is its own client of Core, with its own credential and its own
# allowlist. It does not borrow the desktop's door or the operator token.
PHONE_TOKEN_FILE = Path(
    os.getenv("NIBLIT_NDC_PHONE_TOKEN_FILE", r"D:\NiblitAIOS\runtime-state\ndc-phone.token")
)
PHONE_CLIENT_ID = "niblit-phone"
DESKTOP_CLIENT_ID = "desktop-ui"
CLIENT_IDS = frozenset({PHONE_CLIENT_ID, DESKTOP_CLIENT_ID})
# A phone may drive input and the overlay marker. It may not move the
# permission level, and it may not stop anything: there is no stop to give it.
PHONE_ALLOWED_DESKTOP_ACTIONS = frozenset({
    "input.click", "input.double_click", "input.right_click", "input.move",
    "input.drag", "input.scroll", "input.type", "input.key", "input.hotkey",
    "input.hold", "input.release_held",
    "window.activate", "overlay.set_border", "overlay.clear",
})
# Input needs the app's Modify level. It is held only while a lease is live.
LEASE_NDC_LEVEL = 2
STREAM_BUSY_RETRY_SECONDS = 15
# A viewer that sent no chunk for this long no longer owns the one live view.
# Without a bound, an aborted image request keeps the view claimed forever and
# every later viewer is refused. Bounded on purpose.
STREAM_VIEW_IDLE_SECONDS = 10.0
_DEFAULT_CORE_ORIGINS = (
    "http://127.0.0.1:5173,http://localhost:5173,"
    "http://127.0.0.1:4173,http://localhost:4173,"
    "tauri://localhost,http://tauri.localhost,https://tauri.localhost,"
    "http://127.0.0.1:5000,http://localhost:5000,https://niblit.local"
)
CORE_ALLOWED_ORIGINS = frozenset(
    item.strip() for item in os.getenv(
        "NIBLIT_NDC_CORE_ORIGINS",
        os.getenv("NIBLIT_UI_ORIGINS", _DEFAULT_CORE_ORIGINS),
    ).split(",") if item.strip()
)
ALLOWED_DESKTOP_ACTIONS = frozenset({
    "input.click", "input.double_click", "input.right_click", "input.move",
    "input.drag", "input.scroll", "input.type", "input.key", "input.hotkey",
    "input.hold", "input.release_held",
    "window.activate", "overlay.set_border", "overlay.clear",
    "security.set_level",
})
CONTROL_LEASE_SILENCE_SECONDS = 5.0
# Access ends in exactly three ways. Anything else is not an ending.
END_REASONS = frozenset({"lease_expiry", "disconnect", "governed_termination"})
HELD_RELEASE_TIMEOUT_SECONDS = 3.0
LEASE_SWEEP_SECONDS = 1.0
MUTATING_LEASE_ACTIONS = frozenset({
    "input.click", "input.double_click", "input.right_click", "input.move",
    "input.drag", "input.scroll", "input.type", "input.key", "input.hotkey",
    "input.hold", "input.release_held",
    "window.activate", "overlay.set_border", "overlay.clear",
})

router = APIRouter(prefix="/api/ndc/live", tags=["ndc-live"])


def _release_held_input() -> tuple[dict | None, str | None]:
    """Ask the desktop app to let go of every key and button it holds down.

    The app, not this proxy, knows what is held: it is the process that sent the
    down events and the only one that can send the matching ups. This runs
    before a lease is marked ended, so an ending never leaves a key down.
    """
    try:
        with httpx.Client(
            timeout=HELD_RELEASE_TIMEOUT_SECONDS, trust_env=False, follow_redirects=False,
        ) as client:
            r = client.post(
                f"{NDC_URL}/api/v1/invoke",
                json={"action": "input.release_held", "params": {}},
                headers=_operator_headers(),
            )
            if r.status_code >= 400:
                return None, f"ndc_{r.status_code}:{r.text[:200]}"
            payload = r.json()
            result = payload.get("result") if isinstance(payload, dict) and "result" in payload else payload
            return (result if isinstance(result, dict) else {"raw": result}), None
    except httpx.HTTPError as exc:
        return None, f"{type(exc).__name__}:{exc}"[:300]
    except HTTPException as exc:
        return None, f"ndc_credential_{exc.status_code}:{exc.detail}"[:300]


def _ndc_invoke(action: str, params: dict, *, timeout: float = 5.0) -> dict | None:
    """Call one named app action. Used only by this proxy's own bookkeeping."""
    try:
        with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
            r = client.post(
                f"{NDC_URL}/api/v1/invoke",
                json={"action": action, "params": params},
                headers=_operator_headers(),
            )
            if r.status_code >= 400:
                return None
            payload = r.json()
            return payload.get("result") if isinstance(payload, dict) and "result" in payload else payload
    except (httpx.HTTPError, HTTPException, ValueError):
        return None


def _ndc_permission_level() -> int | None:
    try:
        with httpx.Client(timeout=5, trust_env=False, follow_redirects=False) as client:
            r = client.get(f"{NDC_URL}/api/v1/state", headers=_operator_headers())
            if r.status_code >= 400:
                return None
            status = (r.json() or {}).get("status")
            level = ((status or {}).get("permissions") or {}).get("level")
            return int(level) if isinstance(level, int) else None
    except (httpx.HTTPError, HTTPException, ValueError):
        return None


def _ndc_set_level(level: int, reason: str) -> bool:
    return _ndc_invoke(
        "security.set_level",
        {"level": int(level), "confirm": True, "reason": reason[:200]},
    ) is not None


class LiveViewSlots:
    """One live view at a time, across every Niblit viewer.

    The desktop app holds one capture loop. This registry names which viewer
    holds that loop, so a second viewer is told who is watching instead of
    being given a second capture.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._owner: dict | None = None

    def claim(self, client: str, holder_id: str | None, session_label: str | None) -> dict | None:
        with self._lock:
            if self._owner is not None:
                idle = time.time() - float(
                    self._owner.get("last_frame_at", self._owner.get("since", 0.0))
                )
                same_viewer = bool(
                    holder_id
                    and self._owner.get("client") == client
                    and self._owner.get("holder_id") == holder_id
                    and self._owner.get("session_label") == session_label
                )
                if idle > STREAM_VIEW_IDLE_SECONDS:
                    # The holder stopped sending without ending its view.
                    self._owner = None
                elif same_viewer:
                    # The same viewer changed monitor or FPS and reconnected. It
                    # replaces its own view; this is still one viewer, one capture.
                    self._owner = None
                else:
                    return None
            self._owner = {
                "view_id": f"view_{uuid.uuid4().hex[:10]}",
                "client": client,
                "holder_id": holder_id,
                "session_label": session_label,
                "since": time.time(),
                "last_frame_at": time.time(),
            }
            return dict(self._owner)

    def release(self, view_id: str) -> None:
        with self._lock:
            if self._owner is not None and self._owner["view_id"] == view_id:
                self._owner = None

    def touch(self, view_id: str) -> None:
        """Record that this view is still delivering: it is not stale."""
        with self._lock:
            if self._owner is not None and self._owner["view_id"] == view_id:
                self._owner["last_frame_at"] = time.time()

    def snapshot(self) -> dict | None:
        with self._lock:
            return dict(self._owner) if self._owner is not None else None


VIEW_SLOTS = LiveViewSlots()


class LiveSessionLog:
    """One row per live session: holder, lease, start, last heartbeat, ending."""

    def __init__(self, limit: int = 200) -> None:
        self._lock = threading.Lock()
        self._rows: list[dict] = []
        self._limit = limit

    def start(self, lease: dict) -> dict:
        row = {
            "session_id": f"sess_{uuid.uuid4().hex[:12]}",
            # The client names the door the holder came through, so a phone
            # session is never read as a desktop one.
            "client": lease.get("client"),
            "holder_id": lease["holder_id"],
            "session_label": lease["session_label"],
            "lease_id": lease["lease_id"],
            "started_at": lease["acquired_at"],
            "last_heartbeat_at": lease["last_heartbeat_at"],
            "ended_at": None,
            "ended_reason": None,
            "ended_note": None,
            "released_input": None,
            "release_error": None,
        }
        with self._lock:
            self._rows.append(row)
            del self._rows[:-self._limit]
        return dict(row)

    def _open_locked(self, lease_id: str) -> dict | None:
        for row in reversed(self._rows):
            if row["lease_id"] == lease_id and row["ended_at"] is None:
                return row
        return None

    def heartbeat(self, lease_id: str, ts: float) -> None:
        with self._lock:
            row = self._open_locked(lease_id)
            if row is not None:
                row["last_heartbeat_at"] = ts

    def end(
        self,
        lease_id: str,
        reason: str,
        *,
        released: dict | None = None,
        release_error: str | None = None,
        note: str | None = None,
        ts: float | None = None,
    ) -> dict | None:
        if reason not in END_REASONS:
            raise ValueError(f"Unknown end reason '{reason}'")
        ended_at = time.time() if ts is None else ts
        with self._lock:
            row = self._open_locked(lease_id)
            if row is None:
                return None
            row["ended_at"] = ended_at
            row["ended_reason"] = reason
            row["ended_note"] = note
            row["released_input"] = released
            row["release_error"] = release_error
            return dict(row)

    def rows(self, limit: int = 25) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._rows[-max(1, limit):]]


LIVE_SESSIONS = LiveSessionLog()


class ControlLeaseState:
    def __init__(self, silence_timeout_s: float = CONTROL_LEASE_SILENCE_SECONDS) -> None:
        self._lock = threading.Lock()
        self.silence_timeout_s = silence_timeout_s
        self._active: dict | None = None
        self._audit_log: list[dict] = []

    def _record_audit(self, event: str, detail: dict) -> None:
        entry = {
            "ts": round(time.time(), 3),
            "event": event,
            "lease_id": detail.get("lease_id"),
            "holder_id": detail.get("holder_id"),
            "session_label": detail.get("session_label"),
            "reason": detail.get("reason"),
        }
        self._audit_log.append(entry)
        if len(self._audit_log) > 200:
            self._audit_log = self._audit_log[-200:]

    def _expire_if_silent_locked(self, now: float) -> None:
        cur = self._active
        if cur is None:
            return
        if (now - cur["last_heartbeat_at"]) > self.silence_timeout_s:
            # Let go of held input first: the lease is not ended until the
            # machine no longer holds anything the holder pressed.
            released, release_error = _release_held_input()
            expired = dict(cur, status="expired", reason="lease_expiry")
            self._active = None
            LIVE_SESSIONS.end(
                cur["lease_id"], "lease_expiry",
                released=released, release_error=release_error, ts=now,
            )
            self._record_audit("lease_expired", expired)

    def snapshot(self, now: float | None = None) -> dict | None:
        ts = time.time() if now is None else now
        with self._lock:
            self._expire_if_silent_locked(ts)
            if self._active is None:
                return None
            rem = max(0.0, round(self.silence_timeout_s - (ts - self._active["last_heartbeat_at"]), 3))
            return {**self._active, "seconds_until_silence_expiry": rem}

    def audit_entries(self, limit: int = 50) -> list[dict]:
        with self._lock:
            return list(self._audit_log[-max(1, min(200, limit)):])

    def acquire(self, holder_id: str, session_label: str,
                client: str = DESKTOP_CLIENT_ID, now: float | None = None) -> dict:
        if client not in CLIENT_IDS:
            raise HTTPException(400, {"code": "unknown_client", "message": f"Unknown client '{client}'"})
        h = holder_id.strip()
        s = session_label.strip()
        if not h:
            raise HTTPException(400, "holder_id is required")
        if not s:
            raise HTTPException(400, "session_label is required for control lease acquisition")
        ts = time.time() if now is None else now
        with self._lock:
            self._expire_if_silent_locked(ts)
            if self._active is not None:
                if self._active["holder_id"] == h and self._active["session_label"] == s:
                    self._active["last_heartbeat_at"] = ts
                    self._record_audit("lease_renewed", self._active)
                    return dict(self._active)
                self._record_audit("lease_conflict", {
                    "lease_id": self._active["lease_id"],
                    "holder_id": h,
                    "session_label": s,
                    "reason": f"held_by:{self._active['holder_id']}:{self._active['session_label']}",
                })
                raise HTTPException(
                    409,
                    {
                        "code": "lease_conflict",
                        "message": f"Active control lease held by '{self._active['holder_id']}' "
                                   f"({self._active['session_label']})",
                    },
                )
            lease = {
                "lease_id": f"lease_{uuid.uuid4().hex[:12]}",
                "client": client,
                "holder_id": h,
                "session_label": s,
                "acquired_at": ts,
                "last_heartbeat_at": ts,
                "silence_timeout_s": self.silence_timeout_s,
            }
            # Input needs the app's Modify level, so the level is raised for the
            # holder and for nobody else. The level seen before is recorded, and
            # it is put back the moment this lease ends.
            level_before = _ndc_permission_level()
            raised = False
            if level_before is not None and level_before < LEASE_NDC_LEVEL:
                raised = _ndc_set_level(
                    LEASE_NDC_LEVEL, f"control lease {lease['lease_id']} held by {h}",
                )
            lease["ndc_level_before"] = level_before
            lease["ndc_level_raised"] = raised
            self._active = lease
            LIVE_SESSIONS.start(lease)
            self._record_audit("lease_acquired", lease)
            return dict(lease)

    def heartbeat(self, lease_id: str, holder_id: str | None = None, now: float | None = None) -> dict:
        ts = time.time() if now is None else now
        with self._lock:
            self._expire_if_silent_locked(ts)
            if self._active is None or self._active["lease_id"] != lease_id:
                raise HTTPException(409, "Control lease is not active or lease_id is stale")
            if holder_id and self._active["holder_id"] != holder_id.strip():
                raise HTTPException(403, "Lease holder mismatch")
            self._active["last_heartbeat_at"] = ts
            LIVE_SESSIONS.heartbeat(self._active["lease_id"], ts)
            self._record_audit("lease_heartbeat", self._active)
            return dict(self._active)

    def _end_locked(self, reason: str, *, note: str | None = None,
                    ts: float | None = None) -> dict:
        """End the current session in one place, in one order.

        Every ending goes through here, so held input is always let go before
        the lease stops existing. That order is the whole point: after an
        ending the user's software must not be left holding a key.
        """
        if reason not in END_REASONS:
            raise ValueError(f"Unknown end reason '{reason}'")
        cur = dict(self._active)
        released, release_error = _release_held_input()
        # Put the app back to the level it held before this lease. Input is no
        # longer permitted once the lease is gone, for any client.
        level_before = cur.get("ndc_level_before")
        level_restored = False
        if isinstance(level_before, int):
            level_restored = _ndc_set_level(level_before, f"control lease ended: {reason}")
        self._active = None
        row = LIVE_SESSIONS.end(
            cur["lease_id"], reason, released=released,
            release_error=release_error, note=note, ts=ts,
        )
        self._record_audit(
            "session_ended", dict(cur, reason=reason, ended_reason=reason),
        )
        return {"lease": cur, "session": row, "released_input": released,
                "release_error": release_error, "ndc_level_restored": level_restored,
                "ndc_level": level_before}

    def release(self, lease_id: str | None = None, reason: str = "disconnect",
                note: str | None = None, now: float | None = None) -> dict:
        ts = time.time() if now is None else now
        if reason not in END_REASONS:
            raise HTTPException(400, {
                "code": "unknown_end_reason",
                "message": f"Access ends only by {sorted(END_REASONS)}; '{reason}' is not one of them",
            })
        with self._lock:
            self._expire_if_silent_locked(ts)
            if self._active is None:
                return {"released": False, "reason": "no_active_lease"}
            if lease_id and self._active["lease_id"] != lease_id:
                raise HTTPException(409, "Cannot release a lease with a mismatched lease_id")
            ended = self._end_locked(reason, note=note, ts=ts)
            return {"released": True, "lease": ended["lease"], "session": ended["session"],
                    "released_input": ended["released_input"],
                    "release_error": ended["release_error"],
                    "ndc_level_restored": ended.get("ndc_level_restored"),
                    "ndc_level": ended.get("ndc_level")}

    def terminate(self, note: str | None = None, now: float | None = None) -> dict:
        """End the live session by governed termination. Not a stop: a decision."""
        ts = time.time() if now is None else now
        with self._lock:
            self._expire_if_silent_locked(ts)
            if self._active is None:
                return {"ended": False, "reason": "no_active_session"}
            ended = self._end_locked("governed_termination", note=note, ts=ts)
            return {"ended": True, **ended}

    def end_for_holder(self, holder_id: str | None, session_label: str | None,
                       reason: str = "disconnect", now: float | None = None) -> dict:
        """End the session whose stream just went away."""
        if not holder_id:
            return {"ended": False, "reason": "no_holder_named"}
        ts = time.time() if now is None else now
        with self._lock:
            self._expire_if_silent_locked(ts)
            cur = self._active
            if cur is None or cur["holder_id"] != holder_id.strip():
                return {"ended": False, "reason": "holder_does_not_hold_lease"}
            if session_label and cur["session_label"] != session_label.strip():
                return {"ended": False, "reason": "holder_does_not_hold_lease"}
            ended = self._end_locked(reason, note="live stream closed", ts=ts)
            return {"ended": True, **ended}

    def require_holder_for_action(
        self,
        action: str,
        lease_id: str | None,
        holder_id: str | None,
        session_label: str | None,
        now: float | None = None,
    ) -> dict | None:
        if action not in MUTATING_LEASE_ACTIONS:
            return None
        ts = time.time() if now is None else now
        with self._lock:
            self._expire_if_silent_locked(ts)
            cur = self._active
            if cur is None:
                self._record_audit("mutation_rejected", {
                    "lease_id": lease_id,
                    "holder_id": holder_id,
                    "session_label": session_label,
                    "reason": f"no_active_lease_for:{action}",
                })
                raise HTTPException(423, {
                    "code": "lease_required",
                    "message": f"Active single-holder control lease required before '{action}'",
                })
            lbl = (session_label or "").strip()
            if not lbl:
                self._record_audit("mutation_rejected", {
                    "lease_id": cur["lease_id"],
                    "holder_id": holder_id,
                    "session_label": None,
                    "reason": f"missing_session_label_for:{action}",
                })
                raise HTTPException(400, {
                    "code": "session_label_required",
                    "message": f"session_label is required for '{action}'",
                })
            if (lease_id and lease_id != cur["lease_id"]) or (holder_id and holder_id.strip() != cur["holder_id"]) or lbl != cur["session_label"]:
                self._record_audit("mutation_rejected", {
                    "lease_id": lease_id or cur["lease_id"],
                    "holder_id": holder_id or cur["holder_id"],
                    "session_label": lbl,
                    "reason": f"lease_mismatch_for:{action}",
                })
                raise HTTPException(409, {
                    "code": "lease_mismatch",
                    "message": "Caller lease_id, holder_id, or session_label does not match active lease holder",
                })
            cur["last_heartbeat_at"] = ts
            return dict(cur)


CONTROL_LEASE = ControlLeaseState()


def _lease_sweeper() -> None:
    """End a silent lease even when no request arrives to notice the silence.

    Without this, a holder that stops sending heartbeats would keep the lease
    (and anything it holds down) until the next request happened to check.
    """
    while True:
        time.sleep(LEASE_SWEEP_SECONDS)
        try:
            CONTROL_LEASE.snapshot()
        except Exception:  # noqa: BLE001 - the sweeper must never die
            pass


threading.Thread(target=_lease_sweeper, name="ndc-lease-sweeper", daemon=True).start()


class OverlayRectModel(BaseModel):
    model_config = ConfigDict(extra="ignore")
    x: int
    y: int
    w: int
    h: int


class OverlayStateModel(BaseModel):
    """Carrier only. The desktop app owns every value here.

    Every field is optional on purpose. A field the app does not emit stays
    None. It must never be replaced with a default here, because a default is a
    value the app never said.
    """

    model_config = ConfigDict(extra="ignore")
    active: bool | None = None
    mode: str | None = None
    target_type: str | None = None
    resolved_target_type: str | None = None
    monitor: int | None = None
    hwnd: int | None = None
    thickness_px: int | None = None
    color_hex: str | None = None
    keep_live_viewport_anchored: bool | None = None
    bounds: OverlayRectModel | None = None
    resolved_bounds: OverlayRectModel | None = None
    live_endpoints: dict[str, str] | list[str] | None = None
    updated_at: float | None = None
    verified: bool | None = None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    return int(value) if isinstance(value, int) else None


def _as_text(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def _normalize_rect(raw: object) -> dict[str, int] | None:
    """Map a rect to x/y/w/h. An unset rect is None, not a zero rect."""
    if isinstance(raw, dict):
        if all(k in raw for k in ("x", "y", "w", "h")):
            return {
                "x": int(raw["x"]),
                "y": int(raw["y"]),
                "w": int(raw["w"]),
                "h": int(raw["h"]),
            }
        if all(k in raw for k in ("left", "top", "width", "height")):
            return {
                "x": int(raw["left"]),
                "y": int(raw["top"]),
                "w": int(raw["width"]),
                "h": int(raw["height"]),
            }
    if isinstance(raw, (list, tuple)) and len(raw) >= 4:
        x0, y0, x1, y1 = int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])
        return {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0}
    return None


def _normalize_endpoints(raw: object) -> dict[str, str] | list[str] | None:
    """Keep the app's real endpoint paths. The app sends a dict; a list is kept too."""
    if isinstance(raw, dict):
        pairs = {
            str(key): value for key, value in raw.items()
            if isinstance(key, str) and isinstance(value, str) and value.strip()
        }
        return pairs or None
    if isinstance(raw, list):
        items = [ep for ep in raw if isinstance(ep, str) and ep.strip()]
        return items or None
    return None


def normalize_overlay_state(payload: object) -> dict:
    src = payload.get("overlay_state") if isinstance(payload, dict) and isinstance(payload.get("overlay_state"), dict) else payload
    raw = src if isinstance(src, dict) else {}
    model = OverlayStateModel(
        active=raw["active"] if isinstance(raw.get("active"), bool) else None,
        mode=_as_text(raw.get("mode")),
        target_type=_as_text(raw.get("target_type")),
        resolved_target_type=_as_text(raw.get("resolved_target_type")),
        monitor=_as_int(raw.get("monitor")),
        hwnd=_as_int(raw.get("hwnd")),
        thickness_px=_as_int(raw.get("thickness_px")),
        color_hex=_as_text(raw.get("color_hex")),
        keep_live_viewport_anchored=(
            raw["keep_live_viewport_anchored"]
            if isinstance(raw.get("keep_live_viewport_anchored"), bool) else None
        ),
        bounds=_normalize_rect(raw.get("bounds")),
        # The app emits both. Older payloads emit only bounds, which is still
        # the app's own rect, so it is carried rather than invented.
        resolved_bounds=_normalize_rect(raw.get("resolved_bounds") or raw.get("bounds")),
        live_endpoints=_normalize_endpoints(raw.get("live_endpoints")),
        updated_at=(
            float(raw["updated_at"])
            if isinstance(raw.get("updated_at"), (int, float))
            and not isinstance(raw.get("updated_at"), bool)
            else None
        ),
        verified=raw["verified"] if isinstance(raw.get("verified"), bool) else None,
    )
    return model.model_dump()


def _ndc_refusal(response: httpx.Response, action: str) -> JSONResponse:
    """Carry the app's refusal through with its name, never as a success."""
    try:
        payload = response.json()
    except ValueError:
        payload = {}
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        error = {"code": "ndc_error", "message": response.text[:300], "detail": {}}
    return JSONResponse(
        status_code=response.status_code,
        content={
            "ok": False,
            "verified": False,
            "action": action,
            "code": error.get("code"),
            "message": error.get("message"),
            "error": error,
            "request_id": payload.get("request_id") if isinstance(payload, dict) else None,
        },
    )


def _passthrough_refusal(response: httpx.Response, body: bytes) -> Response:
    """Give the caller the app's own status code and Retry-After, unchanged."""
    headers: dict[str, str] = {}
    retry_after = response.headers.get("retry-after")
    if retry_after:
        headers["Retry-After"] = retry_after
    try:
        payload = json.loads(body) if body else None
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
        content = {**payload, "ok": False, "verified": False,
                   "upstream_status": response.status_code}
    else:
        content = {
            "ok": False,
            "verified": False,
            "upstream_status": response.status_code,
            "code": f"ndc_http_{response.status_code}",
            "message": body.decode("utf-8", "replace")[:300],
        }
    return JSONResponse(status_code=response.status_code, content=content, headers=headers)


def _token_headers(token_file: Path, identity: str) -> dict[str, str]:
    if not token_file.is_file():
        raise HTTPException(503, f"Desktop Commander {identity} credential unavailable")
    token = token_file.read_text(encoding="utf-8").strip()
    if not token:
        raise HTTPException(503, f"Desktop Commander {identity} credential is empty")
    return {"Authorization": f"Bearer {token}"}


def _ndc_headers() -> dict[str, str]:
    """Least-privilege Niblit identity for observation requests only."""
    return _token_headers(NIBLIT_TOKEN_FILE, "Niblit read-only")


def _operator_headers() -> dict[str, str]:
    """Separate local-operator identity for the existing human control surface."""
    return _token_headers(OPERATOR_TOKEN_FILE, "local-operator")


def _approved_ui_origin(origin: str | None, referer: str | None) -> bool:
    if origin:
        return origin in CORE_ALLOWED_ORIGINS
    if referer:
        parsed = urlparse(referer)
        if parsed.scheme and parsed.netloc:
            return f"{parsed.scheme}://{parsed.netloc}" in CORE_ALLOWED_ORIGINS
    return False


def _phone_token_matches(token: str) -> bool:
    import hmac

    try:
        expected = PHONE_TOKEN_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HTTPException(503, f"Phone client credential unavailable: {exc.strerror}") from exc
    if not expected:
        raise HTTPException(503, "Phone client credential is empty")
    return hmac.compare_digest(token, expected)


def _require_local_request(request: Request, *, operator: bool = False) -> str:
    """Check the caller and return its client id.

    Two clients reach this proxy, each on its own path:

    * ``desktop-ui`` from the browser app: loopback plus an approved origin.
    * ``niblit-phone`` from the mobile gateway: loopback plus its own bearer
      token. The gateway is a server, so it sends no origin; the token takes
      the place of the origin check and is strictly stronger.
    """
    host = request.client.host if request.client else ""
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise HTTPException(403, "Niblit Desktop Commander proxy is loopback-only")

    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        if not token:
            raise HTTPException(401, {"code": "client_token_missing",
                                      "message": "Bearer token is empty"})
        if not _phone_token_matches(token):
            raise HTTPException(401, {"code": "client_token_invalid",
                                      "message": "Bearer token is not a known client"})
        return PHONE_CLIENT_ID

    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    fetch_site = request.headers.get("sec-fetch-site", "")
    if fetch_site == "cross-site" and not _approved_ui_origin(origin, referer):
        raise HTTPException(403, "Cross-site desktop requests are not permitted")

    if origin and origin not in CORE_ALLOWED_ORIGINS:
        raise HTTPException(403, "Origin is not an approved Niblit UI origin")
    if operator and not origin:
        raise HTTPException(403, "The local operator control surface requires a UI origin")
    return DESKTOP_CLIENT_ID


def capture_live_frame_payload(monitor: int = 0, max_width: int = 1280, quality: int = 75) -> dict:
    """Fetch one live JPEG frame from NDC and return a GUFF Vision payload."""
    import base64

    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        try:
            r = client.get(
                f"{NDC_URL}/api/v1/live/frame",
                params={"monitor": monitor, "max_width": max_width, "quality": quality},
                headers=_ndc_headers(),
            )
            r.raise_for_status()
            return {
                "base64": base64.b64encode(r.content).decode("ascii"),
                "monitor": monitor,
                "mime_type": "image/jpeg",
                "source": "ndc_live_frame",
            }
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Desktop Commander live frame unavailable") from exc


class DesktopControlBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str = Field(min_length=3, max_length=64)
    params: dict = Field(default_factory=dict)
    lease_id: str | None = Field(default=None, max_length=64)
    holder_id: str | None = Field(default=None, max_length=128)
    session_label: str | None = Field(default=None, max_length=128)


class LeaseActionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: str = Field(default="acquire", pattern="^(acquire|heartbeat|release)$")
    holder_id: str | None = Field(default=None, max_length=128)
    session_label: str | None = Field(default=None, max_length=128)
    lease_id: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="disconnect", max_length=64)
    note: str | None = Field(default=None, max_length=200)


class SessionTerminateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str | None = Field(default=None, max_length=200)


@router.get("/state")
def ndc_live_state(request: Request):
    _require_local_request(request)
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        try:
            st = client.get(f"{NDC_URL}/api/v1/state", headers=_ndc_headers())
            st.raise_for_status()
            disp = client.post(
                f"{NDC_URL}/api/v1/invoke",
                json={"action": "display.list", "params": {}},
                headers=_ndc_headers(),
            )
            disp.raise_for_status()
            return {"state": st.json(), "displays": disp.json().get("result", {})}
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Desktop Commander state unavailable") from exc


@router.get("/overlay")
def ndc_live_overlay_get(request: Request):
    _require_local_request(request)
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        try:
            r = client.get(f"{NDC_URL}/api/v1/live/overlay", headers=_ndc_headers())
            if r.status_code == 404:
                r = client.post(
                    f"{NDC_URL}/api/v1/invoke",
                    json={"action": "overlay.state", "params": {}},
                    headers=_ndc_headers(),
                )
            r.raise_for_status()
            payload = r.json()
            raw_state = payload.get("result") if isinstance(payload, dict) and "result" in payload else payload
            return {"overlay_state": normalize_overlay_state(raw_state)}
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Desktop Commander overlay state unavailable") from exc


@router.get("/lease")
def ndc_live_lease_get(request: Request):
    _require_local_request(request)
    return {
        "lease": CONTROL_LEASE.snapshot(),
        "viewer": VIEW_SLOTS.snapshot(),
        "audit": CONTROL_LEASE.audit_entries(25),
        "sessions": LIVE_SESSIONS.rows(10),
        "end_reasons": sorted(END_REASONS),
    }


@router.post("/lease")
def ndc_live_lease_mutate(body: LeaseActionBody, request: Request):
    client = _require_local_request(request, operator=True)
    if body.operation == "acquire":
        lease = CONTROL_LEASE.acquire(
            body.holder_id or "", body.session_label or "", client=client,
        )
        return {"status": "acquired", "lease": lease}
    if body.operation == "heartbeat":
        if not body.lease_id:
            raise HTTPException(400, "lease_id is required for lease heartbeat")
        lease = CONTROL_LEASE.heartbeat(body.lease_id, body.holder_id)
        return {"status": "heartbeat", "lease": lease}
    released = CONTROL_LEASE.release(body.lease_id, body.reason, body.note)
    return {"status": "released", **released}


@router.post("/session/terminate")
def ndc_live_session_terminate(body: SessionTerminateBody, request: Request):
    """Governed session termination: an operator decision, with a stated note."""
    _require_local_request(request, operator=True)
    ended = CONTROL_LEASE.terminate(note=body.note)
    return {"status": "ended" if ended.get("ended") else "no_session", **ended}


@router.get("/sessions")
def ndc_live_sessions(request: Request, limit: int = 25):
    _require_local_request(request)
    return {"sessions": LIVE_SESSIONS.rows(min(max(1, int(limit)), 100)),
            "end_reasons": sorted(END_REASONS)}


@router.post("/overlay")
def ndc_live_overlay_set(body: DesktopControlBody, request: Request):
    client = _require_local_request(request, operator=True)
    allowed = PHONE_ALLOWED_DESKTOP_ACTIONS if client == PHONE_CLIENT_ID else ALLOWED_DESKTOP_ACTIONS
    if body.action not in {"overlay.set_border", "overlay.clear"} or body.action not in allowed:
        raise HTTPException(403, f"Overlay action '{body.action}' is not permitted")
    active_lease = CONTROL_LEASE.require_holder_for_action(
        body.action, body.lease_id, body.holder_id, body.session_label,
    )
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        try:
            r = client.post(
                f"{NDC_URL}/api/v1/invoke",
                json={"action": body.action, "params": body.params},
                headers=_operator_headers(),
            )
            if r.status_code >= 400:
                return _ndc_refusal(r, body.action)
            data = r.json()
            raw_state = data.get("result") if isinstance(data, dict) and "result" in data else data
            return {
                "status": data.get("status", "ok") if isinstance(data, dict) else "ok",
                "lease_id": active_lease["lease_id"] if active_lease else None,
                "overlay_state": normalize_overlay_state(raw_state),
            }
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Desktop Commander overlay control unavailable") from exc


@router.get("/frame")
def ndc_live_frame(
    request: Request, monitor: int = 0, max_width: int = 960, quality: int = 40,
):
    _require_local_request(request)
    with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
        try:
            r = client.get(
                f"{NDC_URL}/api/v1/live/frame",
                params={"monitor": monitor, "max_width": max_width, "quality": quality},
                headers=_ndc_headers(),
            )
            r.raise_for_status()
            return Response(content=r.content, media_type="image/jpeg", headers={"Cache-Control": "no-store"})
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Desktop Commander frame unavailable") from exc


@router.get("/stream")
async def ndc_live_stream(
    request: Request, monitor: int = 0, fps: int = 60, max_width: int = 960,
    quality: int = 40, holder_id: str | None = None, session_label: str | None = None,
):
    """Carry the app's MJPEG stream. MJPEG only: there is no second channel."""
    caller = _require_local_request(request)
    # One view across every viewer. A second viewer is told who is watching.
    view = VIEW_SLOTS.claim(caller, holder_id, session_label)
    if view is None:
        holder = VIEW_SLOTS.snapshot() or {}
        return JSONResponse(
            status_code=429,
            headers={"Retry-After": str(STREAM_BUSY_RETRY_SECONDS)},
            content={
                "ok": False,
                "verified": False,
                "code": "live_view_busy",
                "message": (
                    f"The live view is already held by '{holder.get('client')}' "
                    f"({holder.get('holder_id')}). Only one viewer may capture the screen."
                ),
                "detail": {
                    "held_by": holder.get("client"),
                    "held_by_holder": holder.get("holder_id"),
                    "held_since": holder.get("since"),
                    "retry_after_seconds": STREAM_BUSY_RETRY_SECONDS,
                },
            },
        )
    client = httpx.AsyncClient(timeout=None, trust_env=False, follow_redirects=False)
    try:
        upstream_request = client.build_request(
            "GET",
            f"{NDC_URL}/api/v1/live/stream",
            params={"monitor": monitor, "fps": fps, "max_width": max_width, "quality": quality},
            headers=_ndc_headers(),
        )
        upstream = await client.send(upstream_request, stream=True)
    except httpx.HTTPError as exc:
        await client.aclose()
        VIEW_SLOTS.release(view["view_id"])
        raise HTTPException(503, "Desktop Commander live stream unavailable") from exc

    if upstream.status_code >= 400:
        # The app's own status and retry hint go to the caller unchanged. A 429
        # is the app saying "one stream at a time"; turning it into a 503 would
        # report the app as broken when it is working as designed.
        try:
            body = await upstream.aread()
        finally:
            await upstream.aclose()
            await client.aclose()
            VIEW_SLOTS.release(view["view_id"])
        return _passthrough_refusal(upstream, body)

    async def _proxy():
        try:
            async for chunk in upstream.aiter_bytes():
                if await request.is_disconnected():
                    break
                VIEW_SLOTS.touch(view["view_id"])
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()
            VIEW_SLOTS.release(view["view_id"])
            # The stream is the live view. When it goes away the holder has
            # disconnected, and that ends the session the governed way. A
            # same-holder reconnect (monitor or FPS change) is not a disconnect.
            current = VIEW_SLOTS.snapshot()
            replaced = bool(
                current
                and holder_id
                and current.get("client") == caller
                and current.get("holder_id") == holder_id
                and current.get("session_label") == session_label
            )
            if not replaced:
                CONTROL_LEASE.end_for_holder(holder_id, session_label, reason="disconnect")

    return StreamingResponse(
        _proxy(),
        media_type="multipart/x-mixed-replace; boundary=frame",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate"},
    )


@router.post("/control")
def ndc_live_control(body: DesktopControlBody, request: Request):
    # Human-operated controls retain the separate local-operator credential.
    client = _require_local_request(request, operator=True)
    allowed = PHONE_ALLOWED_DESKTOP_ACTIONS if client == PHONE_CLIENT_ID else ALLOWED_DESKTOP_ACTIONS
    if body.action not in allowed:
        raise HTTPException(403, {
            "code": "action_not_permitted",
            "message": f"Action '{body.action}' is not permitted for client '{client}'",
        })
    active_lease = CONTROL_LEASE.require_holder_for_action(
        body.action, body.lease_id, body.holder_id, body.session_label,
    )
    with httpx.Client(timeout=10, trust_env=False, follow_redirects=False) as client:
        try:
            r = client.post(
                f"{NDC_URL}/api/v1/invoke",
                json={"action": body.action, "params": body.params},
                headers=_operator_headers(),
            )
            if r.status_code >= 400:
                return _ndc_refusal(r, body.action)
            payload = r.json()
            if isinstance(payload, dict) and active_lease:
                return {**payload, "lease_id": active_lease["lease_id"]}
            return payload
        except httpx.HTTPError as exc:
            raise HTTPException(503, "Desktop Commander control unavailable") from exc
