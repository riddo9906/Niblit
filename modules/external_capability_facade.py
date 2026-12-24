"""R27: the single capability facade behind both external transports.

MCP and REST are adapters. Both resolve the same canonical capability record,
apply the same policy and dispatch through Core's one governed command path
(``modules.core_tool_runtime.execute_governed_command``). There is no second
executor, registry or permission store here.

Order of decisions for every call (each failure is a distinct, stable code):

1. the tool is declared in ``config/external_exposure.json``;
2. the caller's role is permitted;
3. the caller's verified scopes include the tool's scope;
4. the requested workspace is one the caller may use *and* the tool declares;
5. the governed capability is registered and available right now;
6. (inside Core) the argument schema, permission check and approval gate;
7. mutation calls are idempotent per ``(principal, Idempotency-Key)``: the key is
   claimed atomically *before* dispatch, so a concurrent duplicate is refused
   rather than executed twice.

Identity always comes from a verified :class:`modules.external_identity.Principal`.
Nothing in a request body or tool argument can set an actor, role, approval or
workspace the credential did not grant.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

from modules.data_paths import data_directory

log = logging.getLogger("Niblit.ExternalFacade")

CONTRACT = "niblit.external-facade/1"
EXPOSURE_PATH = Path(__file__).resolve().parents[1] / "config" / "external_exposure.json"

#: The one role that may approve, authorise or run another principal's task.
OPERATOR_ROLE = "niblit.operator"

#: Tools whose result is quantitative evidence with no execution authority.
EVIDENCE_ONLY_TOOLS = {"niblit_analyse_market"}

READ_ONLY_LEVEL = "read_only"

#: Desktop mutation tools whose handler enforces a Core digest-bound approval.
#: The Buffy beta-testing profile may request these without niblit.approve;
#: no mutation runs until the human operator approves the exact request.
BUFFY_HANDLER_APPROVAL_TOOLS = frozenset({
    "desktop_write_file", "desktop_edit_file",
    "desktop_create_directory", "desktop_delete_file",
    "desktop_restore_backup", "desktop_apply_changes",
    "desktop_move_file", "desktop_copy_file",
})

#: Shared-workspace edit tools whose handler enforces a Core digest-bound
#: one-time operator approval. Any principal permitted by the tool's role and
#: scope gate may request approval; no edit runs before the human operator
#: approves the exact request.
HANDLER_APPROVAL_TOOLS = frozenset({"niblit_shared_edit", "niblit_memory_remember"})

#: Human-readable text for the two policy refusals a record can produce.
_DENIAL_MESSAGES = {
    "role_not_permitted": "role {role!r} may not call {tool}",
    "scope_not_granted": "the credential lacks a scope required by {tool}",
}


RECONCILE_TTL_ENV = "NIBLIT_EXTERNAL_RECONCILE_TTL"
DEFAULT_RECONCILE_TTL = 10.0

#: How long a request may wait for Core's in-flight external warm-up before
#: the request reports that the surface is still warming. The wait happens
#: before the tool's own execution timeout starts, so warm-up time can never
#: be misreported as capability_timeout.
WARMUP_WAIT_ENV = "NIBLIT_EXTERNAL_WARMUP_WAIT_SECONDS"
DEFAULT_WARMUP_WAIT = 150.0

#: How long an unfinished idempotency claim may stand before a later request may
#: take it over. Only matters after a crash mid-dispatch: a live dispatch finishes
#: (or is reported as a timeout) well inside this window.
IDEMPOTENCY_CLAIM_TTL_ENV = "NIBLIT_EXTERNAL_IDEMPOTENCY_CLAIM_TTL"
DEFAULT_IDEMPOTENCY_CLAIM_TTL = 900.0



def _now() -> float:
    return time.time()


def idempotency_claim_ttl_seconds() -> float:
    """How long an unfinished idempotency claim blocks (and then may be taken over)."""
    raw = (os.environ.get(IDEMPOTENCY_CLAIM_TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_IDEMPOTENCY_CLAIM_TTL
    try:
        return max(1.0, float(raw))
    except ValueError:
        return DEFAULT_IDEMPOTENCY_CLAIM_TTL


def reconcile_ttl_seconds() -> float:
    """How long the live governed view may be reused (``0`` disables caching)."""
    raw = (os.environ.get(RECONCILE_TTL_ENV) or "").strip()
    if not raw:
        return DEFAULT_RECONCILE_TTL
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_RECONCILE_TTL


def warmup_wait_seconds() -> float:
    """Maximum wait for an in-flight startup warm-up before answering."""
    raw = (os.environ.get(WARMUP_WAIT_ENV) or "").strip()
    if not raw:
        return DEFAULT_WARMUP_WAIT
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_WARMUP_WAIT


def data_directory() -> Path:
    configured = (os.environ.get("NIBLIT_DATA_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "data"


def _default_db_path() -> Path:
    return data_directory() / "external_integration.sqlite3"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def _hash(value: Any) -> str:
    return hashlib.sha256(_dump(value).encode("utf-8")).hexdigest()


class FacadeError(Exception):
    """A refusal raised before dispatch, with a stable reason code."""

    def __init__(self, code: str, *, status: int = 403, detail: str = "",
                 capability_id: str | None = None, tool_name: str | None = None) -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail
        self.capability_id = capability_id
        self.tool_name = tool_name


def load_exposure(path: Path | None = None) -> list[dict[str, Any]]:
    """Read the declared external surface. Malformed policy is an error, not a default."""
    source = Path(path or EXPOSURE_PATH)
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise FacadeError("exposure_policy_unreadable", status=503,
                          detail=f"{source.name} is not readable JSON") from exc
    tools = payload.get("tools") if isinstance(payload, dict) else None
    if not isinstance(tools, list) or not tools:
        raise FacadeError("exposure_policy_empty", status=503,
                          detail="the exposure policy declares no tools")
    seen: set[str] = set()
    cleaned: list[dict[str, Any]] = []
    for entry in tools:
        if not isinstance(entry, dict):
            raise FacadeError("exposure_policy_invalid", status=503,
                              detail="an exposure entry is not an object")
        name = str(entry.get("tool_name") or "").strip()
        capability = str(entry.get("capability_id") or "").strip()
        if not name or not capability:
            raise FacadeError("exposure_policy_invalid", status=503,
                              detail="an exposure entry lacks tool_name/capability_id")
        if name in seen:
            raise FacadeError("exposure_policy_invalid", status=503,
                              detail=f"duplicate external tool {name}")
        seen.add(name)
        cleaned.append({
            "tool_name": name,
            "capability_id": capability,
            "version": str(entry.get("version") or "1.0.0"),
            "executor": str(entry.get("executor") or "governed"),
            "governed_command": str(entry.get("governed_command") or ""),
            "description": str(entry.get("description") or capability),
            "risk_class": str(entry.get("risk_class") or "high"),
            "side_effect_level": str(entry.get("side_effect_level") or "unknown"),
            "requires_authorization": bool(entry.get("requires_authorization")),
            "approval": str(entry.get("approval") or "none"),
            "scopes": [str(scope) for scope in (entry.get("scopes") or [])],
            "roles": [str(role) for role in (entry.get("roles") or [])],
            "denied_principals": [str(item) for item in (entry.get("denied_principals") or []) if item],
            "workspaces": [str(item) for item in (entry.get("workspaces") or [])],
            "timeout_seconds": int(entry.get("timeout_seconds") or 30),
            # What one call costs against a principal's daily quota. Expensive
            # capabilities (a research cycle, a market analysis) weigh more than a
            # status read, so the quota reflects work rather than call count.
            "quota_weight": max(1, int(entry.get("quota_weight") or 1)),
            "keywords": [str(item) for item in (entry.get("keywords") or [])],
        })
    return cleaned


def _core_principal_context(principal: Any) -> dict[str, Any]:
    """Copy only fields from the verified external Principal object."""
    if callable(getattr(principal, "as_dict", None)):
        value = dict(principal.as_dict())
    else:
        value = {
            "principal_id": getattr(principal, "principal_id", ""),
            "role": getattr(principal, "role", ""),
            "client_id": getattr(principal, "client_id", ""),
            "scopes": list(getattr(principal, "scopes", ()) or ()),
            "workspaces": list(getattr(principal, "workspaces", ()) or ()),
        }
    value["auth_method"] = "external_identity"
    return value


class CapabilityFacade:
    """Policy + dispatch shared by the REST router and the MCP gateway."""

    def __init__(self, *, core_getter: Callable[[], Any] | None = None,
                 exposure_path: Path | None = None,
                 db_path: Path | None = None,
                 dispatch: Callable[..., dict[str, Any]] | None = None,
                 commands: Callable[[], dict[str, dict[str, Any]]] | None = None,
                 task_engine: Any | None = None) -> None:
        # Execution may lazily construct Core (the external surface is allowed
        # to be the first thing a process serves). Reads may not: discovery and
        # health are how a caller asks whether the runtime is up, so they must
        # observe the bound Core only.
        self._core_getter = core_getter or _default_core
        self._read_core_getter = core_getter or _bound_core
        self._exposure_path = exposure_path
        self._db_path = Path(db_path or _default_db_path())
        self._dispatch = dispatch
        self._commands_provider = commands
        self._task_engine = task_engine
        self._lock = threading.RLock()
        self._exposure_synced_at = 0.0
        # Live governed state is expensive to compute (it walks every governed
        # command and asks each subsystem whether it is available). External
        # discovery endpoints read it on every call, so the result is memoised
        # for a short TTL; executability is re-derived at most one TTL later.
        self._live_cache: dict[str, Any] = {"at": 0.0, "keys": (), "commands": {}}
        self._live_refreshing = False
        self._warmup: dict[str, Any] | None = None
        # Held for the full warm-up (Core + governed loop + reconciled view).
        # Re-entrant so the warm-up thread can build its own live view, while
        # every other reader waits for one complete warm-up instead of starting
        # a duplicate build or observing a half-built surface.
        self._prepare_lock = threading.RLock()
        self._warmup_thread_id: int | None = None
        self._init_db()

    # ── persistence ──────────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(str(self._db_path), timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    def _init_db(self) -> None:
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS external_idempotency(
                    principal_id TEXT NOT NULL, idempotency_key TEXT NOT NULL,
                    request_hash TEXT NOT NULL, response TEXT NOT NULL,
                    created REAL NOT NULL, PRIMARY KEY(principal_id, idempotency_key));
                CREATE TABLE IF NOT EXISTS external_task_owners(
                    task_id TEXT PRIMARY KEY, principal_id TEXT NOT NULL,
                    created REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS external_audit(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
                    request_id TEXT, trace_id TEXT, principal_id TEXT, client_id TEXT,
                    role TEXT, workspace_id TEXT, capability_id TEXT, tool_name TEXT,
                    authorization_outcome TEXT, execution_outcome TEXT,
                    reason_code TEXT, duration_ms REAL, approval_id TEXT);
            """)

    def _audit(self, *, request_id: str, trace_id: str | None, principal: Any,
               workspace_id: str, capability_id: str, tool_name: str,
               authorization: str, execution: str, reason_code: str | None = None,
               duration_ms: float | None = None, approval_id: str | None = None) -> bool:
        """Write the external call record into Core's capability registry.

        The registry is the existing audit owner, so the record appears beside
        every other governed execution instead of in a parallel log.
        """
        recorded = False
        mirrored = False
        try:
            from modules.capability_registry import get_capability_registry

            registry = get_capability_registry()
            registry.record_execution(
                tool_id=f"external.{capability_id}", status=execution,
                trace_id=trace_id, workspace_id=workspace_id,
                actor_id=getattr(principal, "principal_id", None),
                duration_ms=duration_ms,
                error=reason_code)
            registry.record_audit(
                "external.invoke", f"{getattr(principal, 'client_id', '')}:{capability_id}",
                authorization if authorization != "allowed" else execution,
                _dump({"request_id": request_id, "tool": tool_name,
                       "workspace_id": workspace_id, "role": getattr(principal, "role", None),
                       "reason_code": reason_code, "approval_id": approval_id,
                       "trace_id": trace_id}))
            recorded = True
        except Exception as exc:  # an audit outage must be visible, not fatal
            log.warning("External audit write failed: %s", type(exc).__name__)
        try:
            with self._connect() as db:
                db.execute(
                    "INSERT INTO external_audit(at,request_id,trace_id,principal_id,client_id,"
                    " role,workspace_id,capability_id,tool_name,authorization_outcome,"
                    " execution_outcome,reason_code,duration_ms,approval_id)"
                    " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (_now(), request_id, trace_id, getattr(principal, "principal_id", None),
                     getattr(principal, "client_id", None), getattr(principal, "role", None),
                     workspace_id, capability_id, tool_name, authorization, execution,
                     reason_code, duration_ms, approval_id))
                mirrored = True
        except Exception as exc:
            log.warning("External audit mirror failed: %s", type(exc).__name__)
        return recorded or mirrored

    # ── governed state ───────────────────────────────────────────────────
    def _warmup_running(self) -> bool:
        with self._lock:
            return bool(self._warmup and self._warmup.get("state") == "running")

    def _live_commands(self) -> dict[str, dict[str, Any]]:
        if self._commands_provider is not None:
            try:
                return dict(self._commands_provider() or {})
            except Exception as exc:
                log.warning("Command provider failed: %s", type(exc).__name__)
                return {}
        try:
            from modules.core_tool_runtime import (COMMAND_PERMISSION_ACTIONS,
                                                   GOVERNED_COMMAND_METADATA,
                                                   get_existing_governed_tool_loop,
                                                   get_governed_tool_loop)

            # A read that arrives while startup warm-up is building must not
            # block the health endpoint or start a second build. The warm-up
            # thread itself is allowed through to build its reconciled view.
            with self._lock:
                warm_thread = self._warmup_thread_id
                warm_running = bool(self._warmup and self._warmup.get("state") == "running")
                cached_commands = dict(self._live_cache.get("commands") or {})
            if warm_running and threading.get_ident() != warm_thread:
                return cached_commands

            loop = get_existing_governed_tool_loop()
            if loop is None:
                # Same authority the Command surface uses: construct the one
                # governed loop rather than reporting every capability missing
                # on a process that has not served a command yet. The prepare
                # lock makes concurrent cold readers single-flight.
                with self._prepare_lock:
                    loop = get_existing_governed_tool_loop()
                    if loop is None:
                        loop = get_governed_tool_loop(self._core_getter)
            if loop is None:
                return {}
            names = tuple(loop.allowed_tool_names())
            ttl = reconcile_ttl_seconds()
            with self._lock:
                cached = self._live_cache
                same = cached["keys"] == names
                age = _now() - cached["at"]
                commands = cached["commands"]
            if same and ttl > 0:
                if age < ttl:
                    return dict(commands)
                # Stale but present: answer from cache and refresh off the request
                # path, so an external read never blocks on rebuilding the view.
                self._refresh_async(names)
                return dict(commands)
            return self._build_live(names)
        except Exception as exc:
            log.warning("Live governed state unavailable: %s", type(exc).__name__)
            return {}

    def _refresh_async(self, names: tuple[str, ...]) -> None:
        """Single-flight background rebuild of the live governed view."""
        with self._lock:
            if self._live_refreshing:
                return
            self._live_refreshing = True

        def _run() -> None:
            try:
                self._build_live(names)
            except Exception as exc:
                log.warning("Live governed refresh failed: %s", type(exc).__name__)
            finally:
                with self._lock:
                    self._live_refreshing = False

        threading.Thread(target=_run, name="niblit-live-refresh", daemon=True).start()

    def _build_live(self, names: tuple[str, ...]) -> dict[str, dict[str, Any]]:
        """Derive executability for every governed command (the expensive path)."""
        from modules.core_tool_runtime import (COMMAND_PERMISSION_ACTIONS,
                                               GOVERNED_COMMAND_METADATA,
                                               get_existing_governed_tool_loop)

        loop = get_existing_governed_tool_loop()
        if loop is None:
            return {}
        schemas = dict(getattr(loop, "_schemas", {}) or {})
        metadata = dict(GOVERNED_COMMAND_METADATA or {})
        core = self._core()
        commands: dict[str, dict[str, Any]] = {}
        for name in names:
            entry = dict(metadata.get(name) or {})
            try:
                available = bool(entry.get("availability", lambda _c: False)(core))
            except Exception:
                available = False
            commands[name] = {
                "state": ("EXECUTABLE" if available and not entry.get("requires_authorization")
                          else "REQUIRES_AUTHORIZATION" if available
                          else "UNAVAILABLE"),
                "available": available,
                "risk_class": entry.get("risk_class"),
                "side_effect_level": entry.get("side_effect_level"),
                "requires_authorization": bool(entry.get("requires_authorization")),
                "allowed_workspaces": list(entry.get("allowed_workspaces") or []),
                "permission_action": COMMAND_PERMISSION_ACTIONS.get(name),
                "parameters": ((schemas.get(name) or {}).get("function") or {}).get("parameters"),
            }
        with self._lock:
            self._live_cache = {"at": _now(), "keys": names, "commands": commands}
        return commands

    def _core(self) -> Any:
        """The already-bound Core for read paths; never constructs one."""
        try:
            return self._read_core_getter()
        except Exception:
            return None

    def core_bound(self) -> bool:
        """Whether Core is bound in this process (not a health claim about it)."""
        return self._core() is not None

    def invalidate(self) -> None:
        """Drop the memoised governed view (next read re-derives it)."""
        with self._lock:
            self._live_cache = {"at": 0.0, "keys": (), "commands": {}}
            self._live_refreshing = False

    def warmup(self) -> dict[str, Any]:
        """Build Core, the governed loop and the reconciled view once.

        Called from a background thread at Core startup so the first external
        request does not pay for constructing the governed tool loop. The
        prepare lock makes this single-flight: concurrent callers wait for the
        one build and receive its recorded result. Every stage is timed and
        reported; a failure is recorded, never raised.
        """
        with self._prepare_lock:
            with self._lock:
                existing = dict(self._warmup) if self._warmup else None
            if existing is not None and existing.get("state") != "running":
                return existing

            started = time.perf_counter()
            stages: dict[str, Any] = {}
            state = "ready"
            with self._lock:
                self._warmup_thread_id = threading.get_ident()
                self._warmup = {"state": "running", "stages": stages,
                                "at": _now(), "started_at": _now(), "total_ms": None}
            try:
                step = time.perf_counter()
                # Start-up is the one place that deliberately builds Core ahead of
                # the first request, so it uses the constructing getter explicitly.
                self._core_getter()
                stages["core_ms"] = round((time.perf_counter() - step) * 1000, 1)

                step = time.perf_counter()
                from modules.core_tool_runtime import get_governed_tool_loop

                get_governed_tool_loop(self._core_getter)
                stages["governed_loop_ms"] = round((time.perf_counter() - step) * 1000, 1)

                step = time.perf_counter()
                self.invalidate()
                items = self.reconciled()
                stages["reconciled_ms"] = round((time.perf_counter() - step) * 1000, 1)
                stages["tools"] = len(items)
            except Exception as exc:
                state = "failed"
                stages["error"] = type(exc).__name__
                log.warning("External surface warmup failed: %s", type(exc).__name__)
            info = {"state": state, "stages": stages, "at": _now(),
                    "total_ms": round((time.perf_counter() - started) * 1000, 1)}
            with self._lock:
                self._warmup = info
                self._warmup_thread_id = None
            return dict(info)

    def wait_for_warmup(self, timeout: float | None = None) -> bool:
        """Wait for an in-flight warm-up to finish; True when the surface is free.

        The lock is only held while a warm-up build runs, so this returns at
        once when the facade is idle, ready or failed. It returns False only
        when the configured wait elapses while another thread is still
        building, giving the request a truthful ``capability_warming_up``
        answer instead of a tool-execution timeout.
        """
        wait = warmup_wait_seconds() if timeout is None else max(0.0, float(timeout))
        acquired = self._prepare_lock.acquire(timeout=wait)
        if not acquired:
            return False
        try:
            return True
        finally:
            self._prepare_lock.release()

    def warmup_state(self) -> dict[str, Any]:
        with self._lock:
            info = self._warmup
        return dict(info) if info else {"state": "not_started"}

    def _dispatch_governed(self, *, command: str, arguments: dict[str, Any],
                           workspace_id: str, principal: Any, request_id: str) -> dict[str, Any]:
        from modules.core_tool_runtime import command_scope, execute_governed_command

        # This principal was produced by external_api.authenticate_request and
        # external_identity; do not reconstruct it from tool arguments.
        with command_scope(
            workspace_id=workspace_id, request_id=request_id,
            principal_context=_core_principal_context(principal),
        ):
            if self._dispatch is not None:
                return self._dispatch(
                    command=command, arguments=arguments,
                    workspace_id=workspace_id,
                    actor_id=principal.principal_id, request_id=request_id)
            return execute_governed_command(
                self._core_getter, name=command, arguments=arguments,
                request_id=request_id, workspace_id=workspace_id,
                actor_id=principal.principal_id)

    # ── discovery ────────────────────────────────────────────────────────
    def exposure(self) -> list[dict[str, Any]]:
        return load_exposure(self._exposure_path)

    def tool(self, tool_name: str) -> dict[str, Any] | None:
        return next((item for item in self.exposure()
                     if item["tool_name"] == tool_name), None)

    def capability(self, capability_id: str) -> dict[str, Any] | None:
        return next((item for item in self.exposure()
                     if item["capability_id"] == capability_id), None)

    def reconciled(self) -> list[dict[str, Any]]:
        """Exposure entries joined with live governed state.

        An entry whose governed command is missing or whose declared policy no
        longer matches Core's metadata is reported ``policy_mismatch`` and is
        never advertised as executable.
        """
        commands = self._live_commands()
        items: list[dict[str, Any]] = []
        for entry in self.exposure():
            record = dict(entry)
            record["authority"] = ("evidence_only" if entry["tool_name"] in EVIDENCE_ONLY_TOOLS
                                   else "governed")
            if entry["executor"] == "governed":
                live = commands.get(entry["governed_command"])
                if live is None:
                    record.update({"executable": False, "state": "unavailable",
                                   "unavailable_reason": "governed_command_not_registered"})
                else:
                    mismatches = []
                    if str(live.get("side_effect_level") or "") != entry["side_effect_level"]:
                        mismatches.append("side_effect_level")
                    if bool(live.get("requires_authorization")) != entry["requires_authorization"]:
                        mismatches.append("requires_authorization")
                    if not live.get("available"):
                        record.update({"executable": False, "state": "unavailable",
                                       "unavailable_reason": "capability_unavailable"})
                    elif mismatches:
                        record.update({"executable": False, "state": "policy_mismatch",
                                       "unavailable_reason": "exposure_policy_differs_from_core",
                                       "mismatched_fields": mismatches})
                    else:
                        record.update({"executable": True, "state": "executable"})
                    record["governed_state"] = live.get("state")
                    record["input_schema"] = live.get("parameters")
            else:
                # Core-owned projections (workspace registry, task engine,
                # security posture) are read directly and always available.
                record.update({"executable": True, "state": "executable"})
            items.append(record)
        self._record_exposure(items)
        return items

    def _record_exposure(self, items: list[dict[str, Any]]) -> None:
        """Mirror the export view into Core's capability registry (throttled).

        The registry is the one capability authority, so the Capabilities
        workspace must show the export surface beside the import surface. A
        write failure is logged and never changes an authorization decision.
        """
        now = time.time()
        if now - self._exposure_synced_at < 60:
            return
        self._exposure_synced_at = now
        try:
            from modules.capability_registry import get_capability_registry

            get_capability_registry().sync_external_exposure(items)
        except Exception as exc:
            log.warning("External exposure sync failed: %s", type(exc).__name__)

    def catalog(self, principal: Any) -> dict[str, Any]:
        """Tools this principal may actually use, with their real input schemas."""
        approved, denied = [], []
        for record in self.reconciled():
            reason = self._authorization_reason(principal, record, workspace_id="")
            entry = {
                "tool_name": record["tool_name"],
                "capability_id": record["capability_id"],
                "version": record["version"],
                "description": record["description"],
                "authority": record["authority"],
                "risk_class": record["risk_class"],
                "side_effect_level": record["side_effect_level"],
                "requires_authorization": record["requires_authorization"],
                "approval": record["approval"],
                "quota_weight": record["quota_weight"],
                "executable": record["executable"],
                "state": record["state"],
                "input_schema": record.get("input_schema") or {"type": "object", "properties": {}},
            }
            if reason is None and record["executable"]:
                approved.append(entry)
            else:
                denied.append({**entry, "reason": reason or record.get("unavailable_reason")})
        return {"contract": CONTRACT, "principal_id": principal.principal_id,
                "role": principal.role, "client_id": principal.client_id,
                "approved": approved, "denied": denied,
                "approved_count": len(approved), "denied_count": len(denied)}

    @staticmethod
    def _requires_approval(principal: Any, record: Mapping[str, Any],
                           arguments: Mapping[str, Any] | None = None) -> bool:
        """Operator scope is required for operator-approved capabilities.

        The handler-level approval_id is an additional gate, not a substitute
        for the caller's Core approval authority. Buffy's four desktop
        mutations are the exception: their handler requests and consumes a
        Core one-time approval bound to principal/tool/workspace/action, so
        the call can reach that handler to surface approval_required.
        """
        if (getattr(principal, "principal_id", "") == "buffy.agent"
                and record.get("tool_name") in BUFFY_HANDLER_APPROVAL_TOOLS):
            return False
        if record.get("tool_name") in HANDLER_APPROVAL_TOOLS:
            return False
        return record.get("approval") == "operator" and not principal.has_scope("niblit.approve")

    @staticmethod
    def _authorization_reason(principal: Any, record: Mapping[str, Any],
                              *, workspace_id: str) -> str | None:
        denied_principals = record.get("denied_principals") or []
        if (principal.principal_id in denied_principals
                or any(principal.principal_id == str(item)
                       for item in denied_principals if item)):
            return "role_not_permitted"
        if record.get("roles") and principal.role not in record["roles"]:
            return "role_not_permitted"
        if not principal.has_scope(*record.get("scopes") or []):
            return "scope_not_granted"
        if workspace_id:
            if not principal.may_use_workspace(workspace_id):
                return "workspace_not_permitted"
            if record.get("workspaces") and workspace_id not in record["workspaces"]:
                return "workspace_not_permitted"
        return None

    # ── invocation ───────────────────────────────────────────────────────
    def invoke(self, principal: Any, *, tool_name: str = "", capability_id: str = "",
               arguments: Mapping[str, Any] | None = None, workspace_id: str = "",
               request_id: str = "", idempotency_key: str = "",
               approval_id: str | None = None,
               client_profile_id: str | None = None) -> dict[str, Any]:
        from modules import telemetry

        request_id = (request_id or uuid.uuid4().hex).strip()[:128]
        arguments = dict(arguments or {})
        argument_approval_id = arguments.get("approval_id")
        effective_approval_id = str(approval_id or argument_approval_id or "").strip() or None
        started = time.perf_counter()

        def envelope(**fields: Any) -> dict[str, Any]:
            payload = {
                "ok": bool(fields.pop("ok", False)),
                "status": fields.pop("status", "error"),
                "request_id": request_id,
                "principal_id": principal.principal_id,
                "client_id": principal.client_id,
                "workspace_id": workspace_id,
                "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                "capability_id": capability_id,
                "tool_name": tool_name,
                "audit_recorded": False,
            }
            payload.update(fields)
            return payload

        record = self.tool(tool_name) if tool_name else self.capability(capability_id)
        if record is None:
            trace_id = telemetry.current_trace_id()
            audit_recorded = self._audit(
                request_id=request_id, trace_id=trace_id, principal=principal,
                workspace_id=workspace_id, capability_id=capability_id or "unknown",
                tool_name=tool_name or capability_id or "unknown",
                authorization="denied", execution="denied", reason_code="unknown_tool")
            return envelope(status="denied", reason_code="unknown_tool",
                            error="no such external tool or capability is exposed",
                            trace_id=trace_id, audit_recorded=audit_recorded)
        capability_id, tool_name = record["capability_id"], record["tool_name"]

        def deny(reason: str, message: str, *, status: str = "denied") -> dict[str, Any]:
            # Every refusal is audited, including one rejected before dispatch.
            trace_id = telemetry.current_trace_id()
            audit_recorded = self._audit(
                request_id=request_id, trace_id=trace_id, principal=principal,
                workspace_id=workspace_id or (record.get("workspaces") or [""])[0],
                capability_id=capability_id, tool_name=tool_name,
                authorization="denied", execution=status,
                reason_code=reason, approval_id=effective_approval_id)
            return envelope(status=status, reason_code=reason, error=message,
                            trace_id=trace_id, audit_recorded=audit_recorded)

        if client_profile_id:
            try:
                from modules.mcp_profile_policy import get_profile
                profile = get_profile(client_profile_id)
                expected_principals = set(profile.get("expected_principal_ids") or [])
                if expected_principals and principal.principal_id not in expected_principals:
                    return deny("role_not_permitted",
                                "authenticated principal is not assigned to this MCP client profile")
                allowed_tools = set(profile.get("tool_allowlist") or [])
                if allowed_tools and record["tool_name"] not in allowed_tools:
                    return deny("role_not_permitted",
                                "tool is not published by the assigned MCP client profile")
            except Exception:
                return deny("client_profile_invalid",
                            "the MCP client profile is unknown, disabled or invalid")

        # Role and scope first: a tool this principal can never hold is refused
        # regardless of which workspace the request names.
        reason = self._authorization_reason(principal, record, workspace_id="")
        if reason is not None:
            return deny(reason, _DENIAL_MESSAGES[reason].format(role=principal.role,
                                                                tool=tool_name))
        if self._requires_approval(principal, record, arguments):
            # The tool's approval_id is an additional single-use gate; it does
            # not grant the caller operator approval authority.
            return deny("approval_required",
                        f"{tool_name} requires the human operator's approval authority; "
                        "this principal cannot self-approve",
                        status="approval_required")

        # Work out the workspace: the caller may narrow, never widen.
        declared = record.get("workspaces") or []
        requested_workspace = (workspace_id or "").strip()
        if requested_workspace:
            chosen = requested_workspace
        else:
            chosen = next((item for item in declared
                           if principal.may_use_workspace(item)),
                          declared[0] if declared else "")
        if chosen and (not principal.may_use_workspace(chosen)
                       or (declared and chosen not in declared)):
            return deny("workspace_not_permitted",
                        f"principal may not use workspace {chosen!r} for {tool_name}")
        workspace_id = chosen

        # Never start authorization against a half-built surface. The warm-up
        # wait is bounded and separate from the tool execution timeout.
        if not self.wait_for_warmup():
            code = "capability_warming_up"
            trace_id = telemetry.current_trace_id()
            audit_recorded = self._audit(
                request_id=request_id, trace_id=trace_id, principal=principal,
                workspace_id=workspace_id, capability_id=capability_id,
                tool_name=tool_name, authorization="denied", execution="unavailable",
                reason_code=code, approval_id=effective_approval_id)
            return envelope(status="unavailable", reason_code=code,
                            error=f"{tool_name} is still warming up; retry shortly",
                            trace_id=trace_id, audit_recorded=audit_recorded)

        # Desktop arguments are rebound to the workspace that Core just
        # authorized. A body field can narrow selection but cannot select a
        # different workspace after the facade's principal check.
        if tool_name in {"desktop_list_dir", "desktop_read_file",
                         "desktop_search_content", "desktop_read_multiple_files",
                         "desktop_file_metadata",
                         "desktop_write_file", "desktop_edit_file",
                         "desktop_create_directory", "desktop_delete_file",
                         "desktop_restore_backup", "desktop_apply_changes",
                         "desktop_move_file", "desktop_copy_file",
                         "desktop_run_bounded_command"}:
            requested_argument_workspace = str(arguments.get("workspace_id") or "").strip()
            if requested_argument_workspace and requested_argument_workspace != workspace_id:
                return deny("workspace_not_permitted",
                            "desktop workspace argument differs from the Core-authorized workspace")
            arguments["workspace_id"] = workspace_id
            if tool_name == "desktop_run_bounded_command":
                try:
                    from modules.workspace_selection import (
                        command_profile_allowed, load_workspace_settings,
                    )
                    workspace_policy = load_workspace_settings()
                    command_id = str(arguments.get("command_id") or "")
                    if not command_profile_allowed(
                        workspace_policy, principal.role, workspace_id, command_id):
                        return deny("command_profile_not_permitted",
                                    "this role/workspace combination may not run that command profile")
                except Exception:
                    return deny("workspace_policy_unavailable",
                                "Core could not validate the workspace command policy", status="unavailable")

        live = self.reconciled_by_name(tool_name)
        if live is None or not live.get("executable"):
            code = (live or {}).get("unavailable_reason") or "capability_unavailable"
            trace_id = telemetry.current_trace_id()
            audit_recorded = self._audit(
                request_id=request_id, trace_id=trace_id, principal=principal,
                workspace_id=workspace_id, capability_id=capability_id,
                tool_name=tool_name, authorization="denied", execution="unavailable",
                reason_code=code, approval_id=effective_approval_id)
            return envelope(status="unavailable", reason_code=code,
                            error=f"{tool_name} is not executable right now",
                            trace_id=trace_id, audit_recorded=audit_recorded)

        mutation = record["side_effect_level"] != READ_ONLY_LEVEL
        claim: float | None = None
        if mutation and idempotency_key:
            # Claim the key before dispatch. The claim is a committed row, so a
            # concurrent request with the same key sees it and is refused instead
            # of running the mutation a second time.
            decision = self._idempotency_claim(principal, idempotency_key, arguments)
            outcome = decision["outcome"]
            if outcome == "replay":
                trace_id = telemetry.current_trace_id()
                audit_recorded = self._audit(
                    request_id=request_id, trace_id=trace_id, principal=principal,
                    workspace_id=workspace_id, capability_id=capability_id,
                    tool_name=tool_name, authorization="allowed", execution="replay")
                return {**decision["response"], "idempotent_replay": True,
                        "trace_id": trace_id, "audit_recorded": audit_recorded}
            if outcome in {"conflict", "in_flight"}:
                reason = ("idempotency_conflict" if outcome == "conflict"
                          else "idempotency_in_progress")
                trace_id = telemetry.current_trace_id()
                audit_recorded = self._audit(
                    request_id=request_id, trace_id=trace_id, principal=principal,
                    workspace_id=workspace_id, capability_id=capability_id,
                    tool_name=tool_name, authorization="denied", execution="conflict",
                    reason_code=reason)
                message = ("this Idempotency-Key was used with different contents"
                           if outcome == "conflict" else
                           "another request with this Idempotency-Key is still executing; "
                           "retry after it completes to read its recorded response")
                return envelope(status="conflict", reason_code=reason, error=message,
                                trace_id=trace_id, audit_recorded=audit_recorded)
            claim = decision["claimed_at"]

        with telemetry.span("external.capability.invoke",
                            **{"niblit.capability_id": capability_id,
                               "niblit.tool_name": tool_name,
                               "niblit.principal_id": principal.principal_id,
                               "niblit.workspace_id": workspace_id,
                               "niblit.request_id": request_id}) as span:
            trace_id = telemetry.current_trace_id()
            try:
                outcome = self._execute(record, arguments, workspace_id, principal,
                                        request_id, effective_approval_id)
            except Exception as exc:  # never a fabricated success
                duration = round((time.perf_counter() - started) * 1000, 1)
                if claim is not None:
                    # Nothing was recorded for this key, so release the claim and
                    # let a retry attempt the mutation again.
                    self._idempotency_release(principal, idempotency_key, claim)
                self._audit(request_id=request_id, trace_id=trace_id, principal=principal,
                            workspace_id=workspace_id, capability_id=capability_id,
                            tool_name=tool_name, authorization="allowed",
                            execution="error", reason_code=type(exc).__name__,
                            duration_ms=duration, approval_id=effective_approval_id)
                # Exception messages can contain request fragments or credentials;
                # expose only the class name and keep the detailed exception local.
                return envelope(status="error", error=type(exc).__name__,
                                reason_code="execution_failed", trace_id=trace_id)

        status = str(outcome.get("status") or "error")
        result = outcome.get("result")
        reason_code = None
        approval_request: dict[str, Any] = {}
        handler_result_code = (str(result.get("reason_code") or "")
                               if isinstance(result, dict) else "")
        handler_approval = (isinstance(result, dict)
                            and handler_result_code == "approval_required"
                            and result.get("status") == "approval_required")
        # A handler-enforced approval refusal is a structured decision, not an
        # execution failure. Keep the exact approval reason code and the
        # approval binding so the REST problem and MCP ToolError stay clean.
        handler_denial = (isinstance(result, dict)
                          and result.get("status") == "denied"
                          and handler_result_code.startswith("approval_")
                          and handler_result_code != "approval_required")
        if status == "success":
            mapped, ok = "success", True
        elif handler_approval:
            mapped, ok, reason_code = "approval_required", False, "approval_required"
            approval_request = {key: result.get(key) for key in (
                "approval_id", "action_digest", "approval_expires_at", "target_path",
            ) if result.get(key) is not None}
        elif handler_denial:
            mapped, ok, reason_code = "denied", False, handler_result_code
            denied_id = result.get("approval_id")
            if denied_id is None and isinstance(arguments, dict):
                denied_id = arguments.get("approval_id")
            if denied_id is None:
                denied_id = effective_approval_id
            if denied_id is not None:
                approval_request["approval_id"] = denied_id
            if result.get("target_path") is not None:
                approval_request["target_path"] = result.get("target_path")
        elif status == "authorization_required":
            mapped, ok, reason_code = "approval_required", False, "authorization_required"
        elif status == "rejected":
            mapped, ok, reason_code = "rejected", False, "schema_rejected"
        elif status == "unavailable":
            mapped, ok, reason_code = "unavailable", False, "capability_unavailable"
        else:
            mapped, ok, reason_code = "error", False, "execution_failed"
        duration = round((time.perf_counter() - started) * 1000, 1)
        recorded = self._audit(
            request_id=request_id, trace_id=trace_id, principal=principal,
            workspace_id=workspace_id, capability_id=capability_id, tool_name=tool_name,
            authorization="allowed", execution=mapped, reason_code=reason_code,
            duration_ms=outcome.get("duration_ms") or duration,
            approval_id=effective_approval_id or approval_request.get("approval_id"))
        payload = envelope(
            ok=ok, status=mapped,
            version=record["version"], authority=("evidence_only"
                                                  if tool_name in EVIDENCE_ONLY_TOOLS
                                                  else "governed"),
            trace_id=trace_id,
            result=result if ok else None,
            error=outcome.get("error") if not ok else None,
            reason_code=reason_code,
            audit_recorded=recorded,
            **approval_request,
            governance={
                "schema_validated": True,
                "executor": "core_tool_runtime.execute_governed_command",
                "governed_command": record.get("governed_command"),
                "permission_action": (live or {}).get("permission_action"),
                "approval_required": bool((live or {}).get("requires_authorization")),
                "dispatch_path": "identical to the LLM tool loop",
            })
        if claim is not None:
            self._idempotency_complete(principal, idempotency_key, claim, payload)
        return payload

    def reconciled_by_name(self, tool_name: str) -> dict[str, Any] | None:
        return next((item for item in self.reconciled()
                     if item["tool_name"] == tool_name), None)

    def _execute(self, record: Mapping[str, Any], arguments: dict[str, Any],
                 workspace_id: str, principal: Any, request_id: str,
                 approval_id: str | None) -> dict[str, Any]:
        executor = record["executor"]
        if executor == "governed":
            return self._dispatch_governed(
                command=str(record["governed_command"]), arguments=arguments,
                workspace_id=workspace_id, principal=principal, request_id=request_id)
        if executor == "workspace_registry":
            return {"status": "success", "result": self.workspaces(principal), "error": None}
        if executor == "security_projection":
            return {"status": "success", "result": self.security(principal), "error": None}
        if executor == "runtime_doctor":
            from modules.runtime_doctor import supervisor_doctor
            return {"status": "success", "result": supervisor_doctor(), "error": None}
        if executor == "task_engine":
            return self._task_executor(record["tool_name"], arguments, principal,
                                       approval_id=approval_id,
                                       workspace_id=workspace_id)
        if executor == "tool_runs":
            from modules.environment_navigator import tool_runs
            run_id = str(arguments.get("run_id") or "").strip()
            if run_id:
                try:
                    return {"status": "success", "result": tool_runs.get(run_id), "error": None}
                except KeyError:
                    return {"status": "error", "result": None, "error": "run_not_found"}
            try:
                limit = max(1, min(int(arguments.get("limit") or 20), 40))
            except (TypeError, ValueError):
                limit = 20
            runs = tool_runs.get()
            return {"status": "success",
                    "result": {"runs": runs[:limit],
                               "retention": "Last 40 runs, process memory only"},
                    "error": None}
        return {"status": "error", "result": None,
                "error": f"executor {executor!r} is not implemented"}

    # ── idempotency ──────────────────────────────────────────────────────
    def _idempotency_claim(self, principal: Any, key: str,
                           arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Claim ``(principal, key)`` atomically before dispatch.

        One row per key: an empty ``response`` marks a claim whose dispatch is
        still running. The unique primary key makes the insert the arbiter, so of
        two concurrent requests exactly one is told to proceed. A claim left
        behind by a crashed request can be taken over once it is older than the
        claim lifetime; the conditional update means only one waiter wins.
        """
        request_hash = _hash(arguments)
        now = _now()
        with self._connect() as db:
            inserted = db.execute(
                "INSERT OR IGNORE INTO external_idempotency"
                "(principal_id,idempotency_key,request_hash,response,created)"
                " VALUES(?,?,?,?,?)",
                (principal.principal_id, key, request_hash, "", now))
            if inserted.rowcount == 1:
                return {"outcome": "claimed", "claimed_at": now}
            row = db.execute(
                "SELECT request_hash, response, created FROM external_idempotency"
                " WHERE principal_id=? AND idempotency_key=?",
                (principal.principal_id, key)).fetchone()
            if row is None:
                # The row vanished between the insert and this read (a released
                # claim). Refuse rather than risk a second execution.
                return {"outcome": "in_flight"}
            if row["request_hash"] != request_hash:
                return {"outcome": "conflict"}
            if row["response"]:
                try:
                    return {"outcome": "replay", "response": json.loads(row["response"])}
                except ValueError:
                    # An unreadable stored response is not a reason to re-execute.
                    return {"outcome": "conflict"}
            if now - float(row["created"] or 0.0) < idempotency_claim_ttl_seconds():
                return {"outcome": "in_flight"}
            takeover = db.execute(
                "UPDATE external_idempotency SET created=?"
                " WHERE principal_id=? AND idempotency_key=? AND response='' AND created=?",
                (now, principal.principal_id, key, row["created"]))
            if takeover.rowcount == 1:
                return {"outcome": "claimed", "claimed_at": now}
            return {"outcome": "in_flight"}

    def _idempotency_complete(self, principal: Any, key: str, claimed_at: float,
                              response: Mapping[str, Any]) -> bool:
        """Record the response for a claim this request still owns."""
        with self._connect() as db:
            updated = db.execute(
                "UPDATE external_idempotency SET response=?"
                " WHERE principal_id=? AND idempotency_key=? AND response='' AND created=?",
                (_dump(response), principal.principal_id, key, claimed_at))
        if updated.rowcount != 1:
            log.warning("Idempotency claim for key %s was replaced before completion", key)
        return updated.rowcount == 1

    def _idempotency_release(self, principal: Any, key: str, claimed_at: float) -> None:
        """Drop a claim whose dispatch raised, so a retry can run the mutation."""
        with self._connect() as db:
            db.execute(
                "DELETE FROM external_idempotency"
                " WHERE principal_id=? AND idempotency_key=? AND response='' AND created=?",
                (principal.principal_id, key, claimed_at))

    def record_gateway_call(self, *, request_id: str, principal: Any,
                            workspace_id: str, capability_id: str, tool_name: str,
                            authorization: str, execution: str,
                            reason_code: str | None = None,
                            duration_ms: float | None = None) -> bool:
        """Record one gateway-local read call in the same external audit store.

        Gateway-local read-only tools (for example the live desktop view) are
        audited beside Core facade invocations without creating a second audit
        system or granting any authority.
        """
        from modules import telemetry

        return self._audit(
            request_id=request_id, trace_id=telemetry.current_trace_id(),
            principal=principal, workspace_id=workspace_id or "architecture",
            capability_id=capability_id, tool_name=tool_name,
            authorization=authorization, execution=execution,
            reason_code=reason_code, duration_ms=duration_ms)

    # ── projections ──────────────────────────────────────────────────────
    def workspaces(self, principal: Any, *, refresh: bool = False) -> dict[str, Any]:
        try:
            from modules import workspace_registry

            snapshot = workspace_registry.snapshot(self._core(), refresh=refresh)
        except Exception as exc:
            return {"error": "workspace_registry_unavailable",
                    "detail": type(exc).__name__, "workspaces": []}
        items = [item for item in snapshot["workspaces"]
                 if principal.may_use_workspace(item["id"])]
        return {"contract": snapshot.get("contract"),
                "workspaces": items, "count": len(items),
                "filtered_by_principal": True}

    def security(self, principal: Any) -> dict[str, Any]:
        """Redacted posture: counts and states only, never keys, tokens or paths."""
        from modules import external_identity, telemetry

        telemetry_state = telemetry.telemetry_status()
        services: list[dict[str, Any]] = []
        try:
            from modules.control_api import service_status

            for service in service_status()["services"]:
                services.append({"service_id": service["service_id"],
                                 "state": service["state"],
                                 "detail": service["detail"]})
        except Exception as exc:
            services = [{"service_id": "control_api", "state": "unavailable",
                         "detail": type(exc).__name__}]
        try:
            stats = self.stats()
        except Exception:
            stats = {}
        return {
            "contract": "niblit.security-status/1",
            "identity": {"configured": external_identity.configured(),
                         "issuer": external_identity.issuer(),
                         "audience": external_identity.audience(),
                         "max_token_lifetime_seconds": external_identity.max_token_lifetime()},
            "telemetry": {"state": telemetry_state["state"],
                          "propagation": telemetry_state["propagation"],
                          "exporter_configured": bool(telemetry_state["endpoint"]
                                                      or telemetry_state["capture"])},
            "transports": {"rest": "enabled", "mcp": "gateway"},
            "services": services,
            "external_calls": stats,
            "redacted": ["tokens", "signing keys", "filesystem paths", "request bodies"],
        }

    def stats(self, limit: int = 200) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT authorization_outcome, execution_outcome, COUNT(*) AS n"
                " FROM external_audit GROUP BY authorization_outcome, execution_outcome"
                " ORDER BY n DESC LIMIT ?", (max(1, min(limit, 1000)),)).fetchall()
            total = db.execute("SELECT COUNT(*) AS n FROM external_audit").fetchone()["n"]
        return {"total": int(total),
                "outcomes": [{"authorization": row["authorization_outcome"],
                              "execution": row["execution_outcome"],
                              "count": row["n"]} for row in rows]}

    # ── retention ────────────────────────────────────────────────────────
    @property
    def database_path(self) -> Path:
        return self._db_path

    def prune(self, *, now: float | None = None) -> dict[str, int]:
        """Delete audit and idempotency rows past their retention window.

        Idempotency is bounded by design: once a key ages out, a replay with it is
        a new call, which is no different from a client that never sent the key.
        """
        from modules.external_retention import windows

        moment = _now() if now is None else now
        policy = windows()
        deleted = {"external_audit": 0, "external_idempotency": 0}
        with self._connect() as db:
            if policy["audit_days"]:
                deleted["external_audit"] = db.execute(
                    "DELETE FROM external_audit WHERE at < ?",
                    (moment - policy["audit_days"] * 86400,)).rowcount
            if policy["idempotency_days"]:
                deleted["external_idempotency"] = db.execute(
                    "DELETE FROM external_idempotency WHERE created < ?",
                    (moment - policy["idempotency_days"] * 86400,)).rowcount
        return deleted

    def recent_calls(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT at,request_id,trace_id,principal_id,client_id,workspace_id,"
                "capability_id,tool_name,authorization_outcome,execution_outcome,"
                "reason_code,duration_ms,approval_id FROM external_audit"
                " ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),)).fetchall()
        return [dict(row) for row in rows]

    # ── durable tasks (existing engine, external ownership layer) ────────
    def _engine(self) -> Any:
        if self._task_engine is not None:
            return self._task_engine
        from modules.agent_task_engine import get_task_engine

        return get_task_engine()

    def _own(self, task_id: str, principal: Any) -> None:
        with self._connect() as db:
            db.execute("INSERT OR IGNORE INTO external_task_owners(task_id,principal_id,created)"
                       " VALUES(?,?,?)", (task_id, principal.principal_id, _now()))

    def _may_control(self, task_id: str, principal: Any) -> bool:
        if principal.role == OPERATOR_ROLE:
            return True
        with self._connect() as db:
            row = db.execute("SELECT principal_id FROM external_task_owners WHERE task_id=?",
                             (task_id,)).fetchone()
        return bool(row) and row["principal_id"] == principal.principal_id

    def _task_executor(self, tool_name: str, arguments: Mapping[str, Any],
                       principal: Any, *, approval_id: str | None = None,
                       workspace_id: str = "") -> dict[str, Any]:
        engine = self._engine()
        if tool_name == "niblit_create_task":
            return self._create_task(engine, principal, arguments,
                                     engineering=False,
                                     default_workspace_id=workspace_id)
        if tool_name == "niblit_request_engineering_change":
            return self._create_task(engine, principal, arguments, engineering=True,
                                     default_workspace_id=workspace_id)
        if tool_name == "niblit_list_tasks":
            try:
                limit = max(1, min(int(arguments.get("limit") or 25), 100))
            except (TypeError, ValueError):
                limit = 25
            return {"status": "success", "result": {"tasks": self.list_tasks(principal, limit)},
                    "error": None}
        if tool_name == "niblit_get_task":
            task_id = str(arguments.get("task_id") or "").strip()
            if not task_id:
                return {"status": "rejected", "result": None, "error": "task_id is required"}
            try:
                task = engine.get(task_id)
            except KeyError:
                return {"status": "error", "result": None, "error": "task_not_found"}
            if not self._may_control(task_id, principal):
                return {"status": "authorization_required", "result": None,
                        "error": "task belongs to another principal; operator role required"}
            return {"status": "success", "result": task, "error": None}
        if tool_name in ("niblit_pause_task", "niblit_cancel_task"):
            task_id = str(arguments.get("task_id") or "").strip()
            if not task_id:
                return {"status": "rejected", "result": None, "error": "task_id is required"}
            if not self._may_control(task_id, principal):
                return {"status": "authorization_required", "result": None,
                        "error": "task belongs to another principal; operator role required"}
            try:
                task = (engine.pause(task_id) if tool_name == "niblit_pause_task"
                        else engine.cancel(task_id, reason=f"cancelled by {principal.principal_id}"))
            except KeyError:
                return {"status": "error", "result": None, "error": "task_not_found"}
            except ValueError as exc:
                return {"status": "rejected", "result": None, "error": str(exc)}
            return {"status": "success", "result": task, "error": None}
        return {"status": "error", "result": None,
                "error": f"task executor does not implement {tool_name}"}

    def _create_task(self, engine: Any, principal: Any, arguments: Mapping[str, Any],
                     *, engineering: bool, default_workspace_id: str = "") -> dict[str, Any]:
        intent = str(arguments.get("intent") or "").strip()
        objective = str(arguments.get("objective") or "").strip()
        steps = arguments.get("steps") or []
        if not isinstance(steps, list) or not steps:
            return {"status": "rejected", "result": None,
                    "error": "at least one step is required"}
        commands = self._live_commands()
        cleaned: list[dict[str, Any]] = []
        reserved_metadata = {
            "principal_id", "actor_id", "role", "roles", "scopes", "approval",
            "approval_required", "read_only", "side_effect_level",
            "governed_command", "workspace_root", "repo_root", "root_path",
        }
        allowed_advisory_metadata = {"track", "executor", "note", "handoff_ref"}
        for index, step in enumerate(steps):
            if not isinstance(step, dict):
                return {"status": "rejected", "result": None,
                        "error": f"step {index} must be an object"}
            normalized = "capability_id" in step
            allowed_fields = ({"step_id", "capability_id", "workspace_id", "approval_id",
                               "metadata", "arguments"} if normalized
                              else {"capability", "tool_name", "arguments"})
            if set(step) - allowed_fields:
                return {"status": "rejected", "result": None,
                        "error": f"step {index} contains unsupported or caller-controlled governance fields"}
            metadata = step.get("metadata") or {}
            if (not isinstance(metadata, dict)
                    or set(metadata) & reserved_metadata
                    or set(metadata) - allowed_advisory_metadata):
                return {"status": "rejected", "result": None,
                        "error": f"step {index} metadata contains invalid or governance fields"}
            if normalized and str(step.get("approval_id") or "").strip():
                return {"status": "rejected", "result": None,
                        "error": f"step {index}: caller approval_id is not a task approval; use Core's operator approval queue"}
            capability_ref = str((
                step.get("capability_id") if normalized
                else step.get("capability") or step.get("tool_name")
            ) or "").strip()
            if not capability_ref:
                return {"status": "rejected", "result": None,
                        "error": f"step {index} names no capability"}
            step_workspace = str(step.get("workspace_id") or default_workspace_id or "").strip()
            if not step_workspace or not principal.may_use_workspace(step_workspace):
                return {"status": "authorization_required", "result": None,
                        "error": f"step {index}: workspace_not_permitted"}
            record = self.tool(capability_ref) or self.capability(capability_ref)
            if record is None:
                if capability_ref not in commands:
                    return {"status": "rejected", "result": None,
                            "error": f"step {index}: unknown capability {capability_ref}"}
                return {"status": "denied", "result": None,
                        "error": (f"step {index}: {capability_ref} is a governed command but is "
                                  "not exposed to external clients")}
            reason = self._authorization_reason(principal, record,
                                                workspace_id=step_workspace)
            if reason is not None:
                return {"status": "authorization_required", "result": None,
                        "error": f"step {index}: {reason} for {capability_ref}"}
            if self._requires_approval(principal, record):
                return {"status": "authorization_required", "result": None,
                        "error": (f"step {index}: {capability_ref} requires the operator's "
                                  "approval authority")}
            arguments_for_step = step.get("arguments") or {}
            if not isinstance(arguments_for_step, dict):
                return {"status": "rejected", "result": None,
                        "error": f"step {index} arguments must be an object"}
            capability = record["governed_command"] or record["capability_id"]
            hydrated = {
                "capability_id": record["capability_id"],
                "tool_name": record["tool_name"],
                "version": record["version"],
                "roles": list(record.get("roles") or []),
                "scopes": list(record.get("scopes") or []),
                "workspaces": list(record.get("workspaces") or []),
                "side_effect_level": record.get("side_effect_level"),
                "approval": record.get("approval"),
            }
            cleaned.append({
                "capability": capability,
                "arguments": dict(arguments_for_step),
                "workspace_id": step_workspace,
                "_governance": hydrated,
            })
        try:
            task = engine.create(intent, cleaned, objective)
        except ValueError as exc:
            return {"status": "rejected", "result": None, "error": str(exc)}
        self._own(task["id"], principal)
        return {"status": "success", "result": task, "error": None}

    def control_task(self, principal: Any, task_id: str, action: str, *,
                     step: int | None = None) -> dict[str, Any]:
        """Task control. Approval and execution are operator-only by policy."""
        engine = self._engine()
        action = str(action or "").strip()
        operator_only = {"authorize", "approve", "run", "resume", "recover", "expire"}
        if action in operator_only and principal.role != OPERATOR_ROLE:
            raise FacadeError("role_not_permitted", status=403,
                              detail=(f"action {action!r} is reserved for {OPERATOR_ROLE}; "
                                      "an external agent cannot approve or run its own work"))
        if action not in operator_only | {"pause", "cancel"}:
            raise FacadeError("unknown_action", status=400, detail=action)
        if action in {"pause", "cancel"} and not self._may_control(task_id, principal):
            raise FacadeError("not_task_owner", status=403,
                              detail="only the owning principal or the operator may do this")
        try:
            engine.get(task_id)
        except KeyError as exc:
            raise FacadeError("task_not_found", status=404) from exc
        try:
            if action == "authorize":
                return engine.authorize(task_id, actor=principal.principal_id)
            if action == "approve":
                if step is None:
                    raise FacadeError("step_required", status=400)
                return engine.approve_step(task_id, int(step), actor=principal.principal_id)
            if action == "pause":
                return engine.pause(task_id)
            if action == "cancel":
                return engine.cancel(task_id, reason=f"cancelled by {principal.principal_id}")
            if action == "expire":
                return engine.expire(task_id, reason=f"expired by {principal.principal_id}")
            if action == "recover":
                return {"recovered": engine.recover_stale()}
            invoke = self._governed_invoke(principal)
            return engine.run(task_id, invoke)
        except KeyError as exc:
            raise FacadeError("task_not_found", status=404) from exc
        except ValueError as exc:
            # A lifecycle violation (for example running a PLANNED task) is a
            # conflict with the recorded state, not a server fault.
            raise FacadeError("invalid_task_state", status=409, detail=str(exc)) from exc

    def _governed_invoke(self, principal: Any):
        def invoke(capability: str, arguments: dict[str, Any],
                   context: Mapping[str, Any] | None = None) -> dict[str, Any]:
            from modules.core_tool_runtime import command_scope, execute_governed_command

            workspace_id = str((context or {}).get("workspace_id") or "command")
            request_id = uuid.uuid4().hex
            with command_scope(
                workspace_id=workspace_id, request_id=request_id,
                principal_context=_core_principal_context(principal),
            ):
                return execute_governed_command(
                    self._core_getter, name=capability, arguments=arguments,
                    request_id=request_id, workspace_id=workspace_id,
                    actor_id=principal.principal_id)
        return invoke

    def recent_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return redacted external audit metadata; never return approval IDs."""
        bounded = max(1, min(int(limit), 200))
        with self._connect() as db:
            rows = db.execute(
                "SELECT at,request_id,trace_id,principal_id,client_id,role,workspace_id,"
                "capability_id,tool_name,authorization_outcome,execution_outcome,"
                "reason_code,duration_ms FROM external_audit ORDER BY id DESC LIMIT ?",
                (bounded,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_tasks(self, principal: Any, limit: int = 25) -> list[dict[str, Any]]:
        engine = self._engine()
        tasks = engine.list(limit)
        if principal.role == OPERATOR_ROLE:
            return tasks
        with self._connect() as db:
            owned = {row["task_id"] for row in db.execute(
                "SELECT task_id FROM external_task_owners WHERE principal_id=?",
                (principal.principal_id,)).fetchall()}
        return [task for task in tasks if task["id"] in owned]


def _default_core() -> Any:
    try:
        import server

        return server.get_core()
    except Exception:
        return None


def _bound_core() -> Any:
    """The Core already bound in this process; never initializes one.

    Reporting whether the runtime is bound must not be what binds it, so the
    read paths use this instead of ``_default_core``.
    """
    try:
        import server

        getter = getattr(server, "bound_core", None)
        return getter() if callable(getter) else None
    except Exception:
        return None


_facade: CapabilityFacade | None = None
_facade_lock = threading.RLock()


def get_facade() -> CapabilityFacade:
    global _facade
    with _facade_lock:
        if _facade is None:
            _facade = CapabilityFacade()
        return _facade


def reset_facade() -> None:
    """Test hook: drop the process-level facade."""
    global _facade
    with _facade_lock:
        _facade = None


__all__ = [
    "CONTRACT",
    "CapabilityFacade",
    "EVIDENCE_ONLY_TOOLS",
    "FacadeError",
    "OPERATOR_ROLE",
    "get_facade",
    "load_exposure",
    "reset_facade",
]
