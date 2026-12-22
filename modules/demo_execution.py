"""Bridge one open paper position to a governed demo MT5 order and readback.

This module never talks to the broker directly. It reuses trade_path for the
argument-bound preview ticket, the single-use Core executor approval, the Cloud
dispatch lease and the broker fill. It only adds the paper-position lookup, a
durable single-attempt claim and an independent MT5 positions readback.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

CONTRACT = "niblit.demo-execution/1"
ENVIRONMENT = "demo"
GENESIS_HASH = "0" * 64
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,120}$")


class DemoExecutionError(Exception):
    def __init__(self, code: str, message: str = "", status_code: int = 409,
                 *, execution_id: str | None = None,
                 execution: Mapping[str, Any] | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)
        self.execution_id = execution_id
        self.execution = dict(execution) if isinstance(execution, Mapping) else None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def default_execution_ledger_path(base: str | Path | None = None) -> Path:
    explicit = (os.environ.get("NIBLIT_DEMO_EXECUTION_LEDGER") or "").strip()
    if explicit:
        return Path(explicit)
    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "outputs")
    return Path(base) / "demo_executions.sqlite3"


class DemoExecutionLedger:
    """Durable single-attempt claims plus an append-only hash-chained ledger."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._initialise()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        return connection

    def _initialise(self) -> None:
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS demo_execution_claims (
                    paper_position_id TEXT PRIMARY KEY,
                    execution_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS demo_executions (
                    seq INTEGER PRIMARY KEY,
                    execution_id TEXT NOT NULL UNIQUE,
                    paper_run_id TEXT NOT NULL,
                    paper_position_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    request_sha256 TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _row_payload(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "payload": json.loads(row["payload"]),
            "ledger": {
                "seq": int(row["seq"]),
                "entry_hash": row["entry_hash"],
                "previous_hash": row["previous_hash"],
                "request_sha256": row["request_sha256"],
                "created_at": row["created_at"],
            },
        }

    @staticmethod
    def _entry_body(row: Mapping[str, Any]) -> dict[str, Any]:
        payload_json = json.dumps(row["payload"], sort_keys=True, separators=(",", ":"), allow_nan=False) \
            if not isinstance(row["payload"], str) else row["payload"]
        return {
            "seq": int(row["seq"]),
            "execution_id": row["execution_id"],
            "paper_run_id": row["paper_run_id"],
            "paper_position_id": row["paper_position_id"],
            "idempotency_key": row["idempotency_key"],
            "created_at": float(row["created_at"]),
            "status": row["status"],
            "request_sha256": row["request_sha256"],
            "payload_sha256": hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
        }

    @classmethod
    def _entry_hash(cls, previous_hash: str, row: Mapping[str, Any]) -> str:
        return _digest({"previous_hash": previous_hash, **cls._entry_body(row)})

    def get(self, execution_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_executions WHERE execution_id=?", (execution_id,)
            ).fetchone()
        return self._row_payload(row) if row is not None else None

    def get_by_position(self, paper_position_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_executions WHERE paper_position_id=?", (paper_position_id,)
            ).fetchone()
        return self._row_payload(row) if row is not None else None

    def get_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_executions WHERE idempotency_key=?", (key,)
            ).fetchone()
        return self._row_payload(row) if row is not None else None

    def get_claim(self, paper_position_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_execution_claims WHERE paper_position_id=?",
                (paper_position_id,),
            ).fetchone()
        return dict(row) if row is not None else None

    def claim(self, *, paper_position_id: str, execution_id: str,
              idempotency_key: str) -> tuple[dict[str, Any], bool]:
        stamp = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM demo_execution_claims WHERE paper_position_id=?",
                (paper_position_id,),
            ).fetchone()
            if existing is not None:
                return dict(existing), False
            key_row = connection.execute(
                "SELECT * FROM demo_execution_claims WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if key_row is not None:
                raise DemoExecutionError(
                    "idempotency_conflict",
                    "idempotency_key already belongs to a different demo execution",
                    409,
                )
            connection.execute(
                "INSERT INTO demo_execution_claims(paper_position_id,execution_id,"
                "idempotency_key,created_at) VALUES(?,?,?,?)",
                (paper_position_id, execution_id, idempotency_key, stamp),
            )
        return {"paper_position_id": paper_position_id, "execution_id": execution_id,
                "idempotency_key": idempotency_key, "created_at": stamp}, True

    def record(self, *, execution_id: str, paper_run_id: str, paper_position_id: str,
               idempotency_key: str, request_sha256: str, status: str,
               payload: Mapping[str, Any], created_at: float | None = None
               ) -> tuple[dict[str, Any], bool]:
        payload_json = _canonical(dict(payload))
        stamp = float(created_at if created_at is not None else time.time())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM demo_executions WHERE paper_position_id=?",
                (paper_position_id,),
            ).fetchone()
            if existing is not None:
                if existing["request_sha256"] != request_sha256:
                    raise DemoExecutionError(
                        "idempotency_conflict",
                        "paper position already has a different demo execution record",
                        409,
                    )
                return self._row_payload(existing), False
            existing_id = connection.execute(
                "SELECT * FROM demo_executions WHERE execution_id=?", (execution_id,)
            ).fetchone()
            if existing_id is not None:
                return self._row_payload(existing_id), False
            key_row = connection.execute(
                "SELECT * FROM demo_executions WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if key_row is not None:
                raise DemoExecutionError(
                    "idempotency_conflict",
                    "idempotency_key already belongs to a different demo execution",
                    409,
                )
            last = connection.execute(
                "SELECT seq, entry_hash FROM demo_executions ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            seq = 1 if last is None else int(last["seq"]) + 1
            previous_hash = GENESIS_HASH if last is None else last["entry_hash"]
            row = {
                "seq": seq,
                "execution_id": execution_id,
                "paper_run_id": paper_run_id,
                "paper_position_id": paper_position_id,
                "idempotency_key": idempotency_key,
                "created_at": stamp,
                "status": status,
                "request_sha256": request_sha256,
                "payload": payload_json,
                "previous_hash": previous_hash,
            }
            row["entry_hash"] = self._entry_hash(previous_hash, row)
            connection.execute(
                "INSERT INTO demo_executions(seq,execution_id,paper_run_id,paper_position_id,"
                "idempotency_key,created_at,status,request_sha256,payload,previous_hash,"
                "entry_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (row["seq"], row["execution_id"], row["paper_run_id"],
                 row["paper_position_id"], row["idempotency_key"], row["created_at"],
                 row["status"], row["request_sha256"], row["payload"],
                 row["previous_hash"], row["entry_hash"]),
            )
        stored = self.get(execution_id)
        assert stored is not None
        return stored, True

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            count = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            count = 20
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM demo_executions ORDER BY seq DESC LIMIT ?", (count,)
            ).fetchall()
        summaries: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = {}
            request = payload.get("request") or {}
            readback = payload.get("readback") or {}
            summaries.append({
                "seq": int(row["seq"]),
                "execution_id": row["execution_id"],
                "created_at": float(row["created_at"]),
                "paper_run_id": row["paper_run_id"],
                "paper_position_id": row["paper_position_id"],
                "status": payload.get("status") or row["status"],
                "environment": payload.get("environment") or ENVIRONMENT,
                "symbol": request.get("symbol"),
                "side": request.get("side"),
                "volume": request.get("volume"),
                "stop_loss": request.get("stop_loss"),
                "take_profit": request.get("take_profit"),
                "ticket_id": payload.get("ticket_id"),
                "trace_id": payload.get("trace_id"),
                "fill": payload.get("fill"),
                "position": payload.get("position"),
                "readback_verified": bool(payload.get("readback_verified")),
                "readback_ok": readback.get("ok") if isinstance(readback, Mapping) else None,
                "readback_matched_count": readback.get("matched_count")
                    if isinstance(readback, Mapping) else None,
                "error": payload.get("error"),
                "ledger": {
                    "seq": int(row["seq"]),
                    "entry_hash": row["entry_hash"],
                    "previous_hash": row["previous_hash"],
                },
            })
        return summaries

    def verify_chain(self) -> dict[str, Any]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM demo_executions ORDER BY seq ASC"
            ).fetchall()
        previous = GENESIS_HASH
        broken_at: int | None = None
        for expected_seq, row in enumerate(rows, start=1):
            expected_hash = self._entry_hash(previous, row)
            if int(row["seq"]) != expected_seq or row["previous_hash"] != previous:
                broken_at = int(row["seq"])
                break
            if row["entry_hash"] != expected_hash:
                broken_at = int(row["seq"])
                break
            previous = row["entry_hash"]
        return {
            "ok": broken_at is None,
            "entries": len(rows),
            "head": previous if broken_at is None else None,
            "broken_at": broken_at,
        }


def _default_preview(order: Mapping[str, Any]) -> dict[str, Any]:
    from . import trade_path
    return trade_path.preview(order)


def _default_confirm(ticket_id: str, *, expected_action_digest: str,
                     approve: bool = False, actor: str = "local-operator") -> dict[str, Any]:
    from . import trade_path
    return trade_path.confirm(
        ticket_id, expected_action_digest=expected_action_digest,
        approve=approve, actor=actor,
    )


def _default_readback(symbol: str, position_ticket: int | None) -> dict[str, Any]:
    from .mt5_bridge import MT5Bridge
    return MT5Bridge().trade_readback(symbol, position_ticket=position_ticket)


def _resolve_paper_position(ledger: Any, *, paper_run_id: str | None,
                            position_id: str | None) -> dict[str, Any]:
    from .paper_loop import PaperLoopError

    run_id = str(paper_run_id or "").strip()
    pid = str(position_id or "").strip()
    if not run_id and not pid:
        raise DemoExecutionError("position_required",
                                 "paper_run_id or position_id is required", 422)
    if run_id:
        found = ledger.get(run_id)
        if found is None:
            raise DemoExecutionError("paper_run_not_found", f"no paper run {run_id}", 404)
        payload = found["payload"]
        operation = str(payload.get("operation") or "run")
        result = payload.get("result") or {}
        found_pid = str(result.get("position_id") or "")
        if operation != "open" or not found_pid:
            raise DemoExecutionError("paper_run_not_open",
                                     f"paper run {run_id} did not open a position", 409)
        if pid and pid != found_pid:
            raise DemoExecutionError("paper_run_mismatch",
                                     f"paper run {run_id} belongs to {found_pid}", 409)
        pid = found_pid
    try:
        entries = ledger.position_runs(pid)
    except PaperLoopError as exc:
        raise DemoExecutionError(exc.code, exc.message, exc.status_code) from exc
    if not entries:
        raise DemoExecutionError("paper_position_not_found", f"no paper position {pid}", 404)
    open_entry = None
    open_ledger_seq = None
    for entry in entries:
        p = entry.get("payload") or {}
        result = p.get("result") or {}
        if str(p.get("operation") or "") == "open" and str(result.get("position_id") or "") == pid:
            open_entry = p
            open_ledger_seq = (entry.get("ledger") or {}).get("seq")
            break
    if open_entry is None:
        raise DemoExecutionError("paper_position_not_found", f"no open paper entry for {pid}", 404)
    state = ""
    for entry in entries:
        p = entry.get("payload") or {}
        if str(p.get("status") or "") not in ("open", "closed"):
            continue
        result = p.get("result") or {}
        candidate = str(result.get("position_status") or result.get("status") or p.get("status") or "")
        if candidate in ("open", "closed"):
            state = candidate
            break
    if state != "open":
        code = "paper_position_closed" if state == "closed" else "paper_position_not_open"
        raise DemoExecutionError(code, f"paper position {pid} is {state or 'not open'}", 409)
    request = open_entry.get("request") or {}
    symbol = str(request.get("symbol") or open_entry.get("symbol") or "").strip()
    paper_side = str(request.get("side") or "").strip().lower()
    if not symbol or paper_side not in ("long", "short"):
        raise DemoExecutionError("paper_position_invalid",
                                 "paper position has no symbol or side", 409)
    try:
        volume = float(request.get("volume"))
        stop_loss = float(request.get("stop_loss"))
        take_profit = float(request.get("take_profit"))
    except (TypeError, ValueError) as exc:
        raise DemoExecutionError("paper_position_invalid",
                                 "paper position levels are incomplete", 409) from exc
    if not all(value > 0 and value == value and value != float("inf")
               for value in (volume, stop_loss, take_profit)):
        raise DemoExecutionError("paper_position_invalid",
                                 "paper position levels must be positive", 409)
    side = "buy" if paper_side == "long" else "sell"
    return {
        "paper_run_id": str(open_entry.get("run_id") or ""),
        "paper_position_id": pid,
        "symbol": symbol,
        "paper_side": paper_side,
        "side": side,
        "volume": volume,
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "paper_ledger_seq": open_ledger_seq,
    }


def execute_paper_demo(
    *, paper_run_id: str | None = None, position_id: str | None = None,
    idempotency_key: str | None = None, actor: str = "local-operator",
    ledger: Any | None = None, execution_ledger: DemoExecutionLedger | None = None,
    previewer: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    confirmer: Callable[..., Mapping[str, Any]] | None = None,
    readback: Callable[[str, int | None], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Place one governed demo order for an open paper position and read it back."""
    if ledger is None:
        from .paper_loop import PaperRunLedger, default_ledger_path
        ledger = PaperRunLedger(default_ledger_path())
    execution_ledger = execution_ledger or DemoExecutionLedger(default_execution_ledger_path())
    key = str(idempotency_key or "").strip() or ("demo-" + uuid.uuid4().hex[:16])
    if not _KEY_RE.fullmatch(key):
        raise DemoExecutionError("idempotency_key_invalid",
                                 "idempotency_key must be 8..120 safe characters", 422)
    preview_fn = previewer or _default_preview
    confirm_fn = confirmer or _default_confirm
    readback_fn = readback or _default_readback

    pid_hint = str(position_id or "").strip()
    if pid_hint:
        existing = execution_ledger.get_by_position(pid_hint)
        if existing is not None:
            payload = existing["payload"]
            if payload.get("status") == "dispatched":
                return {**payload, "duplicate": True, "ledger": existing["ledger"]}
            raise DemoExecutionError(
                "already_attempted",
                "This paper position already has a failed demo execution attempt.",
                409, execution_id=payload.get("execution_id"),
                execution={**payload, "ledger": existing["ledger"]},
            )

    source = _resolve_paper_position(ledger, paper_run_id=paper_run_id, position_id=position_id)
    pid = source["paper_position_id"]
    open_run_id = source["paper_run_id"]

    existing = execution_ledger.get_by_position(pid)
    if existing is not None:
        payload = existing["payload"]
        if payload.get("status") == "dispatched":
            return {**payload, "duplicate": True, "ledger": existing["ledger"]}
        raise DemoExecutionError(
            "already_attempted",
            "This paper position already has a failed demo execution attempt.",
            409, execution_id=payload.get("execution_id"),
            execution={**payload, "ledger": existing["ledger"]},
        )

    request_body = {
        "paper_run_id": open_run_id,
        "paper_position_id": pid,
        "environment": ENVIRONMENT,
        "symbol": source["symbol"],
        "paper_side": source["paper_side"],
        "side": source["side"],
        "volume": source["volume"],
        "stop_loss": source["stop_loss"],
        "take_profit": source["take_profit"],
        "idempotency_key": key,
    }
    request_sha = _digest(request_body)
    execution_id = "demo-" + uuid.uuid4().hex[:16]
    claim, created = execution_ledger.claim(
        paper_position_id=pid, execution_id=execution_id, idempotency_key=key,
    )
    if not created:
        existing = execution_ledger.get_by_position(pid)
        if existing is not None:
            payload = existing["payload"]
            if payload.get("status") == "dispatched":
                return {**payload, "duplicate": True, "ledger": existing["ledger"]}
        raise DemoExecutionError(
            "execution_in_progress",
            "This paper position already has a demo execution claim in progress.",
            409, execution_id=claim.get("execution_id"),
        )
    execution_id = claim["execution_id"]
    started = time.time()
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "execution_id": execution_id,
        "paper_run_id": open_run_id,
        "paper_position_id": pid,
        "paper_ledger_seq": source.get("paper_ledger_seq"),
        "environment": ENVIRONMENT,
        "actor": actor,
        "idempotency_key": key,
        "request": request_body,
        "started_at": started,
    }
    preview: dict[str, Any] = {}
    dispatch: dict[str, Any] = {}
    execution_result: dict[str, Any] = {}
    readback_record: dict[str, Any] = {}

    def _dispatch_value(key: str) -> Any:
        value = dispatch.get(key)
        if value is not None:
            return value
        return execution_result.get(key)

    error: dict[str, Any] | None = None
    error_status = 409
    status = "refused"
    try:
        order = {
            "environment": ENVIRONMENT,
            "symbol": source["symbol"],
            "side": source["side"],
            "volume": source["volume"],
            "stop_loss": source["stop_loss"],
            "take_profit": source["take_profit"],
        }
        preview = dict(preview_fn(order))
        ticket_id = str(preview.get("ticket_id") or preview.get("ticket") or "")
        action_digest = str(preview.get("action_digest") or "")
        if not ticket_id or not action_digest:
            raise DemoExecutionError(
                "preview_invalid", "trade path preview returned no bound ticket", 502,
            )
        dispatch = dict(confirm_fn(
            ticket_id, expected_action_digest=action_digest,
            approve=False, actor=actor,
        ))
        nested = dispatch.get("execution")
        execution_result = dict(nested) if isinstance(nested, Mapping) else {}
        status = "dispatched" if dispatch.get("dispatched") else "refused"
        if status != "dispatched":
            error = {
                "code": "dispatch_not_confirmed",
                "detail": "Cloud dispatch did not confirm a broker fill",
            }
        position = dispatch.get("position") or {}
        position_ticket = position.get("ticket") if isinstance(position, Mapping) else None
        try:
            position_ticket_int = int(position_ticket) if position_ticket is not None else None
        except (TypeError, ValueError):
            position_ticket_int = None
        try:
            raw_readback = dict(readback_fn(source["symbol"], position_ticket_int))
            readback_record = raw_readback
        except Exception as exc:
            readback_record = {
                "ok": False,
                "source": "mt5_bridge_positions_readback",
                "checked_at": time.time(),
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }
    except DemoExecutionError as exc:
        status = "refused"
        error_status = exc.status_code
        error = {"code": exc.code, "detail": exc.message}
    except Exception as exc:
        status = "refused"
        error_status = int(getattr(exc, "status", 0) or getattr(exc, "status_code", 0) or 502)
        code = str(getattr(exc, "code", "") or "demo_execution_failed")
        detail = str(getattr(exc, "detail", "") or getattr(exc, "message", "") or str(exc))[:600]
        error = {"code": code, "detail": detail}
    finished = time.time()
    readback_ok = bool(readback_record.get("ok")) if status == "dispatched" else False
    base.update({
        "status": status,
        "ticket_id": preview.get("ticket_id") or preview.get("ticket"),
        "action_digest": preview.get("action_digest"),
        "approval_id": preview.get("approval_id"),
        "approval_required": preview.get("approval_required"),
        "preview": preview.get("preview"),
        "trace_id": _dispatch_value("trace_id"),
        "core_approval": _dispatch_value("core_approval"),
        "approval_consumed": _dispatch_value("approval_consumed"),
        "execution_lease_id": _dispatch_value("execution_lease_id"),
        "executor_identity": _dispatch_value("executor_identity"),
        "fill": _dispatch_value("fill"),
        "position": _dispatch_value("position"),
        "positions_after": _dispatch_value("positions_after"),
        "protection": _dispatch_value("protection"),
        "broker_response": _dispatch_value("broker_response"),
        "dispatch": dispatch,
        "readback": readback_record,
        "readback_verified": readback_ok,
        "error": error,
        "finished_at": finished,
    })
    stored, _new = execution_ledger.record(
        execution_id=execution_id, paper_run_id=open_run_id,
        paper_position_id=pid, idempotency_key=key,
        request_sha256=request_sha, status=status, payload=base,
        created_at=finished,
    )
    result = {**stored["payload"], "duplicate": False, "ledger": stored["ledger"]}
    if status != "dispatched":
        raise DemoExecutionError(
            str((error or {}).get("code") or "demo_execution_refused"),
            str((error or {}).get("detail") or "Demo execution was refused"),
            error_status,
            execution_id=execution_id, execution=result,
        )
    return result


__all__ = [
    "CONTRACT", "DemoExecutionError", "DemoExecutionLedger",
    "default_execution_ledger_path", "execute_paper_demo",
]
