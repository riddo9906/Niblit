"""Event triggers: start bounded work only when an event happens.

Events: new collab room message, new error/health alert, price alert crossing,
new approval. Each event runs one small, recorded action. When idle nothing
runs except one blocking wait on the collab room; there is no tick loop.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

router = APIRouter(prefix="/api/stack/triggers", tags=["stack-triggers"])

STATE_DIR = Path(os.environ.get("NIBLIT_STACK_STATE_DIR") or "D:/NiblitAIOS/data/stack")
FIRES_FILE = STATE_DIR / "trigger_fires.jsonl"
STATE_FILE = STATE_DIR / "trigger_state.json"
_LOCK = threading.RLock()
_STARTED = False
_THREAD: threading.Thread | None = None
COLLAB_ROOM = "agent-collab"
PRICE_WATCH_FILE = STATE_DIR / "price_alerts.json"


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat()


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _state() -> dict[str, Any]:
    data = _read_json(STATE_FILE, {})
    return data if isinstance(data, dict) else {}


def _save_state(state: dict[str, Any]) -> None:
    _write_json(STATE_FILE, state)


def list_fires(limit: int = 50) -> list[dict[str, Any]]:
    try:
        lines = FIRES_FILE.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for line in lines[-max(1, int(limit)):]:
        try:
            item = json.loads(line)
            if isinstance(item, dict):
                out.append(item)
        except ValueError:
            continue
    return out


def _run_trigger_action(kind: str, event: dict[str, Any]) -> dict[str, Any]:
    """One bounded, recorded action per event. No model call, no order, no send."""
    from modules import stack_health
    if kind == "health_failure":
        return {"action": "record_health_failure", "failed": event.get("failed") or []}
    if kind in ("error", "price_alert"):
        failed = event.get("failed") or [event.get("symbol") or kind]
        alert = stack_health.create_alert([str(x) for x in failed],
                                          str(event.get("detail") or ""),
                                          source=kind)
        return {"action": "alert", "alert_id": alert.get("id"), "state": alert.get("state")}
    if kind in ("approval", "approval_decided"):
        return {"action": "record_approval_event", "request_id": event.get("request_id"),
                "decision": event.get("decision") or "pending"}
    if kind == "collab_message":
        return {"action": "record_collab_event", "message_id": event.get("message_id"),
                "seq": event.get("seq")}
    return {"action": "record_only"}


def notify(kind: str, event: dict[str, Any] | None = None, *, source: str = "core") -> dict[str, Any]:
    event = dict(event or {})
    now = _now()
    fire_id = "fire-" + os.urandom(6).hex()
    result = _run_trigger_action(kind, event)
    record = {
        "id": fire_id, "kind": kind, "source": source,
        "at": now, "at_iso": _iso(now),
        "event": {k: (str(v)[:300] if isinstance(v, (dict, list)) else v) for k, v in event.items()},
        "result": result,
    }
    with _LOCK:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with FIRES_FILE.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        state = _state()
        state["last_fire_at"] = now
        state["last_fire_kind"] = kind
        state["fire_count"] = int(state.get("fire_count") or 0) + 1
        state["last_error"] = ""
        _save_state(state)
    return record


def _collab_watcher() -> None:
    """Blocking wait on the agent-collab room; wakes only on a new message."""
    after = int(_state().get("collab_after_seq") or 0)
    while True:
        try:
            from modules.agent_collab_room import get_store
            result = get_store().wait(COLLAB_ROOM, after=after, limit=20, wait_seconds=30)
            messages = result.get("messages") or []
            if messages:
                for msg in messages:
                    seq = int(msg.get("seq") or 0)
                    if seq <= after:
                        continue
                    after = seq
                    with _LOCK:
                        state = _state()
                        state["collab_after_seq"] = after
                        _save_state(state)
                    body = str(msg.get("body") or "")
                    if body.startswith("CLAIM "):
                        # Claims are coordination records, not work triggers.
                        continue
                    notify("collab_message", {
                        "message_id": msg.get("message_id"),
                        "seq": seq,
                        "sender": msg.get("sender_principal_id"),
                        "recipient": msg.get("recipient"),
                        "preview": body[:160],
                    }, source="collab_watcher")
            else:
                with _LOCK:
                    state = _state()
                    state["collab_watcher"] = "waiting"
                    state["collab_after_seq"] = after
                    state["last_wait_at"] = _now()
                    _save_state(state)
        except Exception as exc:
            with _LOCK:
                state = _state()
                state["collab_watcher"] = "error"
                state["last_error"] = f"{type(exc).__name__}: {str(exc)[:160]}"
                _save_state(state)
            time.sleep(5)


def ensure_started() -> None:
    # Event delivery is an in-process hook on the single collab post path
    # (agent_collab_room.CollabStore.post). No idle watcher thread and no poll
    # loop run here, so the stack does no work while idle.
    global _STARTED
    with _LOCK:
        if _STARTED:
            return
        _STARTED = True
        state = _state()
        state["collab_watcher"] = "event_hook"
        state["collab_delivery"] = "in-process post hook; no idle loop"
        _save_state(state)


def check_price_alerts(symbol: str, price: float) -> list[dict[str, Any]]:
    alerts = _read_json(PRICE_WATCH_FILE, [])
    if not isinstance(alerts, list):
        alerts = []
    fired: list[dict[str, Any]] = []
    changed = False
    for alert in alerts:
        if not isinstance(alert, dict) or alert.get("state") != "armed":
            continue
        if str(alert.get("symbol") or "").lower() != symbol.lower():
            continue
        threshold = float(alert.get("threshold") or 0)
        direction = str(alert.get("direction") or "above")
        hit = price >= threshold if direction == "above" else price <= threshold
        if hit:
            alert["state"] = "triggered"
            alert["triggered_at"] = _now()
            alert["triggered_price"] = price
            changed = True
            fired.append(notify("price_alert", {
                "symbol": symbol, "price": price, "threshold": threshold,
                "direction": direction, "alert_id": alert.get("id"),
                "failed": [f"price_alert:{symbol}"],
                "detail": f"{symbol} {direction} {threshold} at {price}",
            }, source="price_watch"))
    if changed:
        _write_json(PRICE_WATCH_FILE, alerts[-50:])
    return fired


@router.get("")
def trigger_status(limit: int = 20) -> dict[str, Any]:
    ensure_started()
    state = _state()
    return {"ok": True, "state": state, "fires": list_fires(limit),
            "price_alerts": _read_json(PRICE_WATCH_FILE, [])}


@router.get("/fires")
def trigger_fires(limit: int = 50) -> dict[str, Any]:
    return {"ok": True, "count": len(list_fires(limit)), "fires": list_fires(limit)}


@router.post("/collab/check")
def trigger_collab_check(limit: int = 20) -> dict[str, Any]:
    """Run one bounded read of new collab messages now (no loop)."""
    from modules.agent_collab_room import get_store
    state = _state()
    after = int(state.get("collab_after_seq") or 0)
    result = get_store().read(COLLAB_ROOM, after=after, limit=limit)
    fired = []
    for msg in result.get("messages") or []:
        seq = int(msg.get("seq") or 0)
        if seq <= after:
            continue
        after = seq
        body = str(msg.get("body") or "")
        if body.startswith("CLAIM "):
            continue
        fired.append(notify("collab_message", {
            "message_id": msg.get("message_id"), "seq": seq,
            "sender": msg.get("sender_principal_id"),
            "preview": body[:160],
        }, source="collab_check"))
    with _LOCK:
        state["collab_after_seq"] = after
        _save_state(state)
    return {"ok": True, "fired": len(fired), "fires": fired, "collab_after_seq": after}


@router.post("/price")
def register_price_alert(payload: dict[str, Any]) -> Any:
    symbol = str(payload.get("symbol") or "").strip()
    try:
        threshold = float(payload.get("threshold"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "threshold_required"}, status_code=400)
    if not symbol:
        return JSONResponse({"ok": False, "error": "symbol_required"}, status_code=400)
    direction = str(payload.get("direction") or "above")
    if direction not in ("above", "below"):
        direction = "above"
    alerts = _read_json(PRICE_WATCH_FILE, [])
    if not isinstance(alerts, list):
        alerts = []
    alert = {"id": "price-" + os.urandom(4).hex(), "symbol": symbol, "threshold": threshold,
             "direction": direction, "state": "armed", "created_at": _now()}
    alerts.append(alert)
    _write_json(PRICE_WATCH_FILE, alerts[-50:])
    return {"ok": True, "alert": alert}


@router.post("/price/check")
def trigger_price_check(payload: dict[str, Any]) -> Any:
    symbol = str(payload.get("symbol") or "").strip()
    try:
        price = float(payload.get("price"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "error": "price_required"}, status_code=400)
    fired = check_price_alerts(symbol, price)
    return {"ok": True, "symbol": symbol, "price": price, "fired": len(fired), "fires": fired}


@router.post("/event")
def trigger_event(payload: dict[str, Any]) -> Any:
    kind = str(payload.get("kind") or "").strip()
    if kind not in ("error", "health_failure", "approval", "approval_decided", "collab_message", "price_alert"):
        return JSONResponse({"ok": False, "error": "unsupported_event_kind"}, status_code=400)
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    record = notify(kind, event, source=str(payload.get("source") or "api"))
    return {"ok": True, "fire": record}
