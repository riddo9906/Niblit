"""One persistent record per training experiment.

The record is the point of the whole thing. It answers, for any checkpoint: which
base model, which dataset, which configuration, which machine, what happened to
the loss, where the result is, and whether anyone approved it.

Rules this store enforces:

- A run id is written once and never reused.
- A trainer cannot approve its own run.
- Approval and deployment are separate fields from the run state, and neither is
  set by a successful run.

Storage is SQLite, the same choice Core already makes for canonical records.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1
RUN_STATES = ("running", "completed", "failed")
APPROVAL_STATES = ("not_requested", "pending", "approved", "refused")
DEPLOY_STATES = ("not_deployed", "candidate", "deployed", "withdrawn")


class ExperimentStoreError(ValueError):
    """Raised when a record would break one of the store's rules."""


@dataclass
class ExperimentRecord:
    run_id: str
    state: str
    created_at: float
    base_model_id: str
    base_fingerprint: str
    dataset_path: str
    dataset_sha256: str
    config: Dict[str, Any] = field(default_factory=dict)
    environment: Dict[str, Any] = field(default_factory=dict)
    dataset_manifest_path: str = ""
    dataset_manifest_sha256: str = ""
    objective: Dict[str, Any] = field(default_factory=dict)
    finished_at: Optional[float] = None
    steps: int = 0
    loss_first: Optional[float] = None
    loss_last: Optional[float] = None
    loss_trajectory: List[float] = field(default_factory=list)
    fingerprint_after: str = ""
    checkpoint_dir: str = ""
    checkpoint_sha256: str = ""
    evaluation: Dict[str, Any] = field(default_factory=dict)
    source: Dict[str, Any] = field(default_factory=dict)
    duration_seconds: Optional[float] = None
    artifact: Dict[str, Any] = field(default_factory=dict)
    approval_state: str = "not_requested"
    approval_by: str = ""
    deploy_state: str = "not_deployed"
    trainer: str = "model_foundry"
    detail: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class ExperimentStore:
    """Persistent experiment records. One row per run, forever."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path or default_store_path())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def _ensure_schema(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS experiment_schema (version INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS experiments (
                    run_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    finished_at REAL,
                    base_model_id TEXT NOT NULL,
                    base_fingerprint TEXT NOT NULL,
                    dataset_path TEXT NOT NULL,
                    dataset_sha256 TEXT NOT NULL,
                    dataset_manifest_path TEXT NOT NULL DEFAULT '',
                    dataset_manifest_sha256 TEXT NOT NULL DEFAULT '',
                    config_json TEXT NOT NULL,
                    environment_json TEXT NOT NULL,
                    objective_json TEXT NOT NULL DEFAULT '{}',
                    steps INTEGER NOT NULL DEFAULT 0,
                    loss_first REAL,
                    loss_last REAL,
                    loss_trajectory_json TEXT NOT NULL DEFAULT '[]',
                    fingerprint_after TEXT NOT NULL DEFAULT '',
                    checkpoint_dir TEXT NOT NULL DEFAULT '',
                    checkpoint_sha256 TEXT NOT NULL DEFAULT '',
                    evaluation_json TEXT NOT NULL DEFAULT '{}',
                    source_json TEXT NOT NULL DEFAULT '{}',
                    duration_seconds REAL,
                    artifact_json TEXT NOT NULL DEFAULT '{}',
                    approval_state TEXT NOT NULL DEFAULT 'not_requested',
                    approval_by TEXT NOT NULL DEFAULT '',
                    deploy_state TEXT NOT NULL DEFAULT 'not_deployed',
                    trainer TEXT NOT NULL DEFAULT 'model_foundry',
                    detail TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS experiment_events (
                    run_id TEXT NOT NULL,
                    at REAL NOT NULL,
                    event TEXT NOT NULL,
                    detail TEXT NOT NULL DEFAULT ''
                );
                """
            )
            self._migrate(connection)
            row = connection.execute("SELECT COUNT(*) AS n FROM experiment_schema").fetchone()
            if not row["n"]:
                connection.execute(
                    "INSERT INTO experiment_schema(version) VALUES(?)", (SCHEMA_VERSION,)
                )

    # ── write ────────────────────────────────────────────────────────────────
    def _migrate(self, connection: sqlite3.Connection) -> None:
        """Add columns an older database is missing. Never rewrites a record."""
        existing = {row["name"] for row in connection.execute("PRAGMA table_info(experiments)")}
        additions = {
            "source_json": "TEXT NOT NULL DEFAULT '{}'",
            "duration_seconds": "REAL",
            "artifact_json": "TEXT NOT NULL DEFAULT '{}'",
        }
        for name, definition in additions.items():
            if name not in existing:
                connection.execute(
                    f"ALTER TABLE experiments ADD COLUMN {name} {definition}"
                )

    def create(self, record: ExperimentRecord) -> ExperimentRecord:
        if record.state not in RUN_STATES:
            raise ExperimentStoreError(f"unknown run state: {record.state}")
        if record.approval_state != "not_requested":
            raise ExperimentStoreError("a run cannot be created already approved")
        if record.deploy_state != "not_deployed":
            raise ExperimentStoreError("a run cannot be created already deployed")
        with self._connect() as connection:
            exists = connection.execute(
                "SELECT 1 FROM experiments WHERE run_id=?", (record.run_id,)
            ).fetchone()
            if exists:
                raise ExperimentStoreError(f"run id already recorded: {record.run_id}")
            connection.execute(
                """INSERT INTO experiments(
                    run_id,state,created_at,finished_at,base_model_id,base_fingerprint,
                    dataset_path,dataset_sha256,dataset_manifest_path,dataset_manifest_sha256,
                    config_json,environment_json,objective_json,steps,loss_first,loss_last,
                    loss_trajectory_json,fingerprint_after,checkpoint_dir,checkpoint_sha256,
                    evaluation_json,source_json,duration_seconds,artifact_json,
                    approval_state,approval_by,deploy_state,trainer,detail
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    record.run_id,
                    record.state,
                    record.created_at,
                    record.finished_at,
                    record.base_model_id,
                    record.base_fingerprint,
                    record.dataset_path,
                    record.dataset_sha256,
                    record.dataset_manifest_path,
                    record.dataset_manifest_sha256,
                    json.dumps(record.config, sort_keys=True),
                    json.dumps(record.environment, sort_keys=True),
                    json.dumps(record.objective, sort_keys=True),
                    int(record.steps),
                    record.loss_first,
                    record.loss_last,
                    json.dumps(record.loss_trajectory),
                    record.fingerprint_after,
                    record.checkpoint_dir,
                    record.checkpoint_sha256,
                    json.dumps(record.evaluation, sort_keys=True),
                    json.dumps(record.source, sort_keys=True),
                    record.duration_seconds,
                    json.dumps(record.artifact, sort_keys=True),
                    record.approval_state,
                    record.approval_by,
                    record.deploy_state,
                    record.trainer,
                    record.detail,
                ),
            )
            self._event(connection, record.run_id, "created", record.base_model_id)
        return record

    def finish(
        self,
        run_id: str,
        *,
        state: str,
        steps: int,
        loss_trajectory: List[float],
        fingerprint_after: str,
        checkpoint_dir: str,
        checkpoint_sha256: str,
        evaluation: Dict[str, Any],
        detail: str = "",
        duration_seconds: Optional[float] = None,
        artifact: Optional[Dict[str, Any]] = None,
    ) -> ExperimentRecord:
        if state not in RUN_STATES:
            raise ExperimentStoreError(f"unknown run state: {state}")
        if not run_id:
            raise ExperimentStoreError("run_id is required")
        with self._connect() as connection:
            current = connection.execute(
                "SELECT state, approval_state, deploy_state FROM experiments WHERE run_id=?",
                (run_id,),
            ).fetchone()
            if current is None:
                raise ExperimentStoreError(f"unknown run id: {run_id}")
            if current["state"] != "running":
                raise ExperimentStoreError(
                    f"run {run_id} is already {current['state']}; a record is written once"
                )
            connection.execute(
                """UPDATE experiments SET
                    state=?, finished_at=?, steps=?, loss_first=?, loss_last=?,
                    loss_trajectory_json=?, fingerprint_after=?, checkpoint_dir=?,
                    checkpoint_sha256=?, evaluation_json=?, detail=?,
                    duration_seconds=?, artifact_json=?
                   WHERE run_id=?""",
                (
                    state,
                    time.time(),
                    int(steps),
                    (loss_trajectory[0] if loss_trajectory else None),
                    (loss_trajectory[-1] if loss_trajectory else None),
                    json.dumps(loss_trajectory),
                    fingerprint_after,
                    checkpoint_dir,
                    checkpoint_sha256,
                    json.dumps(evaluation, sort_keys=True),
                    detail,
                    duration_seconds,
                    json.dumps(artifact or {}, sort_keys=True),
                    run_id,
                ),
            )
            self._event(connection, run_id, state, detail)
        return self.get(run_id)

    def approve(self, run_id: str, *, approver: str, decision: str, note: str = "") -> ExperimentRecord:
        """Record a human decision. Never performed by the trainer itself."""
        if decision not in ("approved", "refused"):
            raise ExperimentStoreError("decision must be 'approved' or 'refused'")
        if not approver or not approver.strip():
            raise ExperimentStoreError("an approval needs a named approver")
        with self._connect() as connection:
            current = connection.execute(
                "SELECT trainer, state FROM experiments WHERE run_id=?", (run_id,)
            ).fetchone()
            if current is None:
                raise ExperimentStoreError(f"unknown run id: {run_id}")
            if approver.strip() == str(current["trainer"]).strip():
                raise ExperimentStoreError("a trainer cannot approve its own run")
            if current["state"] != "completed":
                raise ExperimentStoreError("only a completed run can be approved")
            connection.execute(
                "UPDATE experiments SET approval_state=?, approval_by=? WHERE run_id=?",
                (decision, approver.strip(), run_id),
            )
            self._event(connection, run_id, f"approval_{decision}", note or approver)
        return self.get(run_id)

    def abandon(self, run_id: str, *, reason: str = "the run's process ended before it finished") -> ExperimentRecord:
        """Close a run whose process died, so a dead run never reads as working.

        A run is written once. This uses the same single write as a normal
        finish, with no steps and no evaluation, and records the reason.
        """
        return self.finish(
            run_id,
            state="failed",
            steps=0,
            loss_trajectory=[],
            fingerprint_after="",
            checkpoint_dir="",
            checkpoint_sha256="",
            evaluation={"verdict": "unavailable", "reason": reason, "samples": 0},
            detail=reason,
        )

    # ── read ─────────────────────────────────────────────────────────────────
    def get(self, run_id: str) -> ExperimentRecord:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM experiments WHERE run_id=?", (run_id,)
            ).fetchone()
        if row is None:
            raise ExperimentStoreError(f"unknown run id: {run_id}")
        return _record(row)

    def list(self, limit: int = 20) -> List[ExperimentRecord]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM experiments ORDER BY created_at DESC LIMIT ?", (int(limit),)
            ).fetchall()
        return [_record(row) for row in rows]

    def events(self, run_id: str) -> List[Dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT at,event,detail FROM experiment_events WHERE run_id=? ORDER BY at",
                (run_id,),
            ).fetchall()
        return [{"at": row["at"], "event": row["event"], "detail": row["detail"]} for row in rows]

    def _event(self, connection: sqlite3.Connection, run_id: str, event: str, detail: str) -> None:
        connection.execute(
            "INSERT INTO experiment_events(run_id,at,event,detail) VALUES(?,?,?,?)",
            (run_id, time.time(), event, detail or ""),
        )


def _record(row: sqlite3.Row) -> ExperimentRecord:
    return ExperimentRecord(
        run_id=row["run_id"],
        state=row["state"],
        created_at=row["created_at"],
        base_model_id=row["base_model_id"],
        base_fingerprint=row["base_fingerprint"],
        dataset_path=row["dataset_path"],
        dataset_sha256=row["dataset_sha256"],
        dataset_manifest_path=row["dataset_manifest_path"],
        dataset_manifest_sha256=row["dataset_manifest_sha256"],
        config=json.loads(row["config_json"]),
        environment=json.loads(row["environment_json"]),
        objective=json.loads(row["objective_json"]),
        finished_at=row["finished_at"],
        steps=row["steps"],
        loss_first=row["loss_first"],
        loss_last=row["loss_last"],
        loss_trajectory=json.loads(row["loss_trajectory_json"]),
        fingerprint_after=row["fingerprint_after"],
        checkpoint_dir=row["checkpoint_dir"],
        checkpoint_sha256=row["checkpoint_sha256"],
        evaluation=json.loads(row["evaluation_json"]),
        source=json.loads(row["source_json"]),
        duration_seconds=row["duration_seconds"],
        artifact=json.loads(row["artifact_json"]),
        approval_state=row["approval_state"],
        approval_by=row["approval_by"],
        deploy_state=row["deploy_state"],
        trainer=row["trainer"],
        detail=row["detail"],
    )


def default_store_path() -> Path:
    import os

    override = os.environ.get("NIBLIT_FOUNDRY_DB")
    if override:
        return Path(override)
    return Path(os.environ.get("NIBLIT_FOUNDRY_ROOT") or (Path(__file__).resolve().parents[2] / "runtime-state" / "foundry")) / "experiments.db"
