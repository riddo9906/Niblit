"""Bounded real-request health checks for the Niblit stack.

Every probe sends a real request to the running service. Nothing here restarts
a service, changes trading state or places an order. Results and alerts are
stored as JSON under D:/NiblitAIOS/data/stack for the desktop and phone views.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter

router = APIRouter(prefix="/api/stack", tags=["stack"])

REPO = Path(__file__).resolve().parents[1]
STATE_DIR = Path(os.environ.get("NIBLIT_STACK_STATE_DIR") or "D:/NiblitAIOS/data/stack")
HEALTH_FILE = STATE_DIR / "health.json"
ALERTS_FILE = STATE_DIR / "alerts.json"
MAP_FILE = REPO / "config" / "service_map.r23.json"

DEFAULT_MODEL_ID = "qwen3-4b"


def _iso(ts: float | None = None) -> str:
    return datetime.fromtimestamp(ts if ts is not None else time.time(), timezone.utc).isoformat()


def _now() -> float:
    return time.time()


def _ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)


def _read_json(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _write_json(path: Path, data: Any) -> None:
    _ensure_state_dir()
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _service_map() -> dict[str, Any]:
    data = _read_json(MAP_FILE, {})
    return data if isinstance(data, dict) else {}


def _http_json(url: str, *, method: str = "GET", payload: Any = None,
               timeout: float = 8.0) -> tuple[int, Any, str]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(body), ""
            except ValueError:
                return resp.status, body, ""
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        try:
            return exc.code, json.loads(body), ""
        except ValueError:
            return exc.code, body, ""
    except Exception as exc:
        return 0, None, f"{type(exc).__name__}: {exc}"


def _probe(name: str, fn) -> tuple[str, dict[str, Any]]:
    started = time.perf_counter()
    try:
        result = fn()
    except Exception as exc:  # A probe must never crash the endpoint.
        result = {"ok": False, "status": "error", "detail": f"{type(exc).__name__}: {exc}"}
    result["latency_ms"] = int((time.perf_counter() - started) * 1000)
    return name, result


def _admission_state() -> dict[str, Any]:
    """Read task admission state from the ledger without changing it."""
    ledger = ""
    try:
        for line in (REPO / ".env").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("NIBLIT_MEMORY_LAB_LEDGER="):
                ledger = line.split("=", 1)[1].strip()
                break
    except OSError:
        pass
    if not ledger or not Path(ledger).is_file():
        return {"state": "unknown"}
    try:
        db = sqlite3.connect(Path(ledger).resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
        try:
            row = db.execute("SELECT state, owner, started FROM task_admission WHERE singleton=1").fetchone()
        finally:
            db.close()
        if not row:
            return {"state": "idle"}
        return {"state": str(row[0]), "owner": str(row[1] or ""), "started": float(row[2] or 0)}
    except Exception as exc:
        return {"state": "unknown", "error": type(exc).__name__}


def probe_core_chat() -> dict[str, Any]:
    admission = _admission_state()
    if admission.get("state") == "quarantined":
        return {"ok": False, "status": "fail",
                "detail": f"inference slot quarantined by {admission.get('owner')}; owner recovery needs operator confirmation",
                "admission": admission}
    smap = _service_map()
    url = ((smap.get("models") or {}).get("core_chat_url") or "http://127.0.0.1:8801/v1/inference/chat")
    model = str(smap.get("default_model_id") or DEFAULT_MODEL_ID)
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": "Reply with the single word pong."}],
        "stream": False,
        "max_tokens": 4,
    }
    code, data, err = _http_json(url, method="POST", payload=payload, timeout=90)
    if code == 200 and isinstance(data, dict):
        choices = data.get("choices") or []
        content = ""
        if choices and isinstance(choices[0], dict):
            content = str(((choices[0].get("message") or {}).get("content")) or "").strip()
        ok = bool(content)
        return {"ok": ok, "status": "ok" if ok else "fail",
                "detail": f"model={data.get('model', model)} reply={content[:40]!r}" if ok else "empty reply",
                "admission": admission}
    if code == 503:
        msg = ""
        if isinstance(data, dict):
            error = data.get("error") or {}
            msg = str(error.get("message") or error.get("code") or data)
        return {"ok": False, "status": "fail",
                "detail": "inference slot busy: " + (msg or "admission busy")[:200],
                "admission": admission}
    return {"ok": False, "status": "fail",
            "detail": f"core chat HTTP {code} {err or (str(data)[:150] if data is not None else '')}",
            "admission": admission}


def probe_cloud_models() -> dict[str, Any]:
    smap = _service_map()
    models_url = ((smap.get("models") or {}).get("cloud_models_url") or "http://127.0.0.1:8791/v1/models")
    health_url = ((smap.get("models") or {}).get("cloud_health_url") or "http://127.0.0.1:8791/health")
    expected = str(smap.get("default_model_id") or DEFAULT_MODEL_ID)
    code, data, err = _http_json(models_url, timeout=8)
    if code != 200 or not isinstance(data, dict):
        return {"ok": False, "status": "fail", "detail": f"models HTTP {code} {err or ''}".strip()}
    ids = [str(item.get("id")) for item in (data.get("data") or []) if isinstance(item, dict)]
    hcode, health, herr = _http_json(health_url, timeout=8)
    default_model = health.get("default_model") if isinstance(health, dict) else None
    ok = expected in ids and (default_model in (None, expected))
    return {"ok": ok, "status": "ok" if ok else "fail",
            "detail": f"models={ids} default={default_model} expected={expected}",
            "default_model": default_model, "models": ids}


def probe_memory_desk() -> dict[str, Any]:
    probes = (_service_map().get("probes") or {})
    cfg = probes.get("memory_desk") or {}
    health_url = cfg.get("health_url") or "http://127.0.0.1:8772/api/health"
    status_url = cfg.get("status_url") or "http://127.0.0.1:8772/api/status"
    code, data, err = _http_json(health_url, timeout=8)
    if code != 200:
        return {"ok": False, "status": "fail", "detail": f"health HTTP {code} {err or ''}".strip()}
    scode, status, serr = _http_json(status_url, timeout=20)
    if scode != 200 or not isinstance(status, dict):
        return {"ok": False, "status": "fail", "detail": f"status HTTP {scode} {serr or ''}".strip()}
    memory = status.get("memory") or {}
    counts = memory.get("counts") if isinstance(memory, dict) else None
    ok = bool(memory) and isinstance(counts, list)
    return {"ok": ok, "status": "ok" if ok else "fail",
            "detail": f"ledger counts={len(counts) if counts else 0}",
            "admission": _admission_state()}


def probe_mt5_adapter() -> dict[str, Any]:
    probes = (_service_map().get("probes") or {})
    cfg = probes.get("mt5_adapter") or {}
    url = cfg.get("health_url") or "http://127.0.0.1:8793/health"
    code, data, err = _http_json(url, timeout=8)
    if code != 200 or not isinstance(data, dict):
        return {"ok": False, "status": "fail", "detail": f"health HTTP {code} {err or ''}".strip()}
    connected = bool(data.get("terminal_connected"))
    ok = data.get("status") == "ok" and connected
    return {"ok": ok, "status": "ok" if ok else "fail",
            "detail": f"status={data.get('status')} terminal_connected={connected} mode=demo-read-only",
            "terminal_connected": connected}


def probe_gateways() -> dict[str, Any]:
    gateways = ((_service_map().get("probes") or {}).get("gateways") or [])
    items: dict[str, Any] = {}
    failed: list[str] = []

    def one(gw: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        name = str(gw.get("name") or gw.get("url"))
        url = str(gw.get("url") or "")
        code, data, err = _http_json(url, timeout=10)
        ok = code == 200
        detail = f"HTTP {code}"
        if isinstance(data, dict):
            status = data.get("status")
            if status is not None and str(status).lower() not in ("ok", "ready", "healthy"):
                ok = False
            detail += f" status={status}"
        elif err:
            detail += " " + err[:100]
        return name, {"ok": ok, "detail": detail[:180]}

    with ThreadPoolExecutor(max_workers=8) as pool:
        for name, result in pool.map(one, gateways):
            items[name] = result
            if not result["ok"]:
                failed.append(name)
    return {"ok": not failed, "status": "ok" if not failed else "fail",
            "detail": (f"{len(items)} gateways ok" if not failed else "failed: " + ", ".join(failed)),
            "gateways": items, "failed": failed}


def run_health() -> dict[str, Any]:
    started = time.time()
    # Run in sequence with the model chat last. A chat turn can hold Core's
    # event loop; gateway health probes ask Core, so they must run first.
    checks = {
        "cloud_models": probe_cloud_models,
        "memory_desk": probe_memory_desk,
        "mt5_adapter": probe_mt5_adapter,
        "mcp_gateways": probe_gateways,
        "core_chat": probe_core_chat,
    }
    probes: dict[str, Any] = {}
    for name, fn in checks.items():
        _, result = _probe(name, fn)
        probes[name] = result
    failed = [name for name, result in probes.items() if not result.get("ok")]
    payload = {
        "contract": "niblit.stack-health/1",
        "checked_at": _now(),
        "checked_at_iso": _iso(),
        "duration_ms": int((time.time() - started) * 1000),
        "status": "ok" if not failed else "failed",
        "ok": not failed,
        "failed": failed,
        "probes": probes,
        "admission": _admission_state(),
    }
    _write_json(HEALTH_FILE, payload)
    return payload


def create_alert(failed: list[str], detail: str = "", source: str = "health-check") -> dict[str, Any]:
    alerts = _read_json(ALERTS_FILE, [])
    if not isinstance(alerts, list):
        alerts = []
    key = sorted(str(x) for x in failed)
    now = _now()
    for alert in alerts:
        if (isinstance(alert, dict) and alert.get("state") == "open"
                and sorted(alert.get("failed") or []) == key):
            alert["count"] = int(alert.get("count") or 1) + 1
            alert["last_at"] = now
            alert["last_at_iso"] = _iso(now)
            if detail:
                alert["detail"] = detail[:500]
            _write_json(ALERTS_FILE, alerts[-20:])
            return alert
    alert = {
        "id": "alert-" + os.urandom(4).hex(),
        "failed": key,
        "detail": detail[:500],
        "source": source,
        "state": "open",
        "count": 1,
        "created_at": now,
        "created_at_iso": _iso(now),
        "last_at": now,
        "last_at_iso": _iso(now),
    }
    alerts.append(alert)
    _write_json(ALERTS_FILE, alerts[-20:])
    return alert


@router.get("/health")
def stack_health() -> dict[str, Any]:
    return run_health()


@router.get("/status")
def stack_status() -> dict[str, Any]:
    health = _read_json(HEALTH_FILE, {"status": "unknown", "probes": {}, "failed": []})
    alerts = _read_json(ALERTS_FILE, [])
    return {
        "contract": "niblit.stack-status/1",
        "health": health,
        "alerts": alerts if isinstance(alerts, list) else [],
        "alerts_open": [a for a in (alerts or []) if isinstance(a, dict) and a.get("state") == "open"],
    }


@router.get("/alerts")
def stack_alerts() -> dict[str, Any]:
    alerts = _read_json(ALERTS_FILE, [])
    return {"alerts": alerts if isinstance(alerts, list) else []}


@router.post("/alert")
def stack_alert(payload: dict[str, Any]) -> dict[str, Any]:
    failed = payload.get("failed") or []
    if isinstance(failed, str):
        failed = [failed]
    alert = create_alert([str(x) for x in failed],
                         str(payload.get("detail") or ""),
                         str(payload.get("source") or "health-check"))
    try:
        from modules import event_triggers
        event_triggers.notify("health_failure", {"failed": failed,
                                                 "detail": str(payload.get("detail") or ""),
                                                 "alert_id": alert.get("id")},
                              source="health_check")
    except Exception:
        pass
    return {"ok": True, "alert": alert}


@router.post("/alerts/{alert_id}/ack")
def stack_alert_ack(alert_id: str) -> dict[str, Any]:
    alerts = _read_json(ALERTS_FILE, [])
    found = None
    for alert in alerts if isinstance(alerts, list) else []:
        if isinstance(alert, dict) and alert.get("id") == alert_id:
            alert["state"] = "acked"
            alert["acked_at"] = _now()
            alert["acked_at_iso"] = _iso()
            found = alert
    if found is None:
        return {"ok": False, "error": "alert_not_found"}
    _write_json(ALERTS_FILE, alerts[-20:])
    return {"ok": True, "alert": found}
