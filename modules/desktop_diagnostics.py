"""Read-only desktop views of the governing Core and its real service layers."""
from __future__ import annotations

import json
import os
import pathlib
from datetime import datetime, timezone
from urllib.request import urlopen

def _declared_port(key, default):
    """Read a port from the stack declaration (config/runtime.r23.json)."""
    try:
        path = pathlib.Path(__file__).resolve().parents[1] / "config" / "runtime.r23.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        value = data.get(key, {})
        if isinstance(value, dict) and value.get("port"):
            return int(value["port"])
    except Exception:
        pass
    return int(default)

#: Cloud ``/health`` answers in about one second, so the old one-second cap
#: always timed out and the desktop view called Cloud unavailable. The probe
#: gets bounded headroom: long enough to win that race, short enough that a
#: dead Cloud cannot stall a read.
CLOUD_HEALTH_TIMEOUT_SECONDS = 3.0


def service_snapshot(service, path="/health"):
    if service == "cloud":
        root = os.getenv("NIBLIT_CLOUD_SERVER_URL") or f"http://127.0.0.1:{int(os.getenv('NIBLIT_CLOUD_SERVER_PRIMARY_PORT', str(_declared_port('cloud', 8791))))}"
    elif service == "trading":
        root = f"http://127.0.0.1:{int(os.getenv('NIBLIT_TRADING_API_PORT', str(_declared_port('lean_trading_runtime', 8100))))}"
    else:
        raise ValueError("Unknown service")
    timeout_seconds = CLOUD_HEALTH_TIMEOUT_SECONDS if service == "cloud" else 1
    try:
        with urlopen(root.rstrip("/") + path, timeout=timeout_seconds) as response:
            return {"available": True, "data": json.load(response)}
    except Exception as exc:
        return {"available": False, "error": type(exc).__name__}


def _call(owner, method, default=None, **kwargs):
    callback = getattr(owner, method, None)
    if not callable(callback):
        return default
    try:
        return callback(**kwargs)
    except Exception as exc:
        return {"unavailable": True, "error": type(exc).__name__}


def desktop_snapshot(core, section, *, query="", limit=20, unified_runtime=None):
    if section not in {"overview", "architecture", "cognitive", "memory", "conversation", "inference", "execution", "trading", "settings"}:
        raise ValueError("Unknown desktop section")
    limit = max(1, min(int(limit), 100))
    manager = getattr(core, "runtime_manager", None)
    database = getattr(core, "db", None)
    result = {"section": section, "checked_at": datetime.now(timezone.utc).isoformat(), "core_available": core is not None}
    if core is None:
        return {**result, "available": False, "error": "Core has not initialized"}
    if section == "conversation":
        from modules.llm_chat_memory import get_llm_chat_memory
        # The display record carries the model that answered each turn; old rows
        # report an empty id, so the transcript can say "no model" honestly.
        return {**result, "record": "niblit.chat-history/2",
                "messages": get_llm_chat_memory().load_records(limit=40)}
    if section in {"overview", "architecture", "cognitive"}:
        result["core"] = _call(manager, "get_runtime_health", {"status": "unavailable"})
        result["readiness"] = _call(core, "readiness_status", {})
        if manager is None and not getattr(getattr(core,'config',None),'enable_optional_bootstrap',True):
            result['core']={'status':'ready' if result['readiness'].get('essential_ready') else 'degraded',
                            'scope':'essential_core_only','optional_services':'disabled_by_configuration',
                            'runtime_manager_present':False}
        result["startup_stages"] = getattr(core, "_staged_bootstrap_report", {})
        result["startup_stages_are_historical"] = True
        services=result["core"].get("services",{})
        result["current_layers"]={name:{"status":item.get("status","unknown"),"detail":item.get("detail"),"object_type":item.get("object_type")} for name,item in services.items()}
        engine=getattr(core,"autonomous_engine",None)
        result["ale_runtime"]={"initialized":engine is not None,"running":bool(getattr(engine,"running",False)),"status":"running" if getattr(engine,"running",False) else "ready_idle" if engine is not None else "unavailable","startup_automatically_runs_learning":False}
    if section in {"overview", "memory"}:
        data = getattr(database, "data", {})
        lock = getattr(database, "lock", None)
        if lock is not None:
            with lock:
                counts = {key: len(data.get(key, [])) for key in ("facts", "interactions", "learning_log", "events")}
        else:
            counts = {key: None for key in ("facts", "interactions", "learning_log", "events")}
        result["memory"] = {"backend": type(database).__name__ if database else "unavailable", "counts": counts}
        if section == "memory":
            from modules.memory_laboratory.runtime import runtime_memory
            try:
                framework = runtime_memory()
                result["memory_framework"] = framework.status() if framework else {"enabled": False}
            except Exception as exc:
                result["memory_framework"] = {"enabled": True, "error": type(exc).__name__}
            result["records"] = (_call(database, "recall", [], query=query[:300], limit=limit)
                                 if query.strip() else _call(database, "list_facts", [], limit=limit))
            # Normalize presentation only; retain the original evidence on disk.
            from modules.memory_laboratory.runtime import readable, confidence
            if isinstance(result["records"], list):
                result["records"] = [dict(record, summary=readable(record.get("value"))[:180] or record.get("summary", ""),
                    confidence=confidence(record.get("value"))) if isinstance(record, dict) and "value" in record else record
                    for record in result["records"]]
            from modules.llm_chat_memory import get_llm_chat_memory
            result["conversation"] = get_llm_chat_memory().status()
    if section in {"overview", "architecture", "inference"}:
        result["cloud"] = service_snapshot("cloud")
        if section == "inference":
            result["models"] = service_snapshot("cloud", "/v1/models")
            result["model_runtime"] = service_snapshot("cloud", "/v1/runtime/status")
    if section in {"overview", "architecture", "trading"}:
        result["trading"] = service_snapshot("trading")
        if section == "trading":
            result["portfolio"] = service_snapshot("trading", "/v1/runtime/snapshot")
            result["runtime"] = service_snapshot("trading", "/v1/runtime/status")
    if section in {"architecture", "execution"}:
        from modules.multi_repo_orchestrator import get_multi_repo_orchestrator
        orchestrator = get_multi_repo_orchestrator()
        result["repositories"] = orchestrator.get_runtime_status()
        result["processes"] = orchestrator.get_supervision_status()
        result["services"] = _call(manager, "get_runtime_services", {})
        result["threads"] = _call(manager, "get_runtime_threads", {})
        if section == "execution":
            result["events"] = _call(manager, "get_runtime_events", [], limit=limit)
        else:
            checks = {
                "governing_core_bound": core is not None,
                "memory_is_persistent": database is not None and type(database).__name__ != "_FallbackDB",
                "runtime_manager_present": manager is not None,
                "core_bus_identity": manager is not None and getattr(core, "event_bus", None) is getattr(manager, "event_bus", None),
                "module_event_bridge": bool(getattr(manager, "_module_bus_attached", False)),
                "ui_event_bridge": bool(getattr(unified_runtime, "_module_bus_bridge_installed", False)),
                "cloud_reachable": result["cloud"]["available"],
                "lean_ready": result["trading"]["available"] and result["trading"].get("data", {}).get("healthy") is True,
            }
            result["wiring_checks"] = checks
            result["all_checked_connections_ready"] = all(checks.values())
            result["service_transport"] = "Core-owned HTTP boundaries; in-process event buses use explicit bridges"
    if section == "settings":
        result["runtime_configuration"] = {
            "provider": os.getenv("NIBLIT_LLM_PROVIDER", "default"),
            "workspace_root": os.getenv("NIBLIT_WORKSPACE_ROOT", os.getcwd()),
            "memory_path": str(getattr(database, "path", "unavailable")),
            "core_port": int(os.getenv("NIBLIT_API_PORT", str(_declared_port("core", 8801)))),
            "cloud_port": int(os.getenv("NIBLIT_CLOUD_SERVER_PRIMARY_PORT", str(_declared_port("cloud", 8791)))),
            "trading_port": int(os.getenv("NIBLIT_TRADING_API_PORT", str(_declared_port("lean_trading_runtime", 8100)))),
            "trading_mode": os.getenv("NIBLIT_TRADING_MODE", "observe"),
        }
    return result
