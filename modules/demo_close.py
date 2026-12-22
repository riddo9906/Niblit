"""Bridge one open demo MT5 position to a governed close and readback.

This module never talks to the broker directly. It resolves the open demo
execution, binds an exact close ticket to a single-use Core approval, sends the
close through Cloud's governed flatten route under the opening trace, and reads
the position state back from the broker. A durable single-attempt claim and an
append-only hash-chained ledger record every attempt.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

CONTRACT = "niblit.demo-close/1"
ENVIRONMENT = "demo"
TOOL_NAME = "mt5.position_close"
GENESIS_HASH = "0" * 64
_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,120}$")


class DemoCloseError(Exception):
    def __init__(self, code: str, message: str = "", status_code: int = 409,
                 *, close_id: str | None = None,
                 close: Mapping[str, Any] | None = None) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status_code = int(status_code)
        self.close_id = close_id
        self.close = dict(close) if isinstance(close, Mapping) else None


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def default_close_ledger_path(base: str | Path | None = None) -> Path:
    explicit = (os.environ.get("NIBLIT_DEMO_CLOSE_LEDGER") or "").strip()
    if explicit:
        return Path(explicit)
    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "outputs")
    return Path(base) / "demo_closes.sqlite3"


class DemoCloseLedger:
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
                CREATE TABLE IF NOT EXISTS demo_close_claims (
                    position_ticket TEXT PRIMARY KEY,
                    close_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS demo_closes (
                    seq INTEGER PRIMARY KEY,
                    close_id TEXT NOT NULL UNIQUE,
                    execution_id TEXT NOT NULL,
                    position_ticket TEXT NOT NULL UNIQUE,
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
            "close_id": row["close_id"],
            "execution_id": row["execution_id"],
            "position_ticket": row["position_ticket"],
            "idempotency_key": row["idempotency_key"],
            "created_at": float(row["created_at"]),
            "status": row["status"],
            "request_sha256": row["request_sha256"],
            "payload_sha256": hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
        }

    @classmethod
    def _entry_hash(cls, previous_hash: str, row: Mapping[str, Any]) -> str:
        return _digest({"previous_hash": previous_hash, **cls._entry_body(row)})

    def get(self, close_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_closes WHERE close_id=?", (close_id,)
            ).fetchone()
        return self._row_payload(row) if row is not None else None

    def get_by_position(self, position_ticket: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_closes WHERE position_ticket=?", (str(position_ticket),)
            ).fetchone()
        return self._row_payload(row) if row is not None else None

    def get_claim(self, position_ticket: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM demo_close_claims WHERE position_ticket=?",
                (str(position_ticket),),
            ).fetchone()
        return dict(row) if row is not None else None

    def claim(self, *, position_ticket: str, close_id: str,
              idempotency_key: str) -> tuple[dict[str, Any], bool]:
        stamp = time.time()
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM demo_close_claims WHERE position_ticket=?",
                (str(position_ticket),),
            ).fetchone()
            if existing is not None:
                return dict(existing), False
            key_row = connection.execute(
                "SELECT * FROM demo_close_claims WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if key_row is not None:
                raise DemoCloseError(
                    "idempotency_conflict",
                    "idempotency_key already belongs to a different demo close",
                    409,
                )
            connection.execute(
                "INSERT INTO demo_close_claims(position_ticket,close_id,"
                "idempotency_key,created_at) VALUES(?,?,?,?)",
                (str(position_ticket), close_id, idempotency_key, stamp),
            )
        return {"position_ticket": str(position_ticket), "close_id": close_id,
                "idempotency_key": idempotency_key, "created_at": stamp}, True

    def record(self, *, close_id: str, execution_id: str, position_ticket: str,
               idempotency_key: str, request_sha256: str, status: str,
               payload: Mapping[str, Any], created_at: float | None = None
               ) -> tuple[dict[str, Any], bool]:
        payload_json = _canonical(dict(payload))
        stamp = float(created_at if created_at is not None else time.time())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM demo_closes WHERE position_ticket=?",
                (str(position_ticket),),
            ).fetchone()
            if existing is not None:
                if existing["request_sha256"] != request_sha256:
                    raise DemoCloseError(
                        "idempotency_conflict",
                        "position ticket already has a different demo close record",
                        409,
                    )
                return self._row_payload(existing), False
            existing_id = connection.execute(
                "SELECT * FROM demo_closes WHERE close_id=?", (close_id,)
            ).fetchone()
            if existing_id is not None:
                return self._row_payload(existing_id), False
            key_row = connection.execute(
                "SELECT * FROM demo_closes WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if key_row is not None:
                raise DemoCloseError(
                    "idempotency_conflict",
                    "idempotency_key already belongs to a different demo close",
                    409,
                )
            last = connection.execute(
                "SELECT seq, entry_hash FROM demo_closes ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            seq = 1 if last is None else int(last["seq"]) + 1
            previous_hash = GENESIS_HASH if last is None else last["entry_hash"]
            row = {
                "seq": seq,
                "close_id": close_id,
                "execution_id": execution_id,
                "position_ticket": str(position_ticket),
                "idempotency_key": idempotency_key,
                "created_at": stamp,
                "status": status,
                "request_sha256": request_sha256,
                "payload": payload_json,
                "previous_hash": previous_hash,
            }
            row["entry_hash"] = self._entry_hash(previous_hash, row)
            connection.execute(
                "INSERT INTO demo_closes(seq,close_id,execution_id,position_ticket,"
                "idempotency_key,created_at,status,request_sha256,payload,previous_hash,"
                "entry_hash) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (row["seq"], row["close_id"], row["execution_id"],
                 row["position_ticket"], row["idempotency_key"], row["created_at"],
                 row["status"], row["request_sha256"], row["payload"],
                 row["previous_hash"], row["entry_hash"]),
            )
        stored = self.get(close_id)
        assert stored is not None
        return stored, True

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        try:
            count = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            count = 20
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM demo_closes ORDER BY seq DESC LIMIT ?", (count,)
            ).fetchall()
        summaries: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = {}
            request = payload.get("request") or {}
            approved = payload.get("approved_ticket") or {}
            readback = payload.get("readback") or {}
            summaries.append({
                "seq": int(row["seq"]),
                "close_id": row["close_id"],
                "created_at": float(row["created_at"]),
                "execution_id": row["execution_id"],
                "position_ticket": row["position_ticket"],
                "paper_position_id": payload.get("paper_position_id"),
                "status": payload.get("status") or row["status"],
                "symbol": request.get("symbol") or approved.get("symbol"),
                "side": request.get("side") or approved.get("side"),
                "volume": request.get("volume") or approved.get("volume"),
                "price": request.get("price") or approved.get("price"),
                "trace_id": payload.get("trace_id"),
                "fill": payload.get("fill"),
                "closed": bool(payload.get("closed")),
                "position_state": payload.get("position_state"),
                "readback_verified": bool(payload.get("readback_verified")),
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
                "SELECT * FROM demo_closes ORDER BY seq ASC"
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


def _default_adapter_get(path: str) -> dict[str, Any]:
    from . import trade_path
    return trade_path._adapter_get(path)


def _default_readback(symbol: str, position_ticket: int | None) -> dict[str, Any]:
    from .mt5_bridge import MT5Bridge
    return MT5Bridge().trade_readback(symbol, position_ticket=position_ticket)


def _default_issue_approval(action: Mapping[str, Any], workspace: str) -> dict[str, Any]:
    from . import approval_authority, trade_path
    return approval_authority.issue_approval(
        principal_id=trade_path.PRINCIPAL,
        tool_name=TOOL_NAME,
        workspace_root=workspace,
        action=dict(action),
        ttl_seconds=trade_path.DEFAULT_TICKET_TTL_SECONDS,
        preview=dict(action),
    )


def _default_approve_and_consume(record: Mapping[str, Any], action: Mapping[str, Any],
                                 workspace: str) -> None:
    from . import approval_authority, trade_path
    approval_id = str(record["approval_id"])
    approval_authority.approve_approval(
        approval_id=approval_id,
        principal_id=trade_path.PRINCIPAL,
        tool_name=TOOL_NAME,
        workspace_root=workspace,
        action=dict(action),
        approved_by="trade-path-demo-no-approval",
        approver_role=trade_path.APPROVER_ROLE,
        channel=trade_path.CHANNEL,
    )
    approval_authority.consume_approval(
        approval_id=approval_id,
        principal_id=trade_path.PRINCIPAL,
        tool_name=TOOL_NAME,
        workspace_root=workspace,
        action=dict(action),
    )


def _default_issue_executor_approval(ticket_payload: Mapping[str, Any], trace_id: str) -> dict[str, Any]:
    from . import executor_api
    return executor_api.issue_approval(
        ticket_payload=dict(ticket_payload), trace_id=trace_id, ttl_seconds=120,
    )


def _default_flatten(body: Mapping[str, Any]) -> dict[str, Any]:
    from . import trade_path
    return trade_path._cloud_post("/trading/governed/flatten", dict(body))


def _resolve_execution(execution_ledger: Any, *, execution_id: str | None,
                       position_ticket: int | None) -> dict[str, Any]:
    eid = str(execution_id or "").strip()
    if eid:
        found = execution_ledger.get(eid)
        if found is None:
            raise DemoCloseError("demo_execution_not_found", f"no demo execution {eid}", 404)
        payload = found.get("payload") or {}
        if payload.get("status") != "dispatched":
            raise DemoCloseError("demo_execution_not_open",
                                 f"demo execution {eid} was not dispatched", 409)
        position = payload.get("position") or {}
        try:
            ticket = int(position.get("ticket"))
        except (TypeError, ValueError) as exc:
            raise DemoCloseError("demo_execution_invalid",
                                 "demo execution has no broker position ticket", 409) from exc
        if position_ticket is not None and int(position_ticket) != ticket:
            raise DemoCloseError("position_mismatch",
                                 f"demo execution {eid} belongs to position {ticket}", 409)
        symbol = str((payload.get("request") or {}).get("symbol") or "").strip()
        trace_id = str(payload.get("trace_id") or "").strip()
        if not symbol or not trace_id:
            raise DemoCloseError("demo_execution_invalid",
                                 "demo execution has no symbol or opening trace", 409)
        try:
            volume = float(position.get("volume"))
        except (TypeError, ValueError):
            volume = None
        return {
            "execution_id": eid, "position_ticket": ticket, "symbol": symbol,
            "trace_id": trace_id, "volume": volume,
            "paper_position_id": payload.get("paper_position_id"),
            "paper_run_id": payload.get("paper_run_id"),
            "executor_identity": payload.get("executor_identity"),
        }
    if position_ticket is None:
        raise DemoCloseError("position_required",
                             "execution_id or position_ticket is required", 422)
    try:
        wanted = int(position_ticket)
    except (TypeError, ValueError) as exc:
        raise DemoCloseError("position_required",
                             "position_ticket must be an integer", 422) from exc
    for row in execution_ledger.recent(100):
        if row.get("status") != "dispatched":
            continue
        position = row.get("position") or {}
        try:
            ticket = int(position.get("ticket"))
        except (TypeError, ValueError):
            continue
        if ticket != wanted:
            continue
        trace_id = str(row.get("trace_id") or "").strip()
        symbol = str(row.get("symbol") or "").strip()
        if not trace_id or not symbol:
            continue
        return {
            "execution_id": str(row.get("execution_id") or ""),
            "position_ticket": ticket, "symbol": symbol, "trace_id": trace_id,
            "volume": row.get("volume"),
            "paper_position_id": row.get("paper_position_id"),
            "paper_run_id": row.get("paper_run_id"),
            "executor_identity": None,
        }
    raise DemoCloseError("demo_execution_not_found",
                         f"no dispatched demo execution for position {wanted}", 404)


def execute_demo_close(
    *, execution_id: str | None = None, position_ticket: int | None = None,
    idempotency_key: str | None = None, actor: str = "local-operator",
    execution_ledger: Any | None = None, close_ledger: DemoCloseLedger | None = None,
    adapter_get: Callable[[str], Mapping[str, Any]] | None = None,
    readback: Callable[[str, int | None], Mapping[str, Any]] | None = None,
    issue_approval: Callable[[Mapping[str, Any], str], Mapping[str, Any]] | None = None,
    approve_and_consume: Callable[[Mapping[str, Any], Mapping[str, Any], str], None] | None = None,
    issue_executor_approval: Callable[[Mapping[str, Any], str], Mapping[str, Any]] | None = None,
    flatten: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Close one open demo position through Core and Cloud and read it back."""
    if execution_ledger is None:
        from .demo_execution import DemoExecutionLedger, default_execution_ledger_path
        execution_ledger = DemoExecutionLedger(default_execution_ledger_path())
    close_ledger = close_ledger or DemoCloseLedger(default_close_ledger_path())
    key = str(idempotency_key or "").strip() or ("close-" + uuid.uuid4().hex[:16])
    if not _KEY_RE.fullmatch(key):
        raise DemoCloseError("idempotency_key_invalid",
                             "idempotency_key must be 8..120 safe characters", 422)
    get_adapter = adapter_get or _default_adapter_get
    readback_fn = readback or _default_readback
    issue_fn = issue_approval or _default_issue_approval
    approve_fn = approve_and_consume or _default_approve_and_consume
    executor_issue_fn = issue_executor_approval or _default_issue_executor_approval
    flatten_fn = flatten or _default_flatten

    source = _resolve_execution(
        execution_ledger, execution_id=execution_id, position_ticket=position_ticket,
    )
    ticket = int(source["position_ticket"])
    existing = close_ledger.get_by_position(str(ticket))
    if existing is not None:
        payload = existing["payload"]
        if payload.get("status") == "closed":
            return {**payload, "duplicate": True, "ledger": existing["ledger"]}
        raise DemoCloseError(
            "already_attempted",
            "This demo position already has a failed close attempt.",
            409, close_id=payload.get("close_id"),
            close={**payload, "ledger": existing["ledger"]},
        )

    request_body = {
        "execution_id": source["execution_id"],
        "position_ticket": ticket,
        "environment": ENVIRONMENT,
        "symbol": source["symbol"],
        "trace_id": source["trace_id"],
        "idempotency_key": key,
    }
    request_sha = _digest(request_body)
    close_id = "close-" + uuid.uuid4().hex[:16]
    claim, created = close_ledger.claim(
        position_ticket=str(ticket), close_id=close_id, idempotency_key=key,
    )
    if not created:
        existing = close_ledger.get_by_position(str(ticket))
        if existing is not None:
            payload = existing["payload"]
            if payload.get("status") == "closed":
                return {**payload, "duplicate": True, "ledger": existing["ledger"]}
        raise DemoCloseError("close_in_progress",
                             "This demo position already has a close claim in progress.",
                             409, close_id=claim.get("close_id"))
    close_id = claim["close_id"]
    started = time.time()
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "close_id": close_id,
        "execution_id": source["execution_id"],
        "position_ticket": ticket,
        "paper_position_id": source.get("paper_position_id"),
        "paper_run_id": source.get("paper_run_id"),
        "trace_id": source["trace_id"],
        "environment": ENVIRONMENT,
        "actor": actor,
        "idempotency_key": key,
        "request": request_body,
        "started_at": started,
    }
    account_id = ""
    approved_ticket: dict[str, Any] = {}
    core_approval: dict[str, Any] = {}
    flatten_result: dict[str, Any] = {}
    readback_record: dict[str, Any] = {}
    error: dict[str, Any] | None = None
    error_status = 409
    status = "refused"
    closed = False
    try:
        account = dict(get_adapter("/v1/account"))
        classification = str(account.get("classification") or "").strip().upper()
        if classification != "DEMO":
            raise DemoCloseError(
                "account_class_mismatch",
                f"demo close requires a DEMO adapter account; adapter reports {classification or 'UNKNOWN'}.",
                409,
            )
        account_id = str(account.get("account") or "").strip()
        if not account_id:
            raise DemoCloseError("adapter_unavailable", "Adapter account identity unavailable", 503)
        executing_identity = "mt5-trade:" + account_id
        stored_identity = str(source.get("executor_identity") or "").strip()
        if stored_identity and stored_identity != executing_identity:
            raise DemoCloseError("executor_identity_mismatch",
                                 "Executor identity changed since the demo open.", 409)
        positions_payload = dict(get_adapter("/v1/positions"))
        positions = positions_payload.get("positions")
        if not isinstance(positions, list):
            raise DemoCloseError("adapter_unavailable", "Adapter positions list unavailable", 503)
        position = next((item for item in positions
                         if int(item.get("ticket", -1)) == ticket), None)
        if position is None:
            raise DemoCloseError("position_not_open",
                                 f"demo position {ticket} is not open on the adapter.", 409)
        symbol = str(position.get("symbol") or "").strip()
        if not symbol or symbol != source["symbol"]:
            raise DemoCloseError("position_changed",
                                 f"demo position {ticket} symbol does not match the opening execution.", 409)
        try:
            position_type = int(position.get("type"))
            volume = float(position.get("volume"))
        except (TypeError, ValueError) as exc:
            raise DemoCloseError("position_invalid",
                                 "demo position has no valid type or volume.", 409) from exc
        if position_type not in (0, 1) or not math.isfinite(volume) or volume <= 0:
            raise DemoCloseError("position_invalid",
                                 "demo position type or volume is invalid.", 409)
        source_volume = source.get("volume")
        if source_volume is not None:
            try:
                source_volume = float(source_volume)
            except (TypeError, ValueError):
                source_volume = None
        if source_volume is not None and abs(source_volume - volume) > 1e-6:
            raise DemoCloseError("position_changed",
                                 "demo position volume changed since the opening execution.", 409)
        tick = dict(get_adapter(f"/v1/tick/{symbol}"))
        if not bool(tick.get("fresh")):
            raise DemoCloseError("quote_stale",
                                 f"{symbol} quote is stale or invalid; no close approval created.", 409)
        bid = float(tick.get("bid") or 0.0)
        ask = float(tick.get("ask") or 0.0)
        if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0 and ask >= bid):
            raise DemoCloseError("quote_stale", f"{symbol} tick is not usable.", 409)
        side = "sell" if position_type == 0 else "buy"
        price = bid if position_type == 0 else ask
        approved_ticket = {
            "symbol": symbol.upper(),
            "side": side,
            "volume": volume,
            "price": float(price),
            "sl": None,
            "tp": None,
            "executing_identity": executing_identity,
        }
        action = {
            "tool": TOOL_NAME,
            "environment": ENVIRONMENT,
            "symbol": approved_ticket["symbol"],
            "side": side,
            "volume": volume,
            "price": float(price),
            "position_ticket": ticket,
            "position_type": position_type,
            "trace_id": source["trace_id"],
            "execution_id": source["execution_id"],
            "executing_identity": executing_identity,
            "account_identity": account_id,
        }
        workspace = "mt5-trade:demo"
        from . import approval_authority, executor_api, trade_path
        try:
            record = dict(issue_fn(action, workspace))
            approve_fn(record, action, workspace)
        except approval_authority.ApprovalAuthorityError as exc:
            raise DemoCloseError(exc.code, exc.detail, 409) from exc
        try:
            core_approval = dict(executor_issue_fn(approved_ticket, source["trace_id"]))
        except executor_api.ExecutorAuthorityError as exc:
            raise DemoCloseError(exc.code, exc.detail, 409) from exc
        cloud_body = {
            "environment": ENVIRONMENT,
            "approval_id": core_approval["approval_id"],
            "trace_id": source["trace_id"],
            "symbol": symbol,
            "position_ticket": ticket,
            "position_type": position_type,
            "volume": volume,
            "ticket": approved_ticket,
            "actor": str(actor)[:80],
        }
        try:
            flatten_result = dict(flatten_fn(cloud_body))
        except trade_path.TradePathError as exc:
            raise DemoCloseError(exc.code, exc.detail, exc.status) from exc
        closed = flatten_result.get("closed") is True
        if closed:
            status = "closed"
        else:
            error = {"code": "flatten_not_confirmed",
                     "detail": "Cloud did not confirm the demo position is flat."}
        try:
            readback_record = dict(readback_fn(symbol, ticket))
        except Exception as exc:
            readback_record = {
                "ok": False,
                "source": "mt5_bridge_positions_readback",
                "checked_at": time.time(),
                "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            }
    except DemoCloseError as exc:
        error_status = exc.status_code
        error = {"code": exc.code, "detail": exc.message}
    except Exception as exc:
        error_status = int(getattr(exc, "status", 0) or getattr(exc, "status_code", 0) or 502)
        code = str(getattr(exc, "code", "") or "demo_close_failed")
        detail = str(getattr(exc, "detail", "") or getattr(exc, "message", "") or str(exc))[:600]
        error = {"code": code, "detail": detail}
    finished = time.time()
    remaining = readback_record.get("matched_count") if status == "closed" else None
    readback_verified = bool(
        status == "closed"
        and readback_record.get("terminal_connected") is True
        and str(readback_record.get("environment") or "").lower() == "demo"
        and remaining == 0
        and str(readback_record.get("account_identity") or "") == account_id
    )
    position_state = flatten_result.get("position_state") or (
        "flat" if closed and readback_verified else "unknown"
    )
    base.update({
        "status": status,
        "closed": bool(closed),
        "position_state": position_state,
        "account_identity": account_id or None,
        "approved_ticket": approved_ticket or None,
        "core_approval": core_approval or None,
        "flatten": flatten_result or None,
        "fill": {"price": flatten_result.get("price"), "order": flatten_result.get("order"),
                 "deal": flatten_result.get("deal"), "retcode": flatten_result.get("retcode")}
            if flatten_result else None,
        "positions_after_flatten": flatten_result.get("positions_after_flatten"),
        "readback": readback_record,
        "readback_verified": readback_verified,
        "readback_remaining_count": remaining,
        "error": error,
        "finished_at": finished,
    })
    stored, _new = close_ledger.record(
        close_id=close_id, execution_id=source["execution_id"],
        position_ticket=str(ticket), idempotency_key=key,
        request_sha256=request_sha, status=status, payload=base,
        created_at=finished,
    )
    result = {**stored["payload"], "duplicate": False, "ledger": stored["ledger"]}
    if status != "closed":
        raise DemoCloseError(
            str((error or {}).get("code") or "demo_close_refused"),
            str((error or {}).get("detail") or "Demo close was refused"),
            error_status, close_id=close_id, close=result,
        )
    return result


__all__ = [
    "CONTRACT", "DemoCloseError", "DemoCloseLedger", "TOOL_NAME",
    "default_close_ledger_path", "execute_demo_close",
]
