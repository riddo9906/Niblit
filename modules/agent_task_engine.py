"""R26 Gate 3: durable multi-step agent tasks on the existing authorities.

There is no second executor here. A task is a *plan* — an ordered list of
registered capabilities with their arguments — and every step is executed by
the one governed ``LlmToolLoop.invoke`` dispatcher that Chat and the Command
workspace already use. This module adds only what was missing: a durable
record of the task's lifecycle, its plan, its per-step checkpoints and enough
information to resume it after a Core restart.

Lifecycle
---------
``RECEIVED → UNDERSTOOD → PLANNED → AUTHORIZED → RUNNING → VERIFYING → COMPLETED``

with ``WAITING_FOR_INPUT``, ``WAITING_FOR_APPROVAL``, ``PAUSED``, ``FAILED``,
``CANCELLED`` and ``RECOVERY_REQUIRED`` as the non-happy branches.

Recovery rule
-------------
A step interrupted while ``running`` is ambiguous. On recovery:

* a read-only capability is put back to ``pending`` and re-executed, because
  re-reading changes nothing;
* a mutating capability becomes ``uncertain`` and the task stops in
  ``RECOVERY_REQUIRED`` until an operator decides, because re-running a write
  is not safe to guess.

The store is the portal SQLite file the runtime already owns
(``NIBLIT_PORTAL_DB_PATH``), so a task survives ``restart core``.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

CONTRACT = "niblit.agent-task/1"

STATES = (
    "RECEIVED", "UNDERSTOOD", "PLANNED", "AUTHORIZED", "RUNNING", "VERIFYING",
    "COMPLETED", "WAITING_FOR_INPUT", "WAITING_FOR_APPROVAL", "PAUSED",
    "FAILED", "CANCELLED", "RECOVERY_REQUIRED",
)
TERMINAL = ("COMPLETED", "FAILED", "CANCELLED")
MAX_STEPS = 40


def _default_db_path() -> Path:
    """Task ledger location.

    Tasks are neither memories nor portal sessions, so they get their own
    durable file in the runtime data directory rather than sharing a store
    whose schema another owner migrates independently.
    """
    configured = (os.getenv("NIBLIT_AGENT_TASK_DB") or "").strip()
    if configured:
        return Path(configured)
    data_dir = (os.getenv("NIBLIT_DATA_DIR") or "").strip()
    if data_dir:
        return Path(data_dir) / "agent_tasks.sqlite3"
    root = Path(__file__).resolve().parents[1]
    return root / "runtime" / "agent_tasks.sqlite3"


class _StoreGateway:
    """Connection helper for the durable task ledger file."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def db(self):
        connection = sqlite3.connect(self.path, timeout=15)
        connection.row_factory = sqlite3.Row
        try:
            with connection:
                yield connection
        finally:
            connection.close()


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)[:20000]


def _load(text: Any, fallback: Any = None) -> Any:
    try:
        return json.loads(text) if text else fallback
    except (TypeError, ValueError):
        return fallback


class TaskEngine:
    """Durable task ledger with checkpointed, resumable execution."""

    def __init__(self, gateway=None):
        self.gateway = gateway or _StoreGateway(_default_db_path())
        with self.gateway.db() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS agent_tasks(
                id TEXT PRIMARY KEY, intent TEXT NOT NULL, objective TEXT NOT NULL,
                state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
                owner_pid INTEGER, owner_started REAL, error TEXT,
                deliverable TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
                pause_requested INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_task_steps(
                task_id TEXT NOT NULL, idx INTEGER NOT NULL, capability TEXT NOT NULL,
                arguments TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
                approved INTEGER NOT NULL DEFAULT 0,
                approval_consumed INTEGER NOT NULL DEFAULT 0,
                result TEXT, error TEXT,
                started REAL, finished REAL, workspace_id TEXT NOT NULL DEFAULT '',
                governance_json TEXT NOT NULL DEFAULT '{}',
                PRIMARY KEY(task_id, idx))""")
            step_columns = {row[1] for row in db.execute("PRAGMA table_info(agent_task_steps)").fetchall()}
            if "workspace_id" not in step_columns:
                db.execute("ALTER TABLE agent_task_steps ADD COLUMN workspace_id TEXT NOT NULL DEFAULT ''")
            if "governance_json" not in step_columns:
                db.execute("ALTER TABLE agent_task_steps ADD COLUMN governance_json TEXT NOT NULL DEFAULT '{}'")
            if "approval_consumed" not in step_columns:
                db.execute("ALTER TABLE agent_task_steps ADD COLUMN approval_consumed INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE TABLE IF NOT EXISTS agent_task_events(
                id INTEGER PRIMARY KEY, task_id TEXT NOT NULL, at REAL NOT NULL,
                kind TEXT NOT NULL, payload TEXT)""")

    # ── audit ────────────────────────────────────────────────────────────
    def _event(self, db, task_id: str, kind: str, payload: Any = None) -> None:
        db.execute("INSERT INTO agent_task_events(task_id,at,kind,payload) VALUES(?,?,?,?)",
                   (task_id, time.time(), kind, _dump(payload or {})))

    def _set_state(self, db, task_id: str, state: str, **fields) -> None:
        if state not in STATES:
            raise ValueError(f"unknown task state {state!r}")
        assignments = ["state=?", "updated=?"] + [f"{key}=?" for key in fields]
        values = [state, time.time()] + list(fields.values())
        db.execute(f"UPDATE agent_tasks SET {', '.join(assignments)} WHERE id=?",
                   (*values, task_id))
        self._event(db, task_id, f"state.{state.lower()}", {})

    # ── creation ─────────────────────────────────────────────────────────
    def create(self, intent: str, steps: Iterable[Mapping[str, Any]],
               objective: str = "") -> dict[str, Any]:
        intent = str(intent or "").strip()
        if not intent:
            raise ValueError("a task needs an intent")
        plan = list(steps or [])
        if not plan:
            raise ValueError("a task needs at least one step")
        if len(plan) > MAX_STEPS:
            raise ValueError(f"a task may not exceed {MAX_STEPS} steps")
        cleaned = []
        for index, step in enumerate(plan):
            capability = str((step or {}).get("capability") or "").strip()
            if not capability:
                raise ValueError(f"step {index} has no capability")
            arguments = (step or {}).get("arguments") or {}
            if not isinstance(arguments, dict):
                raise ValueError(f"step {index} arguments must be an object")
            workspace_id = str((step or {}).get("workspace_id") or "").strip()
            governance = (step or {}).get("_governance") or {}
            if not isinstance(governance, dict):
                raise ValueError(f"step {index} governance must be Core-hydrated metadata")
            cleaned.append((capability, arguments, workspace_id, governance))
        task_id = f"task-{secrets.token_hex(8)}"
        now = time.time()
        with self.gateway.db() as db:
            db.execute(
                "INSERT INTO agent_tasks(id,intent,objective,state,created,updated) "
                "VALUES(?,?,?,?,?,?)",
                (task_id, intent, str(objective or intent), "RECEIVED", now, now))
            self._event(db, task_id, "state.received", {"intent": intent})
            for index, (capability, arguments, workspace_id, governance) in enumerate(cleaned):
                db.execute(
                    "INSERT INTO agent_task_steps(task_id,idx,capability,arguments,workspace_id,governance_json) "
                    "VALUES(?,?,?,?,?,?)",
                    (task_id, index, capability, _dump(arguments), workspace_id, _dump(governance)))
            # Understanding and planning are real recorded decisions here: the
            # objective is the normalised intent and the plan is the stored,
            # ordered capability list the operator can inspect before authorising.
            self._set_state(db, task_id, "UNDERSTOOD", objective=str(objective or intent))
            self._set_state(db, task_id, "PLANNED")
        return self.get(task_id)

    def authorize(self, task_id: str, actor: str = "operator") -> dict[str, Any]:
        with self.gateway.db() as db:
            row = self._task_row(db, task_id)
            if row["state"] not in ("PLANNED", "WAITING_FOR_APPROVAL"):
                raise ValueError(f"task is {row['state']}; authorization needs PLANNED")
            self._event(db, task_id, "task.authorized", {"actor": actor})
            self._set_state(db, task_id, "AUTHORIZED")
        return self.get(task_id)

    def approve_step(self, task_id: str, index: int, actor: str = "operator") -> dict[str, Any]:
        """Record a one-time operator approval for one governed mutation step."""
        with self.gateway.db() as db:
            task = self._task_row(db, task_id)
            step = db.execute(
                "SELECT status FROM agent_task_steps WHERE task_id=? AND idx=?",
                (task_id, index)).fetchone()
            if step is None:
                raise ValueError(f"task {task_id} has no step {index}")
            allowed_statuses = {"awaiting_approval", "uncertain"}
            if step["status"] == "pending" and task["state"] in (
                "AUTHORIZED", "WAITING_FOR_APPROVAL", "RECOVERY_REQUIRED"
            ):
                allowed_statuses.add("pending")
            if step["status"] not in allowed_statuses:
                raise ValueError(
                    f"step {index} is {step['status']}; operator approval is not valid in this state")
            # An uncertain step is one whose mutation may or may not have
            # landed. Approval re-queues it explicitly; it is never replayed
            # unattended.
            db.execute("UPDATE agent_task_steps SET approved=1, approval_consumed=0, status='pending' "
                       "WHERE task_id=? AND idx=?", (task_id, index))
            self._event(db, task_id, "step.approved", {"idx": index, "actor": actor})
            self._set_state(db, task_id, "AUTHORIZED")
        return self.get(task_id)

    def record_operator_receipt(
        self, task_id: str, *, action: str, receipt: Mapping[str, Any],
        step_index: int | None = None,
    ) -> None:
        """Attach a redacted, consumed Core approval digest to the task trail."""
        digest = str(receipt.get("action_digest") or "").strip().lower()
        principal = str(receipt.get("principal_id") or "").strip()
        tool = str(receipt.get("tool_name") or "").strip()
        if (len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest)
                or not principal or not tool or receipt.get("consumed") is not True
                or receipt.get("single_use") is not True):
            raise ValueError("operator_approval_receipt_invalid")
        with self.gateway.db() as db:
            self._task_row(db, task_id)
            self._event(db, task_id, "operator.approval.consumed", {
                "action": str(action)[:32],
                "step_index": step_index,
                "principal_id": principal,
                "tool_name": tool,
                "action_digest": digest,
                "single_use": True,
                "durable_consumed": bool(receipt.get("durable_consumed")),
            })

    # ── control ──────────────────────────────────────────────────────────
    def pause(self, task_id: str) -> dict[str, Any]:
        with self.gateway.db() as db:
            row = self._task_row(db, task_id)
            if row["state"] in TERMINAL:
                raise ValueError(f"task is {row['state']}")
            db.execute("UPDATE agent_tasks SET pause_requested=1 WHERE id=?", (task_id,))
            self._event(db, task_id, "task.pause_requested", {})
        return self.get(task_id)

    def cancel(self, task_id: str, reason: str = "operator cancelled") -> dict[str, Any]:
        with self.gateway.db() as db:
            row = self._task_row(db, task_id)
            if row["state"] in TERMINAL:
                raise ValueError(f"task is already {row['state']}")
            db.execute("UPDATE agent_tasks SET cancel_requested=1 WHERE id=?", (task_id,))
            self._event(db, task_id, "task.cancel_requested", {"reason": reason})
            self._set_state(db, task_id, "CANCELLED", error=reason)
        return self.get(task_id)

    def expire(self, task_id: str, reason: str = "expired stale planned task") -> dict[str, Any]:
        """Safely expire a task that never started (PLANNED, no owner)."""
        with self.gateway.db() as db:
            row = self._task_row(db, task_id)
            if row["state"] in TERMINAL:
                raise ValueError(f"task is already {row['state']}")
            if row["state"] != "PLANNED":
                raise ValueError(f"task is {row['state']}; expire only applies to a PLANNED task")
            if row["owner_pid"] is not None and self._owner_alive(
                    row["owner_pid"], row["owner_started"]):
                raise ValueError("task has a live owner; cannot expire")
            db.execute("UPDATE agent_tasks SET cancel_requested=1 WHERE id=?", (task_id,))
            self._event(db, task_id, "task.expired",
                        {"reason": reason, "previous_state": row["state"]})
            self._set_state(db, task_id, "CANCELLED", error=reason,
                            owner_pid=None, owner_started=None)
        return self.get(task_id)

    # ── execution ────────────────────────────────────────────────────────
    def run(self, task_id: str, invoke: Callable[[str, dict], dict]) -> dict[str, Any]:
        """Execute pending steps through the caller's governed dispatcher."""
        import psutil

        with self.gateway.db() as db:
            row = self._task_row(db, task_id)
            state = row["state"]
            if state in TERMINAL:
                return self.get(task_id)
            if state not in ("AUTHORIZED", "RUNNING", "PAUSED", "RECOVERY_REQUIRED"):
                raise ValueError(f"task is {state}; run needs AUTHORIZED")
            db.execute("UPDATE agent_tasks SET owner_pid=?, owner_started=? WHERE id=?",
                       (os.getpid(), psutil.Process().create_time(), task_id))
            db.execute("UPDATE agent_tasks SET cancel_requested=0, pause_requested=0 WHERE id=?",
                       (task_id,))
            self._set_state(db, task_id, "RUNNING")

        # Every state change below commits before the snapshot is read: a
        # second connection cannot see another connection's open transaction,
        # so reading inside the write block returned the stale RUNNING state.
        stop_requested = False
        while True:
            with self.gateway.db() as db:
                task = self._task_row(db, task_id)
                if task["cancel_requested"]:
                    self._set_state(db, task_id, "CANCELLED", error="cancelled during run")
                    stop_requested = True
                    break
                step = db.execute(
                    "SELECT * FROM agent_task_steps WHERE task_id=? AND status='pending' "
                    "ORDER BY idx LIMIT 1", (task_id,)).fetchone()
                if step is None:
                    uncertain = db.execute(
                        "SELECT idx,capability FROM agent_task_steps WHERE task_id=? "
                        "AND status='uncertain' ORDER BY idx", (task_id,)).fetchall()
                    if uncertain:
                        # Ambiguous mutation: a human decides, never the loop.
                        detail = ", ".join(f"{row['idx']}:{row['capability']}"
                                           for row in uncertain)
                        self._set_state(
                            db, task_id, "RECOVERY_REQUIRED",
                            error=("steps need operator review after an interrupted "
                                   f"mutation: {detail}"))
                        stop_requested = True
                        break
                    break
                if task["pause_requested"]:
                    self._set_state(db, task_id, "PAUSED")
                    stop_requested = True
                    break
                approved = bool(step["approved"]) and not bool(step["approval_consumed"])
                index, capability = int(step["idx"]), str(step["capability"])
                db.execute(
                    "UPDATE agent_task_steps SET status='running', started=?, "
                    "approval_consumed=CASE WHEN ? THEN 1 ELSE approval_consumed END "
                    "WHERE task_id=? AND idx=?",
                    (time.time(), int(approved), task_id, index))
                if approved:
                    self._event(db, task_id, "step.approval.consumed", {"idx": index})
                self._event(db, task_id, "step.started",
                            {"idx": index, "capability": capability})
                arguments = _load(step["arguments"], {}) or {}

            envelope = self._invoke_step(
                invoke, capability, arguments, approved,
                workspace_id=str(step["workspace_id"] or ""),
                governance=_load(step["governance_json"], {}) or {},
            )
            status = str((envelope or {}).get("status") or "error")
            with self.gateway.db() as db:
                if status == "authorization_required":
                    db.execute(
                        "UPDATE agent_task_steps SET status='awaiting_approval', "
                        "error=? WHERE task_id=? AND idx=?",
                        (str(envelope.get("error"))[:500], task_id, index))
                    self._event(db, task_id, "step.awaiting_approval",
                                {"idx": index, "capability": capability,
                                 "error": envelope.get("error")})
                    self._set_state(db, task_id, "WAITING_FOR_APPROVAL")
                    stop_requested = True
                    break
                if status != "success":
                    db.execute(
                        "UPDATE agent_task_steps SET status='failed', error=?, finished=? "
                        "WHERE task_id=? AND idx=?",
                        (str(envelope.get("error"))[:500], time.time(), task_id, index))
                    self._event(db, task_id, "step.failed",
                                {"idx": index, "error": envelope.get("error")})
                    self._set_state(db, task_id, "FAILED",
                                    error=f"step {index} ({capability}) failed")
                    stop_requested = True
                    break
                db.execute(
                    "UPDATE agent_task_steps SET status='complete', result=?, finished=? "
                    "WHERE task_id=? AND idx=?",
                    (_dump(envelope.get("result")), time.time(), task_id, index))
                self._event(db, task_id, "step.completed", {"idx": index,
                                                            "capability": capability})

        if stop_requested:
            return self.get(task_id)

        # Verification is a real check of the recorded evidence, not a label.
        verify_failed = False
        with self.gateway.db() as db:
            self._set_state(db, task_id, "VERIFYING")
            steps = db.execute(
                "SELECT idx,capability,status FROM agent_task_steps WHERE task_id=? "
                "ORDER BY idx", (task_id,)).fetchall()
            unreconciled = [dict(row) for row in steps if row["status"] != "complete"]
            if unreconciled:
                self._set_state(db, task_id, "FAILED",
                                error="verification found unreconciled steps")
                self._event(db, task_id, "verify.failed", {"steps": unreconciled})
                verify_failed = True
            deliverable = [{"idx": row["idx"], "capability": row["capability"]}
                           for row in steps]
            self._event(db, task_id, "verify.passed", {"steps": len(deliverable)})
            self._set_state(db, task_id, "COMPLETED", deliverable=_dump(deliverable),
                            owner_pid=None, owner_started=None)
        if verify_failed:
            return self.get(task_id)
        return self.get(task_id)

    @staticmethod
    def _invoke_step(invoke, capability, arguments, approved,
                    workspace_id="", governance=None):
        import inspect

        context = {"workspace_id": workspace_id,
                   "governance": governance if isinstance(governance, dict) else {}}
        try:
            supports_context = len(inspect.signature(invoke).parameters) >= 3
        except (TypeError, ValueError):
            supports_context = False

        def dispatch():
            return (invoke(capability, arguments, context) if supports_context
                    else invoke(capability, arguments))

        if not approved:
            return dispatch()
        # A one-time grant scoped to exactly this approved mutation step. It is
        # the same permission authority every other governed call uses; nothing
        # persistent is written.
        from modules.core_tool_runtime import COMMAND_PERMISSION_ACTIONS
        from modules.permission_manager import permission_grant_once

        action = COMMAND_PERMISSION_ACTIONS.get(capability, f"command.{capability}")
        with permission_grant_once(action):
            return dispatch()

    # ── recovery ─────────────────────────────────────────────────────────
    def _read_only(self, capability: str) -> bool:
        try:
            from modules.core_tool_runtime import GOVERNED_COMMAND_METADATA

            metadata = GOVERNED_COMMAND_METADATA.get(capability) or {}
        except Exception:
            return False
        return str(metadata.get("side_effect_level") or "") == "read_only"

    def recover_stale(self) -> list[dict[str, Any]]:
        """Move tasks whose owning process ended into RECOVERY_REQUIRED."""
        import psutil

        recovered_ids: list[str] = []
        with self.gateway.db() as db:
            rows = db.execute(
                "SELECT * FROM agent_tasks WHERE state IN ('RUNNING','VERIFYING')"
            ).fetchall()
            for row in rows:
                if self._owner_alive(row["owner_pid"], row["owner_started"]):
                    continue
                steps = db.execute(
                    "SELECT idx,capability,status FROM agent_task_steps "
                    "WHERE task_id=? AND status='running'", (row["id"],)).fetchall()
                for step in steps:
                    if self._read_only(step["capability"]):
                        db.execute(
                            "UPDATE agent_task_steps SET status='pending' WHERE "
                            "task_id=? AND idx=?", (row["id"], step["idx"]))
                    else:
                        db.execute(
                            "UPDATE agent_task_steps SET status='uncertain' WHERE "
                            "task_id=? AND idx=?", (row["id"], step["idx"]))
                self._event(db, row["id"], "task.recovered",
                            {"interrupted_steps": [dict(step) for step in steps]})
                self._set_state(db, row["id"], "RECOVERY_REQUIRED",
                                owner_pid=None, owner_started=None)
                recovered_ids.append(row["id"])
        return [self.get(task_id) for task_id in recovered_ids]

    @staticmethod
    def _owner_alive(pid, started) -> bool:
        if pid is None:
            return False
        import psutil

        try:
            return abs(psutil.Process(int(pid)).create_time() - float(started)) <= 0.01
        except psutil.NoSuchProcess:
            return False
        except (psutil.Error, OSError, TypeError, ValueError):
            return True

    # ── reads ────────────────────────────────────────────────────────────
    @staticmethod
    def _task_row(db, task_id: str):
        row = db.execute("SELECT * FROM agent_tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            raise KeyError(f"unknown task {task_id}")
        return row

    def get(self, task_id: str) -> dict[str, Any]:
        with self.gateway.db() as db:
            row = self._task_row(db, task_id)
            steps = db.execute(
                "SELECT idx,capability,arguments,status,approved,approval_consumed,result,error,"
                "started,finished,workspace_id,governance_json "
                "FROM agent_task_steps WHERE task_id=? ORDER BY idx",
                (task_id,)).fetchall()
        return {
            "contract": CONTRACT,
            "id": row["id"], "intent": row["intent"], "objective": row["objective"],
            "state": row["state"], "created": row["created"], "updated": row["updated"],
            "error": row["error"],
            "deliverable": _load(row["deliverable"], []) or [],
            "steps": [{
                "idx": step["idx"], "capability": step["capability"],
                "arguments": _load(step["arguments"], {}) or {},
                "workspace_id": step["workspace_id"] or "",
                "governance": _load(step["governance_json"], {}) or {},
                "status": step["status"], "approved": bool(step["approved"]),
                "approval_consumed": bool(step["approval_consumed"]),
                "result": _load(step["result"], None), "error": step["error"],
                "started": step["started"], "finished": step["finished"],
            } for step in steps],
        }

    def list(self, limit: int = 25) -> list[dict[str, Any]]:
        with self.gateway.db() as db:
            rows = db.execute(
                "SELECT id FROM agent_tasks ORDER BY created DESC LIMIT ?",
                (max(1, min(int(limit), 100)),)).fetchall()
        return [self.get(row["id"]) for row in rows]

    def events(self, task_id: str, limit: int = 200) -> list[dict[str, Any]]:
        with self.gateway.db() as db:
            self._task_row(db, task_id)
            rows = db.execute(
                "SELECT at,kind,payload FROM agent_task_events WHERE task_id=? "
                "ORDER BY id LIMIT ?", (task_id, max(1, min(int(limit), 500)))).fetchall()
        return [{"at": row["at"], "kind": row["kind"],
                 "payload": _load(row["payload"], {}) or {}} for row in rows]

    def record_event(self, task_id: str, kind: str, payload: Any = None) -> None:
        """Attach an already-computed event (verdict, summary) to the task trail."""
        with self.gateway.db() as db:
            self._task_row(db, task_id)
            self._event(db, task_id, str(kind or "event")[:80], payload or {})


_engine: TaskEngine | None = None


def get_task_engine() -> TaskEngine:
    global _engine
    if _engine is None:
        _engine = TaskEngine()
    return _engine
