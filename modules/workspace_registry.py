"""R22 authoritative workspace registry.

The Desktop renders what this module returns; it does not keep a second list of
workspaces in a component. Each definition carries identity, route, icon,
category, declared capabilities and required permissions, and an
``availability`` value derived from an actual probe of the subsystem that owns
the workspace.

Honesty rules:

* a workspace is never ``available`` because a route exists or an icon renders;
* ``degraded`` carries the observed reason (for example Cloud returning 503);
* probes are bounded and cached briefly, and a probe failure is reported as
  ``unavailable`` with its error class rather than being retried into a
  misleading "healthy" state.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

CONTRACT = "niblit.workspace-registry/1"
CACHE_TTL_SECONDS = 20.0

_lock = threading.Lock()
_cache: dict[str, Any] = {"at": 0.0, "payload": None}


def _bool_env(name: str) -> bool:
    return (os.environ.get(name) or "").strip() in ("1", "true", "yes", "on")


# ── definitions ──────────────────────────────────────────────────────────────
# `health` names the owning probe. `capabilities` are real capability ids or
# tool prefixes served by Core, not marketing labels.

WORKSPACES: list[dict[str, Any]] = [
    {"id": "chat", "name": "Chat", "category": "Intelligence", "icon": "chat",
     "description": "One conversation that discovers and runs Niblit capabilities.",
     "route": "/chat", "health": "core",
     "capabilities": ["agent.chat", "agent.tools", "attachments", "memory.retrieval"],
     "required_permissions": ["chat:send"]},
    {"id": "browser", "name": "Browser", "category": "Intelligence", "icon": "browser",
     "description": "Embedded WebView2 browser with tabs, inspection and page research.",
     "route": "/browser", "health": "desktop_host",
     "capabilities": ["browser.session", "browser.inspect", "browser.research"],
     "required_permissions": ["browser:navigate"], "requires_desktop_host": True},
    {"id": "search", "name": "Search", "category": "Intelligence", "icon": "search",
     "description": "Discover, retrieve and cite Internet sources through the Internet Manager.",
     "route": "/search", "health": "internet",
     "capabilities": ["internet.discover", "internet.retrieval", "internet.passages"],
     "required_permissions": ["internet:read"]},
    {"id": "research", "name": "Research", "category": "Intelligence", "icon": "research",
     "description": "Multi-query research with evidence, citations and Lean evaluation.",
     "route": "/intel", "health": "internet",
     "capabilities": ["internet.research", "internet.citations", "eval.retrieval",
                      "quant.lean_analysis"],
     "required_permissions": ["internet:read"]},
    {"id": "learning", "name": "Learning", "category": "Intelligence", "icon": "learning",
     "description": "Study and recall through Core knowledge, skills and memory tools.",
     "route": "/workspace/learning", "health": "core",
     "capabilities": ["knowledge.recall", "knowledge.stats", "skills"],
     "required_permissions": ["knowledge:read"]},
    {"id": "memory", "name": "Memory", "category": "Intelligence", "icon": "memory",
     "description": "Authorised memory records, provenance and contradictions.",
     "route": "/memory", "health": "memory",
     "capabilities": ["memory.search", "memory.records", "memory.contradictions"],
     "required_permissions": ["memory:read"]},

    {"id": "business", "name": "Business", "category": "Work", "icon": "business",
     "description": "Business analysis over governed files, research and Core tools.",
     "route": "/workspace/business", "health": "core",
     "capabilities": ["files.read", "internet.research", "agent.tools"],
     "required_permissions": ["files:read"]},
    {"id": "planning", "name": "Planning", "category": "Work", "icon": "planning",
     "description": "Decompose objectives and track plans through Core's governed loop.",
     "route": "/workspace/planning", "health": "core",
     "capabilities": ["agent.chat", "tasks", "memory.search"],
     "required_permissions": ["chat:send"]},
    {"id": "construction", "name": "Construction", "category": "Work", "icon": "construction",
     "description": "Construction and engineering research with cited sources and Lean computation.",
     "route": "/workspace/construction", "health": "internet",
     "capabilities": ["internet.research", "quant.lean_analysis", "files.read"],
     "required_permissions": ["internet:read"]},
    {"id": "code", "name": "Code", "category": "Work", "icon": "code",
     "description": "Repository inspection, workspace editing and bounded test execution.",
     "route": "/workspace/code", "health": "desktop_commander",
     "capabilities": ["desktop.inspect_repository", "workspace.write", "run_tests"],
     "required_permissions": ["repository:read", "workspace:write"]},
    {"id": "architecture", "name": "Architecture & Design", "category": "Work",
     "icon": "architecture",
     "description": "Architecture records, ADRs and runtime topology.",
     "route": "/architecture", "health": "core",
     "capabilities": ["architecture.catalogue", "docs.read"],
     "required_permissions": ["docs:read"]},
    {"id": "creativity", "name": "Creativity", "category": "Work", "icon": "creativity",
     "description": "Idea generation and drafting with Core context and memory.",
     "route": "/workspace/creativity", "health": "core",
     "capabilities": ["agent.chat", "memory.search"],
     "required_permissions": ["chat:send"]},

    {"id": "market", "name": "Market Desk", "category": "Operations", "icon": "market",
     "description": "Existing market research, positions and governed execution.",
     "route": "/market", "health": "trading",
     "capabilities": ["market.research", "market.positions", "trading.read",
                      "quant.lean_analysis"],
     "required_permissions": ["market:read"]},
    {"id": "execution", "name": "Execution", "category": "Operations", "icon": "execution",
     "description": "Paper trading and guarded execution runtime.",
     "route": "/trading", "health": "trading",
     "capabilities": ["paper.trading", "execution.readiness"],
     "required_permissions": ["trading:read"]},
    {"id": "command", "name": "Command", "category": "Operations", "icon": "command",
     "description": "Every registered capability with schemas, risk and approvals.",
     "route": "/commands", "health": "command_registry",
     "capabilities": ["governed.commands", "tool.schemas", "approvals"],
     "required_permissions": ["command:execute"]},
    {"id": "control", "name": "Control Plane", "category": "Operations", "icon": "control",
     "description": "Services, models, capabilities and the audit log.",
     "route": "/control", "health": "core",
     "capabilities": ["control.services", "control.models", "audit"],
     "required_permissions": ["control:read"]},
    {"id": "desktop", "name": "Desktop Commander", "category": "Operations", "icon": "desktop",
     "description": "Observe the wider desktop; write only inside the Niblit workspace.",
     "route": "/desktop", "health": "desktop_commander",
     "capabilities": ["desktop.inspect_repository", "desktop.read_file",
                      "desktop.write_file", "desktop.run_command"],
     "required_permissions": ["desktop:read", "desktop:write"]},
    {"id": "files", "name": "Files", "category": "Operations", "icon": "files",
     "description": "Browse, preview and render the Niblit workspace.",
     "route": "/files", "health": "workspace",
     "capabilities": ["files.list", "files.preview", "files.search"],
     "required_permissions": ["files:read"]},

    {"id": "system", "name": "System Overview", "category": "System", "icon": "system",
     "description": "Live health of Core, Cloud, Lean and Desktop from real contracts.",
     "route": "/overview", "health": "core",
     "capabilities": ["health", "diagnostics"],
     "required_permissions": []},
    {"id": "models", "name": "Models", "category": "System", "icon": "models",
     "description": "Model inventory, identity, availability and role routing.",
     "route": "/models", "health": "cloud",
     "capabilities": ["models.inventory", "models.identity", "models.roles"],
     "required_permissions": ["models:read"]},
    {"id": "capabilities", "name": "Capabilities", "category": "System",
     "icon": "capabilities",
     "description": "MCP servers, executable tools, skills and effective permissions.",
     "route": "/capabilities", "health": "capability_registry",
     "capabilities": ["capability.registry", "capability.resolution",
                      "mcp.servers", "skills.registry"],
     "required_permissions": ["capabilities:read"]},
    {"id": "activity", "name": "Activity", "category": "System", "icon": "activity",
     "description": "Cross-pillar traces, spans and operational outcomes.",
     "route": "/activity", "health": "core",
     "capabilities": ["telemetry.traces", "telemetry.status"],
     "required_permissions": ["telemetry:read"]},
    {"id": "settings", "name": "Settings", "category": "System", "icon": "settings",
     "description": "Connection, preferences and runtime binding.",
     "route": "/settings", "health": "core",
     "capabilities": ["preferences", "runtime.binding"],
     "required_permissions": []},
]

_BY_ID = {workspace["id"]: workspace for workspace in WORKSPACES}


# ── probes ───────────────────────────────────────────────────────────────────

def _probe_core(core: Any) -> tuple[str, str]:
    if core is None:
        return "degraded", "Core object is not bound in this process yet"
    return "available", "Core bound"


def _probe_internet(core: Any) -> tuple[str, str]:
    try:
        from modules.internet.plan import build_registry
        providers = build_registry()
        available = [p.provider_id for p in providers if p.availability().get("available")]
        if not available:
            return "unavailable", "No configured search provider is available"
        return "available", "Providers: " + ", ".join(available)
    except Exception as exc:
        return "unavailable", f"{type(exc).__name__}: {exc}"[:200]


def _probe_memory(core: Any) -> tuple[str, str]:
    try:
        from modules.memory_intel.api import get_engine
        engine = get_engine()
        capabilities = engine.capabilities()
        if capabilities.get("store") and capabilities["store"].get("exists") is False:
            return "degraded", "Memory store has not been created yet"
        return "available", "Memory engine ready"
    except Exception as exc:
        return "degraded", f"{type(exc).__name__}: {exc}"[:200]


def _probe_command_registry(core: Any) -> tuple[str, str]:
    try:
        from modules.core_tool_runtime import get_existing_governed_tool_loop
        loop = get_existing_governed_tool_loop()
        if loop is None:
            return "degraded", "Registry initialises on first governed request"
        return "available", f"{len(loop.allowed_tool_names())} registered capabilities"
    except Exception as exc:
        return "degraded", f"{type(exc).__name__}: {exc}"[:200]


def _probe_trading(core: Any) -> tuple[str, str]:
    manager = getattr(core, "trading_runtime_manager", None) if core is not None else None
    if manager is None:
        return "degraded", "Trading runtime manager is not bound"
    return "available", "Trading runtime bound"


def _probe_workspace(core: Any) -> tuple[str, str]:
    try:
        from modules.desktop_commander import workspace_root
        root = workspace_root()
        return "available", f"Workspace {root}"
    except Exception as exc:
        return "unavailable", f"{type(exc).__name__}: {exc}"[:200]


def _probe_capability_registry(core: Any) -> tuple[str, str]:
    try:
        from modules.capability_registry import get_capability_registry
        snapshot = get_capability_registry().snapshot()
        counts = snapshot["counts"]
        if counts["tools"] == 0:
            return "degraded", "Registry has not been synchronised with the governed loop yet"
        healthy = counts["mcp_servers_healthy"]
        total = counts["mcp_servers"]
        return "available", (
            f"{counts['tools']} tools ({counts['mcp_tools']} MCP), "
            f"{counts['skills']} skills, MCP servers {healthy}/{total} healthy")
    except Exception as exc:
        return "unavailable", f"{type(exc).__name__}: {exc}"[:200]


def _probe_desktop_commander(core: Any) -> tuple[str, str]:
    try:
        from modules.desktop_commander import status
        state = status()
        if not state.get("available"):
            return "unavailable", str(state.get("workspace", {}).get("error"))
        return "available", f"{state['tool_count']} governed desktop tools"
    except Exception as exc:
        return "unavailable", f"{type(exc).__name__}: {exc}"[:200]


def _probe_desktop_host(core: Any) -> tuple[str, str]:
    """Browser availability needs the Tauri host, not merely a bound Core.

    Core's own instance id is generated at import, so it proves nothing about a
    running desktop. Look for the actual desktop process; when it is absent the
    workspace is degraded with that reason rather than advertised as usable.
    """
    try:
        import subprocess
        import sys
        if sys.platform == "win32":
            completed = subprocess.run(["tasklist", "/fo", "csv", "/nh"],
                                       capture_output=True, text=True, timeout=10,
                                       encoding="utf-8", errors="replace")
            names = (completed.stdout or "").casefold()
            for candidate in ("niblit-ui.exe", "niblit.exe", "niblit desktop.exe"):
                if candidate in names:
                    return "available", f"Desktop host process observed ({candidate})"
            return "degraded", "Desktop host process is not running; the Browser workspace needs it"
        for entry in Path("/proc").iterdir() if Path("/proc").exists() else []:
            try:
                command = (entry / "comm").read_text(encoding="utf-8").strip().casefold()
            except OSError:
                continue
            if "niblit" in command and ("ui" in command or "desktop" in command):
                return "available", f"Desktop host process observed ({command})"
        return "degraded", "Desktop host process is not running; the Browser workspace needs it"
    except Exception as exc:
        return "degraded", f"Desktop host could not be probed: {type(exc).__name__}"


def _probe_cloud(core: Any) -> tuple[str, str]:
    try:
        from modules.internet.orchestrator import CloudClient
        state = CloudClient().status().as_dict()
        if state.get("available"):
            model = state.get("model") or "unreported model"
            return "available", f"Cloud inference available ({model})"
        return "degraded", str(state.get("reason") or "Cloud is unavailable")[:200]
    except Exception as exc:
        return "unavailable", f"{type(exc).__name__}: {exc}"[:200]


PROBES: dict[str, Callable[[Any], tuple[str, str]]] = {
    "core": _probe_core,
    "internet": _probe_internet,
    "memory": _probe_memory,
    "command_registry": _probe_command_registry,
    "capability_registry": _probe_capability_registry,
    "trading": _probe_trading,
    "workspace": _probe_workspace,
    "desktop_commander": _probe_desktop_commander,
    "desktop_host": _probe_desktop_host,
    "cloud": _probe_cloud,
}


def snapshot(core: Any, *, refresh: bool = False) -> dict[str, Any]:
    now = time.time()
    with _lock:
        if not refresh and _cache["payload"] and now - _cache["at"] < CACHE_TTL_SECONDS:
            return _cache["payload"]
    results: dict[str, tuple[str, str]] = {}
    for key, probe in PROBES.items():
        if key in results:
            continue
        try:
            results[key] = probe(core)
        except Exception as exc:  # a probe defect must not break the launcher
            results[key] = ("unavailable", f"{type(exc).__name__}: {exc}"[:200])
    items = []
    counts = {"available": 0, "degraded": 0, "unavailable": 0}
    for workspace in WORKSPACES:
        availability, detail = results.get(workspace["health"], ("unavailable", "No probe"))
        counts[availability] = counts.get(availability, 0) + 1
        items.append({**workspace, "availability": availability, "detail": detail})
    payload = {"contract": CONTRACT, "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "workspaces": items, "counts": counts, "total": len(items)}
    with _lock:
        _cache.update({"at": now, "payload": payload})
    return payload


def get(workspace_id: str) -> dict[str, Any] | None:
    workspace = _BY_ID.get(workspace_id)
    return dict(workspace) if workspace else None


def routes() -> list[str]:
    return [workspace["route"] for workspace in WORKSPACES]


def categories() -> list[str]:
    seen: list[str] = []
    for workspace in WORKSPACES:
        if workspace["category"] not in seen:
            seen.append(workspace["category"])
    return seen


def validate() -> list[str]:
    """Structural invariants used by the registry test."""
    problems: list[str] = []
    ids: set[str] = set()
    routes_seen: set[str] = set()
    for workspace in WORKSPACES:
        for field in ("id", "name", "category", "icon", "description", "route", "health"):
            if not workspace.get(field):
                problems.append(f"{workspace.get('id', '?')}: missing {field}")
        if workspace["id"] in ids:
            problems.append(f"duplicate id {workspace['id']}")
        ids.add(workspace["id"])
        if workspace["health"] not in PROBES:
            problems.append(f"{workspace['id']}: unknown probe {workspace['health']}")
        route = workspace["route"]
        if route in routes_seen:
            problems.append(f"duplicate route {route}")
        routes_seen.add(route)
        if not isinstance(workspace.get("capabilities"), list) or not workspace["capabilities"]:
            problems.append(f"{workspace['id']}: capabilities must be a non-empty list")
        if not isinstance(workspace.get("required_permissions"), list):
            problems.append(f"{workspace['id']}: required_permissions must be a list")
    return problems


__all__ = ["CONTRACT", "WORKSPACES", "snapshot", "get", "routes", "categories", "validate"]
