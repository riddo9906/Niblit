"""One selectable harness registry for Niblit agents and local GGUF models.

Contract: ``niblit.agent-harness/1``. The registry is a catalogue and a
selection store only. It owns no executor, no approval store, no workspace and
no message authority:

* a local GGUF harness runs through Core's ONE governed tool loop
  (``modules.core_tool_runtime.LlmToolLoop``);
* an external harness (Freebuff, Antigravity, Codex/OpenAI, Claude Code) runs
  in its own desktop app and reaches Niblit through the existing MCP gateway.

Model lists and connection facts are probed on demand with short timeouts.
Missing or unreachable services are reported as unavailable with a reason,
never as a healthy state.

Credential *file paths* are configuration facts; secret values are never read
into responses or logs.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

from modules.data_paths import data_directory

CONTRACT = "niblit.agent-harness/1"
RUN_CONTRACT = "niblit.harness-run/1"
DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parents[1] / "config" / "agent_harnesses.v1.json"
SELECTION_FILENAME = "harness_selection.json"
REQUIRED_SHARED = (
    "workspace_id", "root_id", "roadmap_filename", "collab_room", "collab_scope",
    "executor", "approval_store", "policy", "prompt_assembler",
)
REQUIRED_HARNESS = ("display_name", "kind", "enabled", "execution", "description", "tool_surface", "shared")
PROBE_TIMEOUT_SECONDS = 15.0
CLOUD_PROBE_TIMEOUT_SECONDS = 10.0


class HarnessRegistryError(ValueError):
    """A missing, disabled, malformed or unrunnable harness request."""

    def __init__(self, code: str, message: str = "", status: int = 400) -> None:
        super().__init__(message or code)
        self.code = code
        self.status = status


# ── configuration ────────────────────────────────────────────────────────────

def load_config(path: str | Path | None = None) -> dict[str, Any]:
    source = Path(path) if path else DEFAULT_REGISTRY_PATH
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise HarnessRegistryError("harness_registry_unavailable", "registry file is unreadable") from exc
    validate_config(document)
    return document


def validate_config(document: Any) -> None:
    if not isinstance(document, dict) or document.get("contract") != CONTRACT:
        raise HarnessRegistryError("harness_registry_invalid", "contract must be niblit.agent-harness/1")
    shared = document.get("shared")
    if not isinstance(shared, dict) or any(not shared.get(key) for key in REQUIRED_SHARED):
        raise HarnessRegistryError("harness_registry_invalid", "shared definition is incomplete")
    surfaces = document.get("tool_surfaces")
    if not isinstance(surfaces, dict) or not surfaces:
        raise HarnessRegistryError("harness_registry_invalid", "tool_surfaces is required")
    for surface_id, surface in surfaces.items():
        tools = (surface or {}).get("tools") if isinstance(surface, dict) else None
        if (not isinstance(tools, list) or not tools
                or any(not isinstance(name, str) or not name for name in tools)
                or len(tools) != len(set(tools))):
            raise HarnessRegistryError("harness_registry_invalid", f"tool surface invalid: {surface_id}")
    harnesses = document.get("harnesses")
    if not isinstance(harnesses, dict) or not harnesses:
        raise HarnessRegistryError("harness_registry_invalid", "harnesses is required")
    for harness_id, harness in harnesses.items():
        if not isinstance(harness, dict) or any(not harness.get(key) for key in REQUIRED_HARNESS):
            raise HarnessRegistryError("harness_registry_invalid", f"harness invalid: {harness_id}")
        if harness["execution"] == "core_governed_loop":
            if harness.get("tool_surface") not in surfaces:
                raise HarnessRegistryError("harness_registry_invalid",
                                           f"unknown tool surface for {harness_id}")
        elif harness["execution"] == "core_codex_cli":
            models = harness.get("models") or {}
            if models.get("mode") != "codex_cli":
                raise HarnessRegistryError("harness_registry_invalid",
                                           f"codex_cli models mode required for {harness_id}")
        elif harness["execution"] == "core_antigravity_cli":
            models = harness.get("models") or {}
            if models.get("mode") != "antigravity_cli":
                raise HarnessRegistryError("harness_registry_invalid",
                                           f"antigravity_cli models mode required for {harness_id}")
        elif harness["execution"] == "core_freebuff_cli":
            models = harness.get("models") or {}
            if models.get("mode") != "freebuff_cli":
                raise HarnessRegistryError("harness_registry_invalid",
                                           f"freebuff_cli models mode required for {harness_id}")
        elif harness["execution"] != "desktop_client_via_niblit_mcp":
            raise HarnessRegistryError("harness_registry_invalid",
                                       f"unknown execution mode for {harness_id}")


def resolve_tool_surface(surface_id: str, *, path: str | Path | None = None) -> list[str]:
    surfaces = load_config(path).get("tool_surfaces") or {}
    surface = surfaces.get(surface_id)
    if not isinstance(surface, dict):
        raise HarnessRegistryError("unknown_tool_surface", f"unknown tool surface: {surface_id}", 404)
    return list(surface.get("tools") or [])


# ── local model discovery ────────────────────────────────────────────────────

def model_param_b(model_id: str) -> float | None:
    """Parameter count in billions from the model id (eg qwen2.5-coder-3b -> 3.0)."""
    match = re.search(r"(\d+(?:\.\d+)?)\s*b(?![a-z0-9])", str(model_id or "").lower())
    return float(match.group(1)) if match else None


def model_tier(params_b: float | None, limits: dict[str, Any]) -> str:
    if params_b is None:
        return "unknown"
    chat_max = float(limits.get("chat_max_params_b", 4))
    hard_max = float(limits.get("hard_max_params_b", 8))
    if params_b <= chat_max:
        return "chat"
    if params_b <= hard_max:
        return "hard"
    return "above_ceiling"


async def _probe_managed_llamacpp() -> dict[str, Any]:
    base = (os.environ.get("NIBLIT_CLOUD_SERVER_URL") or "http://127.0.0.1:8791").strip().rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=CLOUD_PROBE_TIMEOUT_SECONDS, trust_env=False,
                                     follow_redirects=False) as client:
            response = await client.get(base + "/health")
            response.raise_for_status()
            payload = response.json()
    except Exception as exc:
        return {"id": "managed_llamacpp", "available": False,
                "reason": type(exc).__name__, "endpoint": base, "models": []}
    status = str(payload.get("status") or "").lower()
    ready = status in {"ready", "ok", "healthy"} and payload.get("inference_ready") is not False
    models = [str(item) for item in (payload.get("models") or []) if str(item).strip()]
    return {
        "id": "managed_llamacpp",
        "available": bool(ready and models),
        "reason": None if ready and models else ("inference_not_ready" if not ready else "no_models"),
        "endpoint": base,
        "models": models if ready else [],
        "default_model": str(payload.get("default_model") or ""),
    }


def _layer_backend_endpoints() -> dict[str, str]:
    """Configured endpoints of the local inference backends (no network call)."""
    raw = (os.environ.get("NIBLIT_LLAMACPP_URLS") or "http://127.0.0.1:8766,http://127.0.0.1:8775")
    first_llamacpp = next((part.strip().rstrip("/") for part in raw.split(",") if part.strip()), "")
    ollama = (os.environ.get("NIBLIT_OLLAMA_URL") or "http://127.0.0.1:11435").strip().rstrip("/")
    return {"llamacpp": first_llamacpp, "ollama": ollama}


async def _probe_local_inference_layer() -> dict[str, Any]:
    """List models from the existing local inference layer (llama.cpp + Ollama).

    The layer's harness probes use blocking HTTP, so they run in a worker
    thread; this keeps the Cloud health probe on the event loop.
    """
    try:
        from modules.local_inference import get_layer

        layer = get_layer()
        models_result = await asyncio.wait_for(
            asyncio.to_thread(lambda: asyncio.run(layer.models())),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        return {"id": "local_inference", "available": False,
                "reason": type(exc).__name__, "backends": {}, "models": []}
    endpoints = _layer_backend_endpoints()
    backends: dict[str, dict[str, Any]] = {
        name: {"endpoint": endpoint, "status": "unavailable", "healthy": False, "models": []}
        for name, endpoint in endpoints.items()
    }
    models = []
    if isinstance(models_result, dict):
        for entry in models_result.get("data") or []:
            if not isinstance(entry, dict) or not entry.get("id"):
                continue
            capabilities = entry.get("capabilities")
            if not isinstance(capabilities, dict):
                capabilities = {"chat": True}
            backend = str(entry.get("backend") or "")
            health = str(entry.get("health") or "unknown")
            models.append({
                "id": str(entry["id"]),
                "backend": backend,
                "health": health,
                "capabilities": capabilities,
                "context": entry.get("context"),
            })
            info = backends.setdefault(backend, {"endpoint": endpoints.get(backend, ""),
                                                 "status": "unavailable", "healthy": False, "models": []})
            info["models"].append(str(entry["id"]))
            if health == "ready":
                info["healthy"] = True
                info["status"] = "ready"
    return {"id": "local_inference",
            "available": any(model.get("health") == "ready" for model in models),
            "reason": None if models else "no_models",
            "backends": backends, "models": models}


async def probe_local_models(*, path: str | Path | None = None) -> dict[str, Any]:
    """Merge live local model sources into one list. Never starts a model."""
    config = load_config(path)
    harness = config["harnesses"]["local"]
    limits = (harness.get("models") or {}).get("limits") or {}
    managed, layer = await asyncio.gather(_probe_managed_llamacpp(), _probe_local_inference_layer())
    merged: dict[str, dict[str, Any]] = {}

    def _entry(model_id: str) -> dict[str, Any]:
        if model_id not in merged:
            params_b = model_param_b(model_id)
            merged[model_id] = {
                "id": model_id,
                "harness": "local",
                "params_b": params_b,
                "tier": model_tier(params_b, limits),
                "available": False,
                "routes": [],
                "capabilities": {},
            }
        return merged[model_id]

    for model_id in managed.get("models") or []:
        entry = _entry(model_id)
        entry["routes"].append({
            "backend": "managed_llamacpp",
            "transport": "core_loop_default",
            "endpoint": managed.get("endpoint"),
            "available": bool(managed.get("available")),
        })
        entry["capabilities"].update({"chat": True, "stream": True, "tools": True})
        entry["available"] = entry["available"] or bool(managed.get("available"))
    for item in layer.get("models") or []:
        entry = _entry(item["id"])
        backend = item.get("backend") or ""
        healthy = item.get("health") == "ready"
        info = (layer.get("backends") or {}).get(backend) or {}
        entry["routes"].append({
            "backend": backend,
            "transport": "local_inference_layer",
            "endpoint": info.get("endpoint"),
            "available": bool(healthy),
        })
        entry["capabilities"].update({key: bool(value) for key, value in (item.get("capabilities") or {}).items()})
        entry["available"] = entry["available"] or healthy

    models = sorted(merged.values(), key=lambda item: (str(item["id"]).lower(),))
    return {
        "schema": "niblit.agent-harness.models/1",
        "models": models,
        "model_count": len(models),
        "sources": {"managed_llamacpp": managed, "local_inference": layer},
        "default_model": str((harness.get("models") or {}).get("default_model") or ""),
        "limits": limits,
    }


# ── external harness detection (read-only config facts) ─────────────────────

def _expand(value: str) -> Path:
    return Path(os.path.expanduser(str(value or ""))).expanduser()


def _detect_freebuff(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    servers = document.get("servers") or {}
    entries = list(servers.values()) if isinstance(servers, dict) else list(servers or [])
    configured = False
    allowed_tools = 0
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        key = str(entry.get("configKey") or "").lower()
        if "niblit" in key:
            configured = bool(entry.get("enabled"))
            allowed_tools = len(entry.get("allowedTools") or [])
            break
    return {"niblit_mcp_configured": configured,
            "detail": f"{len(entries)} configured MCP server(s)",
            "niblit_allowed_tools": allowed_tools}


def _detect_codex(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"(?m)^\[mcp_servers\.niblit_mcp\]\s*$", text)
    if not match:
        return {"niblit_mcp_configured": False, "detail": "no [mcp_servers.niblit_mcp] section"}
    tail = text[match.end():]
    next_section = re.search(r"(?m)^\[", tail)
    block = tail[: next_section.start()] if next_section else tail
    enabled_match = re.search(r"(?m)^\s*enabled\s*=\s*(true|false)\s*$", block)
    url_match = re.search(r'(?m)^\s*url\s*=\s*"([^"]+)"', block)
    enabled = True if enabled_match is None else enabled_match.group(1).lower() == "true"
    return {"niblit_mcp_configured": enabled,
            "endpoint": url_match.group(1) if url_match else "",
            "detail": "[mcp_servers.niblit_mcp] present" + ("" if enabled else " but disabled")}


def _detect_claude(path: Path) -> dict[str, Any]:
    document = json.loads(path.read_text(encoding="utf-8"))
    servers = document.get("mcpServers") or {}
    names = sorted(str(name) for name in servers) if isinstance(servers, dict) else []
    configured = any("niblit" in name.lower() for name in names)
    return {"niblit_mcp_configured": configured,
            "detail": "mcpServers: " + (", ".join(names) if names else "none")}


def _detect_antigravity(path: Path) -> dict[str, Any]:
    """Inspect only the MCP config, never Antigravity auth files."""
    if path.is_file():
        try:
            configured = "niblit" in path.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            configured = False
        return {"found": True, "niblit_mcp_configured": configured,
                "detail": (f"niblit referenced in {path.name}" if configured
                           else "config file present; no Niblit MCP entry found")}
    if not path.is_dir():
        return {"found": False, "niblit_mcp_configured": False, "detail": "config directory not found"}
    candidates: list[Path] = []
    for name in ("mcp_config.json",):
        candidate = path / name
        if candidate.is_file():
            candidates.append(candidate)
    for subdir in ("mcp", "config"):
        folder = path / subdir
        if folder.is_dir():
            candidates.extend(sorted(folder.glob("*.json")))
    marker = None
    for candidate in candidates:
        try:
            if candidate.stat().st_size > 131072:
                continue
            if "niblit" in candidate.read_text(encoding="utf-8", errors="replace").lower():
                marker = str(candidate.name)
                break
        except OSError:
            continue
    return {"found": True, "niblit_mcp_configured": bool(marker),
            "detail": (f"niblit referenced in {marker}" if marker
                       else "config directory present; no Niblit MCP entry found")}


_DETECTORS = {
    "freebuff_mcp_json": _detect_freebuff,
    "codex_toml": _detect_codex,
    "claude_mcp_json": _detect_claude,
    "antigravity_mcp_dir": _detect_antigravity,
}


def detect_external(harness: dict[str, Any]) -> dict[str, Any]:
    """Check only the local config file path; never reads credentials files."""
    config_file = harness.get("config_file")
    detector = _DETECTORS.get(str(harness.get("detect") or ""))
    result: dict[str, Any] = {"config_file": config_file, "config_found": False,
                              "niblit_mcp_configured": False, "detail": ""}
    if not config_file or detector is None:
        result["detail"] = "no local config declared"
        result["status"] = "not_declared"
        return result
    path = _expand(str(config_file))
    result["config_found"] = path.exists()
    if not path.exists():
        result["detail"] = "config file or directory not found on this PC"
        result["status"] = "client_not_found"
        return result
    try:
        detected = detector(path)
    except Exception as exc:
        result["detail"] = f"config unreadable: {type(exc).__name__}"
        result["status"] = "config_unreadable"
        return result
    result.update(detected)
    if result.get("niblit_mcp_configured"):
        result["status"] = "configured"
    else:
        result["status"] = "client_found_mcp_not_configured"
    return result


# ── registry listing ─────────────────────────────────────────────────────────

def _governance_summary() -> dict[str, Any]:
    return {
        "executor": "modules.core_tool_runtime.LlmToolLoop",
        "approval_store": "modules.approval_authority",
        "policy": "contracts/governance/layer8-policy.v1.json",
        "mutations_require_one_time_approval": True,
        "read_tools_automatic": True,
        "prompt_assembler": "modules.chat_prompt.build_chat_prompt",
        "memory_api": "modules.memory_api.MemoryStoreAPI",
    }


async def list_harnesses(*, probe: bool = True, selection: dict[str, Any] | None = None,
                         path: str | Path | None = None) -> dict[str, Any]:
    from modules import shared_workspace

    config = load_config(path)
    shared_doc = shared_workspace.describe()
    current = selection if isinstance(selection, dict) else current_selection()
    local_probe = await probe_local_models(path=path) if probe else None
    codex_probe = await asyncio.to_thread(__import__("modules.codex_harness", fromlist=["probe_codex"]).probe_codex) if probe else None
    antigravity_probe = await asyncio.to_thread(
        __import__("modules.antigravity_harness", fromlist=["probe_antigravity"]).probe_antigravity
    ) if probe else None
    freebuff_probe = await asyncio.to_thread(
        __import__("modules.freebuff_harness", fromlist=["probe_freebuff"]).probe_freebuff
    ) if probe else None
    items: list[dict[str, Any]] = []
    for harness_id, harness in config["harnesses"].items():
        entry = {"id": harness_id, **harness}
        entry["shared"] = shared_doc
        entry["governance"] = _governance_summary()
        if harness.get("execution") == "core_governed_loop":
            entry["runnable_from_core"] = True
            surface_id = str(harness.get("tool_surface") or "")
            entry["tool_exposure"] = {
                "mode": "governed_loop_tool_surface",
                "surface_id": surface_id,
                "tools": resolve_tool_surface(surface_id, path=path),
            }
            if local_probe is not None:
                entry["models"] = local_probe["models"]
                entry["model_count"] = local_probe.get("model_count", len(local_probe["models"]))
                entry["model_sources"] = {
                    source_id: {key: value for key, value in source.items() if key != "models"}
                    for source_id, source in local_probe["sources"].items()
                }
                entry["available_models"] = [
                    m["id"] for m in local_probe["models"]
                    if m.get("available") and (m.get("capabilities") or {}).get("chat", True) is not False
                ]
                entry["status"] = "available" if any(m.get("available") for m in local_probe["models"]) else "unavailable"
            else:
                entry["models_probed"] = False
                entry["status"] = "enabled_not_probed"
        elif harness.get("execution") == "core_codex_cli":
            runnable = bool(codex_probe and codex_probe.get("available"))
            entry["runnable_from_core"] = runnable
            entry["tool_exposure"] = {
                "mode": "niblit_mcp_profile",
                "recommended_profile": harness.get("recommended_profile"),
                "sandbox": "read-only",
                "note": "Core runs codex exec with only niblit_mcp; Core still authorizes every MCP call.",
            }
            offered = [str(m) for m in ((harness.get("models") or {}).get("available_models") or []) if str(m).strip()]
            default_model = str((harness.get("models") or {}).get("default_model") or "")
            entry["model_count"] = len(offered) if runnable else 0
            entry["available_models"] = offered if runnable else []
            entry["models"] = [
                {"id": m, "available": runnable, "provider_managed": False,
                 "harness_backed": True, "chat_model_id": "codex/" + m,
                 "selected": m == default_model}
                for m in offered
            ]
            detection = detect_external(harness)
            detection["codex_cli"] = codex_probe or {"available": False, "reason": "not_probed"}
            entry["detection"] = detection
            entry["status"] = "available" if runnable else str((codex_probe or {}).get("reason") or "unavailable")
        elif harness.get("execution") == "core_antigravity_cli":
            probe_data = antigravity_probe or {}
            cli_available = bool(probe_data.get("available"))
            runnable = bool(cli_available and probe_data.get("mcp_tools_cached"))
            entry["runnable_from_core"] = runnable
            entry["identity"] = "antigravity.user"
            entry["tool_exposure"] = {
                "mode": "niblit_mcp_profile",
                "recommended_profile": harness.get("recommended_profile"),
                "sandbox": "terminal_sandbox_mcp_only",
                "note": ("Core runs agy headless in the shared workspace with shell, file and "
                         "URL tools denied and only mcp(niblit/*) allowed; Core authorizes every MCP call."),
            }
            offered = ([str(m) for m in (probe_data.get("models") or []) if str(m).strip()]
                       if cli_available else [])
            default_model = str((harness.get("models") or {}).get("default_model") or "")
            entry["model_count"] = len(offered)
            entry["available_models"] = offered
            entry["models"] = [
                {"id": m, "available": cli_available, "provider_managed": False,
                 "harness_backed": True, "chat_model_id": "antigravity/" + m,
                 "selected": m == default_model}
                for m in offered
            ]
            detection = detect_external(harness)
            detection["antigravity_cli"] = probe_data or {"available": False, "reason": "not_probed"}
            entry["detection"] = detection
            if runnable:
                entry["status"] = "available"
            elif not cli_available:
                entry["status"] = str(probe_data.get("reason") or "unavailable")
            else:
                entry["status"] = "antigravity_mcp_unavailable"
        elif harness.get("execution") == "core_freebuff_cli":
            probe_data = freebuff_probe or {}
            runnable = bool(probe_data.get("available") and probe_data.get("runnable"))
            entry["runnable_from_core"] = runnable
            entry["identity"] = "freebuff.user"
            entry["tool_exposure"] = {
                "mode": "niblit_mcp_profile",
                "recommended_profile": harness.get("recommended_profile"),
                "readonly_profile": harness.get("readonly_profile"),
                "note": "Freebuff Desktop reaches Niblit through the 8794 MCP gateway profile; Core still authorizes every call.",
            }
            offered = ([str(m) for m in (probe_data.get("models") or []) if str(m).strip()]
                       if runnable else [])
            default_model = str((harness.get("models") or {}).get("default_model") or "")
            entry["model_count"] = len(offered)
            entry["available_models"] = offered
            entry["models"] = [
                {"id": m, "available": runnable, "provider_managed": True,
                 "harness_backed": True, "chat_model_id": "freebuff/" + m,
                 "selected": m == default_model}
                for m in offered
            ]
            detection = detect_external(harness)
            detection["freebuff_cli"] = probe_data or {"available": False, "reason": "not_probed"}
            entry["detection"] = detection
            entry["status"] = "available" if runnable else str(probe_data.get("reason") or "unavailable")
        else:
            entry["runnable_from_core"] = False
            entry["tool_exposure"] = {
                "mode": "niblit_mcp_profile",
                "recommended_profile": harness.get("recommended_profile"),
                "readonly_profile": harness.get("readonly_profile"),
                "note": "Discovered through the Niblit MCP gateway; Core still authorizes every call.",
            }
            offered = [str(m) for m in ((harness.get("models") or {}).get("available_models") or []) if str(m).strip()]
            entry["model_count"] = len(offered) or None
            if offered:
                entry["available_models"] = offered
                entry["models"] = [{"id": m, "available": True, "provider_managed": True} for m in offered]
            detection = detect_external(harness)
            entry["detection"] = detection
            entry["status"] = detection.get("status") or "unknown"
        entry["selected"] = bool(current and current.get("harness") == harness_id)
        items.append(entry)
    return {
        "contract": CONTRACT,
        "harnesses": items,
        "count": len(items),
        "selection": current,
        "shared": shared_doc,
        "probe": bool(probe),
    }


async def get_harness(harness_id: str, *, probe: bool = True, path: str | Path | None = None) -> dict[str, Any]:
    listing = await list_harnesses(probe=probe, path=path)
    for item in listing["harnesses"]:
        if item["id"] == harness_id:
            return {"contract": CONTRACT, "harness": item, "shared": listing["shared"],
                    "selection": listing["selection"]}
    raise HarnessRegistryError("unknown_harness", f"unknown harness: {harness_id}", 404)


# ── selection ────────────────────────────────────────────────────────────────

def selection_file() -> Path:
    configured = (os.environ.get("NIBLIT_HARNESS_SELECTION_FILE") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return data_directory() / SELECTION_FILENAME


def current_selection() -> dict[str, Any]:
    path = selection_file()
    if not path.is_file():
        return {"contract": CONTRACT, "harness": None, "model": None, "selected": False}
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"contract": CONTRACT, "harness": None, "model": None, "selected": False}
    if not isinstance(record, dict) or record.get("contract") != CONTRACT:
        return {"contract": CONTRACT, "harness": None, "model": None, "selected": False}
    return {**record, "selected": bool(record.get("harness"))}


def _write_selection(record: dict[str, Any]) -> None:
    path = selection_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def resolve_local_model(models: list[dict[str, Any]], model_id: str | None, *,
                        default_model: str = "") -> dict[str, Any] | None:
    wanted = str(model_id or default_model or "").strip()
    if not wanted:
        available = [m for m in models if m.get("available")]
        chat_available = [m for m in available if m.get("tier") == "chat"]
        if chat_available:
            return chat_available[0]
        return available[0] if available else None
    exact = next((m for m in models if m.get("id") == wanted), None)
    if exact is not None:
        return exact
    lowered = wanted.lower()
    partial = [m for m in models if str(m.get("id") or "").lower().startswith(lowered)]
    return partial[0] if len(partial) == 1 else None


async def select_harness(harness_id: str, model: str | None = None, *,
                         path: str | Path | None = None) -> dict[str, Any]:
    from modules import shared_workspace

    config = load_config(path)
    harnesses = config["harnesses"]
    harness = harnesses.get(harness_id)
    if harness is None:
        raise HarnessRegistryError("unknown_harness", f"unknown harness: {harness_id}", 404)
    if not harness.get("enabled"):
        raise HarnessRegistryError("harness_disabled", f"harness is disabled: {harness_id}", 409)
    if harness["execution"] == "core_governed_loop":
        probe = await probe_local_models(path=path)
        entry = resolve_local_model(probe["models"], model, default_model=probe.get("default_model", ""))
        if entry is None:
            raise HarnessRegistryError("model_not_found",
                                       f"model is not offered by the local harness: {model!r}", 404)
        if entry.get("tier") == "above_ceiling":
            limits = probe.get("limits") or {}
            raise HarnessRegistryError(
                "model_above_local_ceiling",
                f"model {entry['id']} is {entry.get('params_b')}B; local ceiling is "
                f"{limits.get('hard_max_params_b', 8)}B", 409)
        if not entry.get("available"):
            raise HarnessRegistryError("model_unavailable",
                                       f"model {entry['id']} is not available on any local backend", 503)
        if (entry.get("capabilities") or {}).get("chat", True) is False:
            raise HarnessRegistryError("model_not_chat_capable",
                                       f"model {entry['id']} does not support chat", 409)
        selected = {
            "harness": harness_id,
            "model": entry["id"],
            "runnable_from_core": True,
            "execution": harness["execution"],
            "tier": entry.get("tier"),
            "routes": entry.get("routes") or [],
        }
    elif harness["execution"] == "core_codex_cli":
        from modules.codex_harness import probe_codex

        probe = await asyncio.to_thread(probe_codex)
        offered = [str(m) for m in ((harness.get("models") or {}).get("available_models") or []) if str(m).strip()]
        default_model = str((harness.get("models") or {}).get("default_model") or "")
        wanted = str(model or default_model or "").strip()
        if wanted.startswith("codex/"):
            wanted = wanted[len("codex/"):]
        if wanted not in offered:
            raise HarnessRegistryError("model_not_found",
                                       f"model is not offered by {harness_id}: {model!r}", 404)
        if not probe.get("available"):
            raise HarnessRegistryError(
                "codex_harness_unavailable",
                f"Codex CLI is not runnable: {probe.get('reason') or 'unavailable'}", 503)
        selected = {
            "harness": harness_id,
            "model": wanted,
            "chat_model_id": "codex/" + wanted,
            "runnable_from_core": True,
            "execution": harness["execution"],
            "tier": "external_subscription",
            "sandbox": "read-only",
            "routes": [{"backend": "codex_cli", "transport": "core_codex_cli",
                        "model": wanted, "chat_model_id": "codex/" + wanted,
                        "available": True}],
        }
    elif harness["execution"] == "core_antigravity_cli":
        from modules.antigravity_harness import probe_antigravity

        probe = await asyncio.to_thread(probe_antigravity)
        offered = [str(m) for m in (probe.get("models") or []) if str(m).strip()]
        if not offered:
            offered = [str(m) for m in ((harness.get("models") or {}).get("available_models") or [])
                       if str(m).strip()]
        default_model = str((harness.get("models") or {}).get("default_model") or "")
        wanted = str(model or default_model or "").strip()
        if wanted.startswith("antigravity/"):
            wanted = wanted[len("antigravity/"):]
        if wanted not in offered:
            raise HarnessRegistryError("model_not_found",
                                       f"model is not offered by {harness_id}: {model!r}", 404)
        if not probe.get("available"):
            raise HarnessRegistryError(
                "antigravity_harness_unavailable",
                f"Antigravity CLI is not runnable: {probe.get('reason') or 'unavailable'}", 503)
        if not probe.get("mcp_tools_cached"):
            raise HarnessRegistryError(
                "antigravity_mcp_unavailable",
                "Antigravity CLI has no cached niblit MCP tool schemas; connect/authenticate niblit in agy via /mcp",
                503)
        selected = {
            "harness": harness_id,
            "model": wanted,
            "chat_model_id": "antigravity/" + wanted,
            "runnable_from_core": True,
            "execution": harness["execution"],
            "tier": "external_subscription",
            "sandbox": "terminal_sandbox_mcp_only",
            "identity": "antigravity.user",
            "routes": [{"backend": "antigravity_cli", "transport": "core_antigravity_cli",
                        "model": wanted, "chat_model_id": "antigravity/" + wanted,
                        "available": True}],
        }
    elif harness["execution"] == "core_freebuff_cli":
        from modules.freebuff_harness import probe_freebuff

        probe = await asyncio.to_thread(probe_freebuff)
        offered = [str(m) for m in (probe.get("models") or []) if str(m).strip()]
        if not offered:
            offered = [str(m) for m in ((harness.get("models") or {}).get("available_models") or [])
                       if str(m).strip()]
        default_model = str((harness.get("models") or {}).get("default_model") or "")
        wanted = str(model or default_model or "").strip()
        if wanted.startswith("freebuff/"):
            wanted = wanted[len("freebuff/"):]
        if wanted not in offered:
            raise HarnessRegistryError("model_not_found",
                                       f"model is not offered by {harness_id}: {model!r}", 404)
        if not probe.get("available"):
            reason = str(probe.get("reason") or "freebuff_unavailable")
            status = 409 if reason == "freebuff_headless_unsupported" else 503
            raise HarnessRegistryError(
                reason,
                f"Freebuff harness is not runnable: {reason}", status)
        selected = {
            "harness": harness_id,
            "model": wanted,
            "chat_model_id": "freebuff/" + wanted,
            "runnable_from_core": True,
            "execution": harness["execution"],
            "tier": "external_subscription",
            "identity": "freebuff.user",
            "routes": [{"backend": "freebuff_cli", "transport": "core_freebuff_cli",
                        "model": wanted, "chat_model_id": "freebuff/" + wanted,
                        "available": True}],
        }
    else:
        offered = [str(m) for m in ((harness.get("models") or {}).get("available_models") or []) if str(m).strip()]
        wanted = str(model or "").strip()
        if wanted in ("", "provider_managed"):
            wanted = "provider_managed"
        elif offered and wanted not in offered:
            raise HarnessRegistryError(
                "model_not_found",
                f"model is not offered by {harness_id}: {model!r}", 404)
        elif not offered:
            raise HarnessRegistryError(
                "model_is_provider_managed",
                f"{harness_id} chooses its own models; select the harness without a Niblit model", 409)
        selected = {
            "harness": harness_id,
            "model": wanted,
            "runnable_from_core": False,
            "execution": harness["execution"],
        }
    record = {
        "contract": CONTRACT,
        "version": 1,
        **selected,
        "selected_at": time.time(),
        "shared": shared_workspace.describe(),
    }
    _write_selection(record)
    return {**record, "selected": True}


__all__ = [
    "CONTRACT", "RUN_CONTRACT", "DEFAULT_REGISTRY_PATH", "HarnessRegistryError",
    "load_config", "validate_config", "resolve_tool_surface", "model_param_b",
    "model_tier", "probe_local_models", "detect_external", "list_harnesses",
    "get_harness", "selection_file", "current_selection", "resolve_local_model",
    "select_harness",
]
