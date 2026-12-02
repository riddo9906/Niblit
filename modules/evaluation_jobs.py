"""Persistent evaluation jobs: Core orchestration over Lean computation.

Ownership, stated once:

* **Lean** computes. It validates a dataset, splits it chronologically, runs the
  bar-by-bar backtest and defines the metrics.
* **Core** orchestrates and persists. It stores the dataset it submitted, the
  job lifecycle, the exact request, and the returned result with its digest.
* **Desktop** presents. It submits, polls and reads; it never invents a result.

Lifecycle::

    CREATED -> VALIDATING_DATASET -> READY -> RUNNING -> COMPLETED
                                             \\-> FAILED
    CREATED / VALIDATING_DATASET / READY -> CANCELLED
    RUNNING -> cancellation requested; the job is recorded CANCELLED and its
               late result is discarded rather than attributed to the job.

Why a job instead of a request: a backtest over tens of thousands of bars must
not hold an HTTP request open, and a caller must be able to reconnect and read
the same result. The job id is the durable identity; the dataset digest is the
durable input identity; ``result_sha256`` is the durable output identity.

A job whose Lean dependency is unavailable **fails**. It never falls back to a
locally invented metric: the whole point of the split is that one side computes
and the other records.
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
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import telemetry

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
CONTRACT = "niblit.lean-evaluation/1"

CREATED = "created"
VALIDATING_DATASET = "validating_dataset"
READY = "ready"
RUNNING = "running"
COMPLETED = "completed"
FAILED = "failed"
CANCELLED = "cancelled"

STATES = (CREATED, VALIDATING_DATASET, READY, RUNNING, COMPLETED, FAILED, CANCELLED)
TERMINAL = frozenset({COMPLETED, FAILED, CANCELLED})

MAX_BARS = 50_000
DEFAULT_MAX_WORKERS = 2


class EvaluationJobError(Exception):
    """Base class for evaluation job failures."""


class JobNotFound(EvaluationJobError):
    """No job with that identifier exists."""


class JobNotComplete(EvaluationJobError):
    """Results were requested before the job reached COMPLETED."""


class JobRejected(EvaluationJobError):
    """The submitted configuration cannot become a job."""


class EvaluationJobStore:
    """SQLite-backed evaluation job store with a bounded worker pool."""

    def __init__(
        self,
        path: str | Path,
        *,
        clock: Callable[[], float] = time.time,
        endpoint: Callable[[], str] | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
        timeout_seconds: float = 120.0,
    ) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._endpoint = endpoint or self._default_endpoint
        self.timeout_seconds = max(5.0, float(timeout_seconds))
        self._lock = threading.RLock()
        self._pool = ThreadPoolExecutor(max_workers=max(1, int(max_workers)),
                                        thread_name_prefix="niblit-evaluation")
        self._initialise()

    @staticmethod
    def _default_endpoint() -> str:
        return (os.environ.get("NIBLIT_LEAN_ANALYSIS_URL") or "").strip().rstrip("/")

    # ── storage ───────────────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _initialise(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS evaluation_schema (version INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS evaluation_datasets (
                    dataset_sha256 TEXT PRIMARY KEY,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    bars INTEGER NOT NULL,
                    start_timestamp REAL NOT NULL,
                    end_timestamp REAL NOT NULL,
                    payload TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS evaluation_jobs (
                    job_id TEXT PRIMARY KEY,
                    state TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
                    split TEXT NOT NULL,
                    dataset_sha256 TEXT NOT NULL REFERENCES evaluation_datasets(dataset_sha256),
                    configuration TEXT NOT NULL,
                    source TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL,
                    progress REAL NOT NULL DEFAULT 0,
                    result TEXT,
                    result_sha256 TEXT,
                    error TEXT
                );
                CREATE TABLE IF NOT EXISTS evaluation_events (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL REFERENCES evaluation_jobs(job_id),
                    from_state TEXT,
                    to_state TEXT NOT NULL,
                    detail TEXT,
                    at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS evaluation_jobs_state ON evaluation_jobs(state);
                """
            )
            row = connection.execute("SELECT version FROM evaluation_schema").fetchone()
            if row is None:
                connection.execute("INSERT INTO evaluation_schema(version) VALUES(?)", (SCHEMA_VERSION,))
            elif int(row["version"]) > SCHEMA_VERSION:
                raise EvaluationJobError(
                    f"evaluation schema {row['version']} is newer than this code ({SCHEMA_VERSION})"
                )

    # ── submission ────────────────────────────────────────────────────────
    def submit(
        self,
        *,
        symbol: str,
        timeframe: str,
        candles: Sequence[Mapping[str, Any]],
        split: str = "full",
        parameters: Mapping[str, Any] | None = None,
        source: str = "unspecified",
        requested_by: str = "operator",
    ) -> dict[str, Any]:
        bars = _canonical_bars(candles)
        if not bars:
            raise JobRejected("no bars supplied")
        if len(bars) > MAX_BARS:
            raise JobRejected(f"{len(bars)} bars exceeds the {MAX_BARS} bar limit for one job")
        if split not in {"full", "development", "validation", "holdout"}:
            raise JobRejected(f"unknown split: {split}")
        digest = _dataset_digest(bars)
        now = self.clock()
        job_id = "eval-" + uuid.uuid4().hex[:16]
        configuration = {
            "contract": CONTRACT,
            "symbol": symbol,
            "timeframe": timeframe,
            "split": split,
            "parameters": dict(parameters or {}),
            "bars": len(bars),
            "source": source,
        }
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT OR IGNORE INTO evaluation_datasets(dataset_sha256,symbol,timeframe,bars,"
                "start_timestamp,end_timestamp,payload,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (digest, symbol, timeframe, len(bars),
                 float(bars[0][0]), float(bars[-1][0]),
                 json.dumps(bars, separators=(",", ":")), now),
            )
            connection.execute(
                "INSERT INTO evaluation_jobs(job_id,state,symbol,timeframe,split,dataset_sha256,"
                "configuration,source,requested_by,created_at,updated_at,progress) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,0)",
                (job_id, CREATED, symbol, timeframe, split, digest,
                 json.dumps(configuration, sort_keys=True), source, requested_by, now, now),
            )
            self._event(connection, job_id, None, CREATED, {"dataset_sha256": digest}, now)
            job = self._read(connection, job_id)
        self._pool.submit(self._run, job_id)
        return job

    def _run(self, job_id: str) -> None:
        """Worker: validate, then compute through Lean, then persist."""
        endpoint = self._endpoint()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = self._read(connection, job_id)
            if job["state"] in TERMINAL:
                return
            connection.execute(
                "UPDATE evaluation_jobs SET state=?,progress=0.1,updated_at=? WHERE job_id=?",
                (VALIDATING_DATASET, self.clock(), job_id),
            )
            self._event(connection, job_id, job["state"], VALIDATING_DATASET, None, self.clock())
        if not endpoint:
            self._finish(job_id, FAILED, error="lean_evaluation_unavailable: NIBLIT_LEAN_ANALYSIS_URL is not configured")
            return

        with self._lock, self._connect() as connection:
            job = self._read(connection, job_id)
            if job["state"] in TERMINAL:
                return
            connection.execute(
                "UPDATE evaluation_jobs SET state=?,progress=0.2,started_at=?,updated_at=? WHERE job_id=?",
                (READY, self.clock(), self.clock(), job_id),
            )
            self._event(connection, job_id, VALIDATING_DATASET, READY, None, self.clock())
            payload = self._request_payload(connection, job)
            connection.execute(
                "UPDATE evaluation_jobs SET state=?,progress=0.35,updated_at=? WHERE job_id=?",
                (RUNNING, self.clock(), job_id),
            )
            self._event(connection, job_id, READY, RUNNING, None, self.clock())

        with telemetry.span("niblit.core.evaluation.run",
                            attributes={"evaluation.job_id": job_id,
                                        "evaluation.dataset_sha256": job["dataset_sha256"],
                                        "evaluation.split": job["split"]}):
            status_code, body, error = self._post(endpoint, payload)
        if error:
            self._finish(job_id, FAILED, error=error)
            return
        if status_code != 200:
            problems = body.get("detail") if isinstance(body, dict) else None
            self._finish(job_id, FAILED,
                         error=f"evaluation_rejected: http={status_code} {json.dumps(problems)[:600]}")
            return
        if not isinstance(body, dict) or body.get("contract_version") != CONTRACT:
            self._finish(job_id, FAILED, error="evaluation_contract_violation")
            return
        digest = body.get("result_sha256") or _digest(
            {key: body.get(key) for key in ("dataset", "split", "configuration", "trades", "metrics")}
        )
        self._finish(job_id, COMPLETED, result=body, result_sha256=str(digest))

    def _finish(
        self,
        job_id: str,
        state: str,
        *,
        result: Mapping[str, Any] | None = None,
        result_sha256: str | None = None,
        error: str | None = None,
    ) -> None:
        now = self.clock()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            current = self._read(connection, job_id)
            if current["state"] == CANCELLED:
                # A cancelled job keeps its cancellation; a late result is dropped
                # rather than silently reappearing as a completed evaluation.
                connection.execute(
                    "UPDATE evaluation_jobs SET updated_at=? WHERE job_id=?", (now, job_id))
                return
            if current["state"] in TERMINAL and state != current["state"]:
                return
            connection.execute(
                "UPDATE evaluation_jobs SET state=?,updated_at=?,finished_at=?,progress=?,"
                "result=?,result_sha256=?,error=? WHERE job_id=?",
                (state, now, now, 1.0 if state == COMPLETED else current["progress"],
                 json.dumps(result, sort_keys=True) if result is not None else None,
                 result_sha256, error, job_id),
            )
            self._event(connection, job_id, current["state"], state,
                        {"error": error} if error else None, now)

    def cancel(self, job_id: str) -> dict[str, Any]:
        now = self.clock()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            job = self._read(connection, job_id)
            if job["state"] == CANCELLED:
                return job
            if job["state"] == COMPLETED:
                raise JobRejected("a completed evaluation cannot be cancelled")
            connection.execute(
                "UPDATE evaluation_jobs SET state=?,updated_at=?,finished_at=? WHERE job_id=?",
                (CANCELLED, now, now, job_id),
            )
            self._event(connection, job_id, job["state"], CANCELLED, {"requested_by": "operator"}, now)
            return self._read(connection, job_id)

    # ── reads ─────────────────────────────────────────────────────────────
    def _read(self, connection: sqlite3.Connection, job_id: str) -> dict[str, Any]:
        row = connection.execute("SELECT * FROM evaluation_jobs WHERE job_id=?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFound(f"unknown evaluation job: {job_id}")
        job = dict(row)
        job["configuration"] = json.loads(job["configuration"])
        job["result"] = json.loads(job["result"]) if job["result"] else None
        job["terminal"] = job["state"] in TERMINAL
        return job

    def status(self, job_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            job = self._read(connection, job_id)
        job.pop("result", None)  # status is not results
        return job

    def results(self, job_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            job = self._read(connection, job_id)
        if job["state"] != COMPLETED or job["result"] is None:
            raise JobNotComplete(
                f"evaluation {job_id} is {job['state']}, not completed"
            )
        return {
            "job_id": job["job_id"],
            "result_sha256": job["result_sha256"],
            "dataset_sha256": job["dataset_sha256"],
            "created_at": job["created_at"],
            "finished_at": job["finished_at"],
            "result": job["result"],
        }

    def list(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT job_id FROM evaluation_jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(int(limit), 200)),),
            ).fetchall()
            jobs = [self._read(connection, row["job_id"]) for row in rows]
        for job in jobs:
            job.pop("result", None)
        return jobs

    def events(self, job_id: str) -> list[dict[str, Any]]:
        with self._connect() as connection:
            self._read(connection, job_id)
            rows = connection.execute(
                "SELECT seq,from_state,to_state,detail,at FROM evaluation_events "
                "WHERE job_id=? ORDER BY seq", (job_id,),
            ).fetchall()
        return [
            {**dict(row), "detail": json.loads(row["detail"]) if row["detail"] else None}
            for row in rows
        ]

    def dataset(self, digest: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM evaluation_datasets WHERE dataset_sha256=?", (digest,)
            ).fetchone()
        if row is None:
            raise JobNotFound(f"unknown dataset: {digest}")
        record = dict(row)
        record.pop("payload")
        return record

    def payload(self, digest: str) -> list[list[float]]:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM evaluation_datasets WHERE dataset_sha256=?", (digest,)
            ).fetchone()
        if row is None:
            raise JobNotFound(f"unknown dataset: {digest}")
        return json.loads(row["payload"])

    # ── helpers ───────────────────────────────────────────────────────────
    def _event(self, connection: sqlite3.Connection, job_id: str, from_state: str | None,
               to_state: str, detail: Mapping[str, Any] | None, at: float) -> None:
        connection.execute(
            "INSERT INTO evaluation_events(job_id,from_state,to_state,detail,at) VALUES(?,?,?,?,?)",
            (job_id, from_state, to_state,
             json.dumps(detail, sort_keys=True) if detail else None, at),
        )

    def _request_payload(self, connection: sqlite3.Connection,
                         job: Mapping[str, Any]) -> dict[str, Any]:
        row = connection.execute(
            "SELECT payload FROM evaluation_datasets WHERE dataset_sha256=?",
            (job["dataset_sha256"],),
        ).fetchone()
        bars = json.loads(row["payload"])
        configuration = dict(job["configuration"])
        return {
            "contract_version": CONTRACT,
            "request_id": job["job_id"],
            "symbol": job["symbol"],
            "timeframe": job["timeframe"],
            "split": job["split"],
            "parameters": configuration.get("parameters") or {},
            "candles": [
                {"timestamp": bar[0], "open": bar[1], "high": bar[2],
                 "low": bar[3], "close": bar[4], "volume": bar[5]}
                for bar in bars
            ],
        }

    def _post(self, endpoint: str, payload: Mapping[str, Any]) -> tuple[int, Any, str | None]:
        import httpx

        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        token = (os.environ.get("NIBLIT_LEAN_SERVICE_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with telemetry.span("niblit.core.evaluation.lean_request",
                                attributes={"lean.endpoint": endpoint}):
                telemetry.inject(headers)
                with httpx.Client(timeout=httpx.Timeout(self.timeout_seconds, connect=3.0),
                                  trust_env=False, follow_redirects=False) as client:
                    response = client.post(endpoint + "/evaluation/run", json=payload,
                                           headers=headers)
        except httpx.TimeoutException:
            return 0, None, "lean_evaluation_timeout"
        except (httpx.HTTPError, OSError) as exc:
            logger.warning("evaluation transport failure: %s", type(exc).__name__)
            return 0, None, "lean_evaluation_unavailable"
        try:
            body = response.json()
        except (ValueError, TypeError):
            return response.status_code, None, "lean_evaluation_invalid_response"
        return response.status_code, body, None


def _canonical_bars(candles: Sequence[Mapping[str, Any]]) -> list[list[float]]:
    bars: list[list[float]] = []
    for candle in candles:
        try:
            bars.append([
                float(candle["timestamp"]), float(candle["open"]), float(candle["high"]),
                float(candle["low"]), float(candle["close"]),
                float(candle.get("volume") or 0.0),
            ])
        except (KeyError, TypeError, ValueError) as exc:
            raise JobRejected(f"malformed candle: {exc}") from exc
    # Chronological order is a precondition of the evaluation; reject, never sort
    # silently, because reordering history would change what the strategy saw.
    for index in range(1, len(bars)):
        if bars[index][0] <= bars[index - 1][0]:
            raise JobRejected(f"candles are not strictly chronological at index {index}")
    return bars


def _dataset_digest(bars: Sequence[Sequence[float]]) -> str:
    encoded = json.dumps([list(bar) for bar in bars], separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _digest(document: Any) -> str:
    encoded = json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def default_store_path(base: str | Path | None = None) -> Path:
    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "outputs")
    return Path(base) / "evaluation_jobs.sqlite3"


__all__ = [
    "CANCELLED", "COMPLETED", "CREATED", "FAILED", "READY", "RUNNING",
    "STATES", "TERMINAL", "VALIDATING_DATASET", "EvaluationJobError",
    "EvaluationJobStore", "JobNotComplete", "JobNotFound", "JobRejected",
    "MAX_BARS", "default_store_path",
]
