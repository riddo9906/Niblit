"""R23 unified capability registry: MCP servers, tools, skills and resolution.

One registry, one execution path. This module does not execute anything itself:
it discovers MCP servers, validates their manifests and schemas, publishes the
approved subset onto Core's existing governed tool loop
(``modules.llm_tool_loop.LlmToolLoop``), and records what happened.

Boundaries that are deliberate:

* the model never receives a tool it is not allowed to consider;
* an MCP server never becomes the authority for Niblit permissions — its tools
  are registered with risk, workspace and approval metadata that Core enforces;
* a skill supplies instructions only; it never grants a capability;
* discovery is not authority: a tool can be registered and still unavailable or
  denied for a given actor/workspace.

State lives in the same data directory as the rest of Core
(``NIBLIT_DATA_DIR``), in ``capability_registry.db``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger("Niblit.CapabilityRegistry")

CONTRACT = "niblit.capability-registry/1"
SCHEMA_VERSION = 1
_MANIFEST_DIR = Path(__file__).resolve().parents[1] / "config" / "mcp_servers"
_AUDIT_COMMIT_DEFAULT = 0.25
_AUDIT_QUEUE_MAX = 1000
_AUDIT_BATCH_MAX = 64

_SCHEMA = """
CREATE TABLE IF NOT EXISTS registry_meta (
    key TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_servers (
    server_id TEXT PRIMARY KEY,
    display_name TEXT,
    transport TEXT,
    protocol_version TEXT,
    trust_level TEXT,
    execution_profile TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    health TEXT NOT NULL DEFAULT 'unknown',
    last_error TEXT,
    last_checked REAL,
    connected_at REAL,
    manifest_hash TEXT,
    version TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS mcp_tools (
    server_id TEXT NOT NULL,
    remote_name TEXT NOT NULL,
    public_name TEXT NOT NULL,
    description TEXT,
    schema_json TEXT NOT NULL,
    schema_hash TEXT NOT NULL,
    risk_class TEXT,
    side_effect_level TEXT,
    requires_authorization INTEGER NOT NULL DEFAULT 0,
    permissions_json TEXT,
    allowed_workspaces_json TEXT,
    discovered_at REAL NOT NULL,
    PRIMARY KEY (server_id, remote_name)
);
CREATE TABLE IF NOT EXISTS tool_records (
    tool_id TEXT PRIMARY KEY,
    provider TEXT,
    provider_type TEXT,
    version TEXT,
    risk_class TEXT,
    side_effect_level TEXT,
    requires_authorization INTEGER,
    permissions_json TEXT,
    allowed_workspaces_json TEXT,
    schema_hash TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS skill_records (
    skill_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    version TEXT,
    description TEXT,
    trust_state TEXT,
    enabled INTEGER NOT NULL DEFAULT 1,
    required_capabilities_json TEXT,
    allowed_workspaces_json TEXT,
    constraints_json TEXT,
    success_criteria_json TEXT,
    path TEXT,
    integrity_hash TEXT,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS execution_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trace_id TEXT,
    task_id TEXT,
    workspace_id TEXT,
    actor_id TEXT,
    model_id TEXT,
    tool_id TEXT,
    status TEXT,
    duration_ms REAL,
    error TEXT,
    recorded_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event TEXT NOT NULL,
    subject TEXT,
    outcome TEXT,
    detail TEXT,
    recorded_at REAL NOT NULL
);
-- R27: which of this registry's canonical capabilities are exposed to EXTERNAL
-- clients (MCP/REST). This is an export view of the same capabilities, not a
-- second registry: the record must name a governed capability that Core still
-- validates and dispatches on every call.
CREATE TABLE IF NOT EXISTS external_exposure (
    tool_name TEXT PRIMARY KEY,
    capability_id TEXT NOT NULL,
    version TEXT,
    executor TEXT,
    risk_class TEXT,
    side_effect_level TEXT,
    requires_authorization INTEGER NOT NULL DEFAULT 0,
    scopes_json TEXT,
    roles_json TEXT,
    workspaces_json TEXT,
    executable INTEGER NOT NULL DEFAULT 0,
    state TEXT,
    synced_at REAL NOT NULL
);
"""


def data_directory() -> Path:
    configured = (os.environ.get("NIBLIT_DATA_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "data"


def registry_path() -> Path:
    return data_directory() / "capability_registry.db"


def _now() -> float:
    return time.time()


def _audit_commit_interval() -> float:
    """Debounce interval for the buffered audit writer (memory commit pattern)."""
    try:
        return max(0.05, min(60.0, float(
            os.environ.get("NIBLIT_AUDIT_COMMIT_INTERVAL", str(_AUDIT_COMMIT_DEFAULT)))))
    except (TypeError, ValueError):
        return _AUDIT_COMMIT_DEFAULT


def _iso(ts: float | None = None) -> str | None:
    if ts is None:
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(ts)))


def _hash(value: Any) -> str:
    blob = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class CapabilityRegistry:
    """Persistent MCP/tool/skill registry plus schema-bound publication."""

    def __init__(self, manifest_dir: Path | None = None, db_path: Path | None = None):
        self._lock = threading.RLock()
        self._manifest_dir = Path(manifest_dir) if manifest_dir else _MANIFEST_DIR
        self._db_path = Path(db_path) if db_path else registry_path()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._connections: dict[str, Any] = {}
        self._tool_cache: dict[str, list[dict[str, Any]]] = {}
        self._published: dict[str, list[str]] = {}
        self._audit_condition = threading.Condition()
        self._audit_queue: list[tuple[str, str, str, str, float]] = []
        self._audit_thread: threading.Thread | None = None
        self._audit_writing = 0
        self._init_db()

    # ── persistence ───────────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self._db_path), timeout=10)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_db(self) -> None:
        with self._connect() as connection:
            connection.executescript(_SCHEMA)
            connection.execute(
                "INSERT OR REPLACE INTO registry_meta(key, value) VALUES(?, ?)",
                ("schema_version", str(SCHEMA_VERSION)),
            )

    def _audit(self, event: str, subject: str, outcome: str, detail: str = "",
               *, recorded_at: float | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO audit_events(event, subject, outcome, detail, recorded_at) VALUES(?,?,?,?,?)",
                (event, subject, outcome, detail[:2000],
                 _now() if recorded_at is None else float(recorded_at)),
            )

    def record_audit(self, event: str, subject: str, outcome: str, detail: str = "",
                     *, recorded_at: float | None = None) -> None:
        """Public audit write for other Core boundaries (R27 external connectors).

        Uses the same append-only ``audit_events`` table as every other registry
        decision, so an external call is auditable beside a Chat tool call.
        """
        self._audit(event, subject, outcome, detail, recorded_at=recorded_at)

    def queue_audit(self, event: str, subject: str, outcome: str, detail: str = "",
                    *, recorded_at: float | None = None) -> None:
        """Queue one audit row for the background buffered writer.

        The reply path only appends to this in-memory queue; rows are written
        to the same ``audit_events`` table in batches on the commit interval.
        """
        row = (str(event), str(subject), str(outcome), str(detail)[:2000],
               float(recorded_at if recorded_at is not None else _now()))
        with self._audit_condition:
            if len(self._audit_queue) >= _AUDIT_QUEUE_MAX:
                self._audit_queue.pop(0)
                log.warning("Audit queue full; dropped oldest pending row")
            self._audit_queue.append(row)
            if self._audit_thread is None or not self._audit_thread.is_alive():
                self._audit_thread = threading.Thread(
                    target=self._audit_worker_loop, daemon=True,
                    name="NiblitGovernanceAuditWriter")
                self._audit_thread.start()
            self._audit_condition.notify_all()

    def _audit_many(self, rows: list[tuple[str, str, str, str, float]]) -> None:
        if not rows:
            return
        connection = None
        try:
            connection = self._connect()
            with connection:
                connection.executemany(
                    "INSERT INTO audit_events(event, subject, outcome, detail, recorded_at) "
                    "VALUES(?,?,?,?,?)",
                    rows,
                )
        except Exception as exc:  # an audit outage must never break a chat reply
            log.warning("Buffered audit write failed (%d rows): %s",
                        len(rows), type(exc).__name__)
        finally:
            if connection is not None:
                connection.close()

    def _drain_audit_queue(self) -> None:
        with self._audit_condition:
            if not self._audit_queue:
                return
            batch = self._audit_queue[:]
            del self._audit_queue[:]
            self._audit_writing += 1
        try:
            self._audit_many(batch)
        finally:
            with self._audit_condition:
                self._audit_writing -= 1
                self._audit_condition.notify_all()

    def _audit_worker_loop(self) -> None:
        while True:
            with self._audit_condition:
                while not self._audit_queue:
                    self._audit_condition.wait(timeout=0.5)
                deadline = time.monotonic() + _audit_commit_interval()
                while self._audit_queue and len(self._audit_queue) < _AUDIT_BATCH_MAX:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    self._audit_condition.wait(timeout=min(remaining, 0.25))
            self._drain_audit_queue()

    def flush_audit(self, timeout: float = 2.0) -> None:
        """Write pending audit rows now (tests and shutdown paths)."""
        self._drain_audit_queue()
        deadline = time.monotonic() + max(0.05, float(timeout))
        with self._audit_condition:
            while self._audit_writing and time.monotonic() < deadline:
                self._audit_condition.wait(
                    timeout=min(0.05, max(0.0, deadline - time.monotonic())))

    # ── external exposure (R27) ───────────────────────────────────────────
    def sync_external_exposure(self, records: Iterable[dict[str, Any]]) -> int:
        """Record the external export view of canonical capabilities.

        This does not grant anything. It publishes which native/MCP capabilities
        a connector declares, so the Capabilities workspace and the operator can
        see the export surface next to the import surface.
        """
        count = 0
        with self._lock:
            with self._connect() as connection:
                connection.execute("DELETE FROM external_exposure")
                for item in records:
                    connection.execute(
                        "INSERT OR REPLACE INTO external_exposure(tool_name, capability_id,"
                        " version, executor, risk_class, side_effect_level,"
                        " requires_authorization, scopes_json, roles_json, workspaces_json,"
                        " executable, state, synced_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (item["tool_name"], item["capability_id"], item.get("version"),
                         item.get("executor"), item.get("risk_class"),
                         item.get("side_effect_level"),
                         1 if item.get("requires_authorization") else 0,
                         json.dumps(item.get("scopes") or []),
                         json.dumps(item.get("roles") or []),
                         json.dumps(item.get("workspaces") or []),
                         1 if item.get("executable") else 0,
                         item.get("state"), _now()),
                    )
                    count += 1
            self._audit("external.exposure.synced", "connector", "ok",
                        json.dumps({"tools": count}))
        return count

    def external_exposure(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM external_exposure ORDER BY tool_name").fetchall()
        return [{
            "tool_name": row["tool_name"], "capability_id": row["capability_id"],
            "version": row["version"], "executor": row["executor"],
            "risk_class": row["risk_class"], "side_effect_level": row["side_effect_level"],
            "requires_authorization": bool(row["requires_authorization"]),
            "scopes": json.loads(row["scopes_json"] or "[]"),
            "roles": json.loads(row["roles_json"] or "[]"),
            "workspaces": json.loads(row["workspaces_json"] or "[]"),
            "executable": bool(row["executable"]), "state": row["state"],
            "synced_at": _iso(row["synced_at"]),
        } for row in rows]

    def record_execution(self, *, tool_id: str, status: str,
                         trace_id: str | None = None, task_id: str | None = None,
                         workspace_id: str | None = None, actor_id: str | None = None,
                         model_id: str | None = None, duration_ms: float | None = None,
                         error: str | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO execution_records(trace_id, task_id, workspace_id, actor_id, model_id,"
                " tool_id, status, duration_ms, error, recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (trace_id, task_id, workspace_id, actor_id, model_id, tool_id, status,
                 duration_ms, (error or "")[:2000] or None, _now()),
            )

    # ── manifests ─────────────────────────────────────────────────────────
    def manifests(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if not self._manifest_dir.is_dir():
            return items
        for path in sorted(self._manifest_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                log.warning("MCP manifest %s unreadable: %s", path.name, type(exc).__name__)
                self._audit("mcp.manifest.invalid", path.name, "rejected", type(exc).__name__)
                continue
            if not isinstance(payload, dict):
                continue
            server_id = str(payload.get("server_id") or "").strip()
            if not server_id:
                self._audit("mcp.manifest.invalid", path.name, "rejected", "missing server_id")
                continue
            payload["_manifest_path"] = str(path)
            items.append(payload)
        return items

    def validate_manifest(self, manifest: dict[str, Any]) -> list[str]:
        problems: list[str] = []
        for field in ("server_id", "display_name", "transport", "trust_level"):
            if not str(manifest.get(field) or "").strip():
                problems.append(f"missing {field}")
        transport = str(manifest.get("transport") or "")
        if transport not in {"stdio", "streamable_http"}:
            problems.append(f"unsupported transport {transport!r}")
        if transport == "stdio":
            if not str(manifest.get("python") or manifest.get("command") or "").strip():
                problems.append("stdio server needs a python/command executable")
            if not manifest.get("args"):
                problems.append("stdio server needs args")
        if not isinstance(manifest.get("tools"), dict) or not manifest["tools"]:
            problems.append("no tool policy declared")
        return problems

    # ── MCP lifecycle ─────────────────────────────────────────────────────
    def _record_server(self, manifest: dict[str, Any], *, enabled: bool,
                       health: str, error: str | None = None,
                       connected: bool = False) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT INTO mcp_servers(server_id, display_name, transport, protocol_version,"
                " trust_level, execution_profile, enabled, health, last_error, last_checked,"
                " connected_at, manifest_hash, version, updated_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
                " ON CONFLICT(server_id) DO UPDATE SET"
                " display_name=excluded.display_name, transport=excluded.transport,"
                " protocol_version=excluded.protocol_version, trust_level=excluded.trust_level,"
                " execution_profile=excluded.execution_profile, enabled=excluded.enabled,"
                " health=excluded.health, last_error=excluded.last_error,"
                " last_checked=excluded.last_checked,"
                " connected_at=COALESCE(excluded.connected_at, mcp_servers.connected_at),"
                " manifest_hash=excluded.manifest_hash, version=excluded.version,"
                " updated_at=excluded.updated_at",
                (
                    manifest["server_id"], manifest.get("display_name"), manifest.get("transport"),
                    manifest.get("protocol_version"), manifest.get("trust_level"),
                    manifest.get("execution_profile"), 1 if enabled else 0, health,
                    (error or "")[:1000] or None, _now(),
                    _now() if connected else None,
                    _hash({k: v for k, v in manifest.items() if not k.startswith("_")}),
                    manifest.get("version"), _now(),
                ),
            )

    def _is_enabled(self, server_id: str) -> bool:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT enabled FROM mcp_servers WHERE server_id=?", (server_id,)
            ).fetchone()
        return True if row is None else bool(row["enabled"])

    def set_enabled(self, server_id: str, enabled: bool, loop: Any = None) -> dict[str, Any]:
        """Enable/disable a server and make the change take effect at runtime."""
        with self._lock:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT server_id FROM mcp_servers WHERE server_id=?", (server_id,)
                ).fetchone()
                if row is None:
                    raise KeyError(server_id)
                connection.execute(
                    "UPDATE mcp_servers SET enabled=?, updated_at=? WHERE server_id=?",
                    (1 if enabled else 0, _now(), server_id),
                )
            removed: list[str] = []
            if not enabled and loop is not None:
                removed = self._unpublish_server(loop, server_id)
            self._audit("mcp.server.enabled" if enabled else "mcp.server.disabled",
                        server_id, "ok", json.dumps({"removed_tools": removed}))
            return {"server_id": server_id, "enabled": bool(enabled), "removed_tools": removed}

    def _connect_server(self, manifest: dict[str, Any]):
        """Connect through the official MCP SDK stdio client."""
        from modules.mcp_agent_bridge import _MCPServerConnection

        config = {
            "name": manifest["server_id"].replace(".", "_"),
            "command": manifest.get("python") or manifest.get("command"),
            "args": list(manifest.get("args") or []),
            "env": dict(manifest.get("env") or {}),
            "cwd": manifest.get("cwd"),
        }
        return _MCPServerConnection(config)

    def connect(self, manifest: dict[str, Any], *, retries: int = 2) -> dict[str, Any]:
        """Connect, negotiate, discover and validate one server's tools."""
        server_id = manifest["server_id"]
        # One server process per registry: a repeated sync must not spawn a
        # second child or re-negotiate an already healthy session.
        if server_id in self._connections and self._tool_cache.get(server_id):
            return {"server_id": server_id, "connected": True,
                    "tools": self._tool_cache[server_id], "reused": True}
        problems = self.validate_manifest(manifest)
        if problems:
            self._record_server(manifest, enabled=False, health="invalid",
                                error="; ".join(problems))
            self._audit("mcp.server.invalid", server_id, "rejected", "; ".join(problems))
            return {"server_id": server_id, "connected": False, "errors": problems, "tools": []}

        last_error = None
        for attempt in range(1, max(1, retries) + 1):
            try:
                connection = self._connect_server(manifest)
                discovered = list(connection.tools)
                self._connections[server_id] = connection
                tools = [self._describe_tool(manifest, tool) for tool in discovered]
                self._record_server(manifest, enabled=True, health="healthy", connected=True)
                with self._connect() as db:
                    db.execute("DELETE FROM mcp_tools WHERE server_id=?", (server_id,))
                    for item in tools:
                        db.execute(
                            "INSERT INTO mcp_tools(server_id, remote_name, public_name, description,"
                            " schema_json, schema_hash, risk_class, side_effect_level,"
                            " requires_authorization, permissions_json, allowed_workspaces_json,"
                            " discovered_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                            (server_id, item["remote_name"], item["public_name"],
                             item["description"], json.dumps(item["schema"]),
                             item["schema_hash"], item["policy"]["risk_class"],
                             item["policy"]["side_effect_level"],
                             1 if item["policy"]["requires_authorization"] else 0,
                             json.dumps(item["policy"]["permissions"]),
                             json.dumps(item["policy"]["allowed_workspaces"]), _now()),
                        )
                self._tool_cache[server_id] = tools
                self._audit("mcp.server.connected", server_id, "ok",
                            json.dumps({"tools": [t["remote_name"] for t in tools]}))
                return {"server_id": server_id, "connected": True, "tools": tools,
                        "protocol_version": manifest.get("protocol_version")}
            except Exception as exc:  # connection failures surface, never fabricated
                last_error = f"{type(exc).__name__}: {exc}"[:800]
                log.warning("MCP server %s connect attempt %d failed: %s",
                            server_id, attempt, type(exc).__name__)
                time.sleep(min(2.0 * attempt, 4.0))
        self._record_server(manifest, enabled=True, health="unavailable", error=last_error)
        self._audit("mcp.server.connect_failed", server_id, "error", last_error or "")
        return {"server_id": server_id, "connected": False, "errors": [last_error], "tools": []}

    def _describe_tool(self, manifest: dict[str, Any], tool: Any) -> dict[str, Any]:
        remote_name = str(getattr(tool, "name", "") or "")
        policy = dict((manifest.get("tools") or {}).get(remote_name) or {})
        # MCP SDK v2 exposes ``input_schema``; v1 used ``inputSchema``.
        raw_schema = dict(getattr(tool, "input_schema", None)
                          or getattr(tool, "inputSchema", None) or {})
        if raw_schema.get("type") != "object":
            raw_schema = {"type": "object", "properties": {}, "required": []}
        raw_schema.setdefault("properties", {})
        raw_schema.setdefault("required", [])
        raw_schema.setdefault("additionalProperties", False)
        slug = str(manifest["server_id"]).split(".")[-1]
        public_name = "mcp_" + slug + "_" + remote_name
        allowed_workspaces = policy.get("allowed_workspaces") or manifest.get("allowed_workspaces") or []
        return {
            "remote_name": remote_name,
            "public_name": public_name,
            "description": str(policy.get("description")
                               or getattr(tool, "description", "")
                               or remote_name)[:1800],
            "schema": {
                "type": "function",
                "function": {
                    "name": public_name,
                    "description": (
                        f"{manifest.get('display_name') or manifest['server_id']} (MCP). "
                        + str(getattr(tool, "description", "") or remote_name)
                    )[:1800],
                    "parameters": raw_schema,
                },
            },
            "schema_hash": _hash(raw_schema),
            "policy": {
                "risk_class": policy.get("risk_class", "high"),
                "side_effect_level": policy.get("side_effect_level", "unknown"),
                "requires_authorization": bool(policy.get("requires_authorization", True)),
                "permissions": list(policy.get("permissions") or []),
                "allowed_workspaces": list(allowed_workspaces),
                "keywords": list(policy.get("keywords") or []),
            },
        }

    def _unpublish_server(self, loop: Any, server_id: str) -> list[str]:
        from modules.core_tool_runtime import (COMMAND_PERMISSION_ACTIONS,
                                               GOVERNED_COMMAND_METADATA)
        removed = self._published.pop(server_id, [])
        for name in removed:
            getattr(loop, "_tool_map", {}).pop(name, None)
            getattr(loop, "_schemas", {}).pop(name, None)
            getattr(loop, "_tool_metadata", {}).pop(name, None)
            GOVERNED_COMMAND_METADATA.pop(name, None)
            COMMAND_PERMISSION_ACTIONS.pop(name, None)
        if removed:
            self._audit("mcp.tools.unpublished", server_id, "ok", json.dumps(removed))
        return removed

    def publish(self, manifest: dict[str, Any], tools: Iterable[dict[str, Any]],
                loop: Any) -> list[str]:
        """Register approved discovered tools on Core's governed loop."""
        from modules.core_tool_runtime import (COMMAND_PERMISSION_ACTIONS,
                                               GOVERNED_COMMAND_METADATA)
        server_id = manifest["server_id"]
        registered: list[str] = []
        for item in tools:
            public_name = item["public_name"]
            policy = item["policy"]
            metadata = {
                "provider": server_id,
                "provider_type": "mcp",
                "scope": "mcp",
                "category": f"MCP · {manifest.get('display_name') or server_id}",
                "keywords": list(dict.fromkeys(
                    [*policy["keywords"], server_id.split(".")[-1], item["remote_name"]]
                )),
                "risk_class": policy["risk_class"],
                "side_effect_level": policy["side_effect_level"],
                "requires_authorization": policy["requires_authorization"],
                "permissions": policy["permissions"],
                "allowed_workspaces": policy["allowed_workspaces"],
                "version": manifest.get("version"),
                "trust_level": manifest.get("trust_level"),
            }
            loop.register_capability(
                public_name,
                self._dispatcher(server_id, item["remote_name"]),
                item["schema"],
                metadata=metadata,
            )
            GOVERNED_COMMAND_METADATA[public_name] = {
                **metadata,
                "availability": self._availability(server_id),
            }
            if policy["requires_authorization"]:
                COMMAND_PERMISSION_ACTIONS[public_name] = (
                    f"command.mcp.{server_id.split('.')[-1]}.{item['remote_name']}"
                )
            self._record_tool(public_name, server_id, metadata, item["schema_hash"])
            registered.append(public_name)
        self._published[server_id] = registered
        self._audit("mcp.tools.published", server_id, "ok", json.dumps(registered))
        return registered

    def _availability(self, server_id: str) -> Callable[[Any], bool]:
        def check(core: Any = None) -> bool:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT enabled, health FROM mcp_servers WHERE server_id=?", (server_id,)
                ).fetchone()
            return bool(row) and bool(row["enabled"]) and row["health"] == "healthy"
        return check

    def _record_tool(self, tool_id: str, provider: str, metadata: dict[str, Any],
                     schema_hash: str) -> None:
        with self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO tool_records(tool_id, provider, provider_type, version,"
                " risk_class, side_effect_level, requires_authorization, permissions_json,"
                " allowed_workspaces_json, schema_hash, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (tool_id, provider, metadata.get("provider_type"), metadata.get("version"),
                 metadata.get("risk_class"), metadata.get("side_effect_level"),
                 1 if metadata.get("requires_authorization") else 0,
                 json.dumps(metadata.get("permissions") or []),
                 json.dumps(metadata.get("allowed_workspaces") or []),
                 schema_hash, _now()),
            )

    def _dispatcher(self, server_id: str, remote_name: str) -> Callable[..., dict[str, Any]]:
        def invoke(**arguments: Any) -> dict[str, Any]:
            return self.call_tool(server_id, remote_name, arguments)
        return invoke

    def call_tool(self, server_id: str, remote_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._is_enabled(server_id):
            return {"error": "mcp_server_disabled", "server": server_id, "tool": remote_name}
        connection = self._connections.get(server_id)
        if connection is None:
            return {"error": "mcp_server_unavailable", "server": server_id, "tool": remote_name}
        started = time.perf_counter()
        try:
            result = connection.call(remote_name, dict(arguments or {}))
        except Exception as exc:
            self.record_execution(tool_id=f"mcp.{server_id}.{remote_name}", status="error",
                                 duration_ms=round((time.perf_counter() - started) * 1000, 1),
                                 error=type(exc).__name__)
            return {"error": f"mcp_{type(exc).__name__}", "server": server_id, "tool": remote_name}
        chunks: list[str] = []
        for item in getattr(result, "content", []) or []:
            text = getattr(item, "text", None)
            chunks.append(text if isinstance(text, str)
                          else json.dumps({"type": str(getattr(item, "type", "unknown"))}))
        body = "\n".join(chunks)[:12000]
        self.record_execution(tool_id=f"mcp.{server_id}.{remote_name}",
                             status="error" if getattr(result, "isError", False) else "success",
                             duration_ms=round((time.perf_counter() - started) * 1000, 1))
        if getattr(result, "isError", False):
            return {"error": body or "mcp_tool_error", "server": server_id, "tool": remote_name}
        structured = getattr(result, "structuredContent", None)
        return {"server": server_id, "tool": remote_name, "content": body,
                **( {"structured_content": structured} if structured is not None else {})}

    def publish_all(self, loop: Any) -> list[str]:
        """Connect every enabled manifest server and publish its approved tools."""
        published: list[str] = []
        with self._lock:
            for manifest in self.manifests():
                server_id = manifest["server_id"]
                # Seed lifecycle state only once. Re-writing health='unknown' on
                # every sync would erase a healthy observation from an earlier
                # connection and make the management view lie.
                with self._connect() as connection:
                    row = connection.execute(
                        "SELECT health FROM mcp_servers WHERE server_id=?", (server_id,)
                    ).fetchone()
                if row is None:
                    self._record_server(manifest, enabled=bool(manifest.get("enabled", True)),
                                        health="unknown")
                if not manifest.get("enabled", True):
                    self._audit("mcp.server.skipped", server_id, "disabled")
                    continue
                if not self._is_enabled(server_id):
                    continue
                result = self.connect(manifest)
                if not result.get("connected"):
                    continue
                if result["tools"]:
                    published.extend(self.publish(manifest, result["tools"], loop))
        if published:
            log.info("Capability registry published %d MCP tools", len(published))
        return published

    # ── tools ─────────────────────────────────────────────────────────────
    def record_loop_tools(self, loop: Any) -> int:
        """Snapshot the loop's native capability contract into the registry."""
        schemas = dict(getattr(loop, "_schemas", {}) or {})
        metadata = dict(getattr(loop, "_tool_metadata", {}) or {})
        count = 0
        for name, schema in schemas.items():
            entry = dict(metadata.get(name) or {})
            self._record_tool(
                name, str(entry.get("provider") or "niblit.core"),
                {**entry, "provider_type": entry.get("provider_type") or "native"},
                _hash((schema.get("function") or {}).get("parameters") or {}),
            )
            count += 1
        self._audit("tools.snapshot", "core", "ok", json.dumps({"count": count}))
        return count

    def tools(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM tool_records ORDER BY provider, tool_id"
            ).fetchall()
        return [{
            "tool_id": row["tool_id"], "provider": row["provider"],
            "provider_type": row["provider_type"], "version": row["version"],
            "risk_class": row["risk_class"], "side_effect_level": row["side_effect_level"],
            "requires_authorization": bool(row["requires_authorization"]),
            "permissions": json.loads(row["permissions_json"] or "[]"),
            "allowed_workspaces": json.loads(row["allowed_workspaces_json"] or "[]"),
            "schema_hash": row["schema_hash"],
        } for row in rows]

    # ── skills ────────────────────────────────────────────────────────────
    def sync_skills(self) -> list[dict[str, Any]]:
        """Merge discovered SKILL.md packs with their optional manifest.json."""
        from modules.agent_skill_registry import get_skill_registry

        records: list[dict[str, Any]] = []
        for item in get_skill_registry().discover(refresh=True):
            skill_path = Path(item["path"])
            manifest: dict[str, Any] = {}
            manifest_file = skill_path.parent / "manifest.json"
            if manifest_file.is_file():
                try:
                    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    manifest = {}
            try:
                content = skill_path.read_text(encoding="utf-8")
            except OSError:
                content = ""
            skill_id = str(manifest.get("skill_id")
                           or f"niblit.skill.{skill_path.parent.name.replace('-', '_')}")
            record = {
                "skill_id": skill_id,
                "name": item["name"],
                "version": str(manifest.get("version") or "unversioned"),
                "description": item["description"],
                "trust_state": str(manifest.get("trust_state") or
                                   ("first_party" if item.get("source") == "built-in" else "unreviewed")),
                "enabled": bool(manifest.get("enabled", True)),
                "required_capabilities": list(manifest.get("required_capabilities") or []),
                "allowed_workspaces": list(manifest.get("allowed_workspaces") or []),
                "constraints": list(manifest.get("constraints") or []),
                "success_criteria": list(manifest.get("success_criteria") or []),
                "path": str(skill_path),
                "integrity_hash": _hash(content),
            }
            records.append(record)
            with self._connect() as connection:
                connection.execute(
                    "INSERT OR REPLACE INTO skill_records(skill_id, name, version, description,"
                    " trust_state, enabled, required_capabilities_json, allowed_workspaces_json,"
                    " constraints_json, success_criteria_json, path, integrity_hash, updated_at)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (record["skill_id"], record["name"], record["version"], record["description"],
                     record["trust_state"], 1 if record["enabled"] else 0,
                     json.dumps(record["required_capabilities"]),
                     json.dumps(record["allowed_workspaces"]),
                     json.dumps(record["constraints"]),
                     json.dumps(record["success_criteria"]),
                     record["path"], record["integrity_hash"], _now()),
                )
        return records

    def skills(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM skill_records ORDER BY name").fetchall()
        return [{
            "skill_id": row["skill_id"], "name": row["name"], "version": row["version"],
            "description": row["description"], "trust_state": row["trust_state"],
            "enabled": bool(row["enabled"]),
            "required_capabilities": json.loads(row["required_capabilities_json"] or "[]"),
            "allowed_workspaces": json.loads(row["allowed_workspaces_json"] or "[]"),
            "constraints": json.loads(row["constraints_json"] or "[]"),
            "success_criteria": json.loads(row["success_criteria_json"] or "[]"),
            "path": row["path"],
        } for row in rows]

    # ── servers / snapshot ────────────────────────────────────────────────
    def servers(self) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM mcp_servers ORDER BY server_id").fetchall()
            tool_rows = connection.execute(
                "SELECT server_id, remote_name, public_name, risk_class, requires_authorization"
                " FROM mcp_tools ORDER BY server_id, remote_name").fetchall()
        grouped: dict[str, list[dict[str, Any]]] = {}
        for row in tool_rows:
            grouped.setdefault(row["server_id"], []).append({
                "remote_name": row["remote_name"], "public_name": row["public_name"],
                "risk_class": row["risk_class"],
                "requires_authorization": bool(row["requires_authorization"]),
            })
        return [{
            "server_id": row["server_id"], "display_name": row["display_name"],
            "transport": row["transport"], "protocol_version": row["protocol_version"],
            "trust_level": row["trust_level"], "execution_profile": row["execution_profile"],
            "enabled": bool(row["enabled"]), "health": row["health"],
            "last_error": row["last_error"], "last_checked": _iso(row["last_checked"]),
            "connected_at": _iso(row["connected_at"]), "manifest_hash": row["manifest_hash"],
            "version": row["version"], "tools": grouped.get(row["server_id"], []),
        } for row in rows]

    def resolve(self, *, workspace_id: str, allowed_names: Iterable[str],
                actor_id: str = "user.session") -> dict[str, Any]:
        """Deterministic approved capability set for one workspace/actor.

        Registry presence never implies permission: a tool is approved only when
        its workspace allow-list includes the caller's workspace and its server
        (for MCP tools) is enabled and healthy.
        """
        allowed = set(allowed_names)
        approved, denied = [], []
        server_health = {item["server_id"]: item for item in self.servers()}
        offered = set(allowed)
        for tool in self.tools():
            name = tool["tool_id"]
            if name not in offered:
                # Registered but no longer exposed by the governed loop (for
                # example a disabled server's tools were unpublished). Report
                # it explicitly rather than silently omitting it.
                if tool["provider_type"] == "mcp":
                    denied.append({**tool, "reason": "not_exposed_by_governed_loop"})
                continue
            workspaces = tool["allowed_workspaces"] or []
            if workspaces and workspace_id not in workspaces:
                denied.append({**tool, "reason": "workspace_not_permitted"})
                continue
            if tool["provider_type"] == "mcp":
                server = server_health.get(tool["provider"])
                if not server or not server["enabled"]:
                    denied.append({**tool, "reason": "server_disabled"})
                    continue
                if server["health"] != "healthy":
                    denied.append({**tool, "reason": "server_unavailable"})
                    continue
            approved.append(tool)
        return {"workspace_id": workspace_id, "actor_id": actor_id,
                "approved": approved, "denied": denied,
                "approved_count": len(approved), "denied_count": len(denied)}

    def snapshot(self) -> dict[str, Any]:
        servers = self.servers()
        tools = self.tools()
        skills = self.skills()
        with self._connect() as connection:
            execution_rows = connection.execute(
                "SELECT * FROM execution_records ORDER BY id DESC LIMIT 25").fetchall()
            audit_rows = connection.execute(
                "SELECT * FROM audit_events ORDER BY id DESC LIMIT 40").fetchall()
        return {
            "contract": CONTRACT,
            "schema_version": SCHEMA_VERSION,
            "generated_at": _iso(_now()),
            "registry_path": str(self._db_path),
            "servers": servers,
            "tools": tools,
            "skills": skills,
            "activity": [{
                "id": row["id"], "tool_id": row["tool_id"], "status": row["status"],
                "duration_ms": row["duration_ms"], "error": row["error"],
                "trace_id": row["trace_id"], "recorded_at": _iso(row["recorded_at"]),
            } for row in execution_rows],
            "audit": [{
                "event": row["event"], "subject": row["subject"], "outcome": row["outcome"],
                "detail": row["detail"], "recorded_at": _iso(row["recorded_at"]),
            } for row in audit_rows],
            "external": self.external_exposure(),
            "counts": {
                "mcp_servers": len(servers),
                "mcp_servers_healthy": sum(1 for s in servers if s["health"] == "healthy"),
                "tools": len(tools),
                "mcp_tools": sum(1 for t in tools if t["provider_type"] == "mcp"),
                "native_tools": sum(1 for t in tools if t["provider_type"] != "mcp"),
                "skills": len(skills),
                "approval_gated_tools": sum(1 for t in tools if t["requires_authorization"]),
                "external_tools": len(self.external_exposure()),
            },
        }


def audit_chat_turn(turn: Any) -> None:
    """Synchronously write one governance audit row for a finished chat turn.

    The INSERT commits to the canonical Core store (``audit_events``) before
    the reply is released. Raises on failure so the caller fails the turn closed.
    """
    if not isinstance(turn, dict):
        raise TypeError("chat audit turn must be a mapping")
    route = turn.get("route") if isinstance(turn.get("route"), dict) else {}
    model = turn.get("model") if isinstance(turn.get("model"), dict) else {}
    request_id = str(turn.get("correlation_id") or turn.get("trace_id") or "")
    outcome = str(turn.get("outcome") or "ok")
    ts = float(turn.get("ts") or _now())
    detail_record = {
        "request_id": request_id,
        "trace_id": str(turn.get("trace_id") or ""),
        "route": str(route.get("route") or ""),
        "model": str(model.get("model_id") or model.get("model") or ""),
        "outcome": outcome,
        "time": _iso(ts),
    }
    work_cycle = turn.get("work_cycle") if isinstance(turn.get("work_cycle"), dict) else {}
    if work_cycle:
        detail_record["work_cycle"] = {
            key: work_cycle.get(key) for key in
            ("cycle_id", "cycle_ids", "request_id", "task_id", "task_status",
             "cycles_run", "status", "steps_used", "stop_reason",
             "last_stop_reason", "summary", "next_step")
            if work_cycle.get(key) is not None
        }
    tool_events = turn.get("tool_events") if isinstance(turn.get("tool_events"), list) else []
    if tool_events:
        detail_record["tool_calls"] = [
            {key: event.get(key) for key in
             ("tool", "status", "duration_ms", "result_chars", "error")
             if event.get(key) is not None}
            for event in tool_events[:8] if isinstance(event, dict)
        ]
    assembler = turn.get("assembler") if isinstance(turn.get("assembler"), dict) else {}
    budget = assembler.get("budget_report") if isinstance(assembler.get("budget_report"), dict) else {}
    if isinstance(budget.get("tool_budget"), dict):
        detail_record["tool_budget"] = budget["tool_budget"]
    detail = json.dumps(detail_record, sort_keys=True, separators=(",", ":"), default=str)
    get_capability_registry().record_audit(
        "core.chat.turn", request_id, outcome, detail, recorded_at=ts)


_registry: CapabilityRegistry | None = None
_registry_lock = threading.RLock()


def get_capability_registry() -> CapabilityRegistry:
    global _registry
    with _registry_lock:
        if _registry is None:
            _registry = CapabilityRegistry()
        return _registry


def reset_capability_registry() -> None:
    """Test hook: drop the process-level registry."""
    global _registry
    with _registry_lock:
        _registry = None


__all__ = ["CONTRACT", "CapabilityRegistry", "audit_chat_turn", "get_capability_registry",
           "reset_capability_registry", "registry_path"]
