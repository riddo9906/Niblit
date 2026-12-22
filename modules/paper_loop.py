"""One-call paper trading loop: data -> Lean evaluation -> fresh MT5 quote -> Cloud simulator -> durable proof.

This module is the Core-side orchestrator for the paper lane only. It never
submits a broker order and never exposes a live path. Every completed or refused
attempt is appended to a local SQLite hash chain so the proof survives restarts.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

CONTRACT = "niblit.paper-loop/1"
SYMBOL = "EURUSDm"
TIMEFRAME = "5m"
MAX_VOLUME = 0.10
DEFAULT_BAR_COUNT = 500
DEFAULT_SPLIT = "holdout"
GENESIS_HASH = "0" * 64
EVALUATION_CONTRACT = "niblit.lean-evaluation/1"
SIM_ENVIRONMENT = "niblit-local-simulation"


def _canonical(document: Any) -> str:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(document: Any) -> str:
    return hashlib.sha256(_canonical(document).encode("utf-8")).hexdigest()


def _finite(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value))


ATR_PERIOD = 14
VOLATILITY_MEASURE = "atr14_5m"


def atr_price_from_bars(bars: Sequence[Mapping[str, Any]], period: int = ATR_PERIOD) -> float | None:
    """Simple average true range over the last closed bars, in quote-price units."""
    if not isinstance(bars, Sequence) or period < 1 or len(bars) < period + 1:
        return None
    ranges: list[float] = []
    for index in range(len(bars) - period, len(bars)):
        bar = bars[index]
        previous = bars[index - 1]
        if not isinstance(bar, Mapping) or not isinstance(previous, Mapping):
            return None
        high, low, prev_close = bar.get("high"), bar.get("low"), previous.get("close")
        if not (_finite(high) and _finite(low) and _finite(prev_close)):
            return None
        high_f, low_f, prev_f = float(high), float(low), float(prev_close)
        if high_f < low_f:
            return None
        ranges.append(max(high_f - low_f, abs(high_f - prev_f), abs(low_f - prev_f)))
    if not ranges:
        return None
    value = sum(ranges) / len(ranges)
    return value if _finite(value) and value > 0 else None


def volatility_fields_from_bars(bars: Sequence[Mapping[str, Any]], source: Any = None) -> dict[str, Any]:
    """Deterministic volatility inputs sent to the pre-trade risk engine."""
    atr = atr_price_from_bars(bars)
    last = bars[-1] if isinstance(bars, Sequence) and bars else None
    observed = last.get("timestamp") if isinstance(last, Mapping) else None
    return {
        "volatility_atr_price": atr,
        "volatility_measure": VOLATILITY_MEASURE,
        "volatility_source": f"closed_bars:{source or 'unknown'}",
        "volatility_observed_at": float(observed) if _finite(observed) else None,
    }




class PaperLoopError(RuntimeError):
    """A refused or failed paper-loop attempt with a machine-readable code."""

    def __init__(self, code: str, message: str = "", status_code: int = 409,
                 * , run_id: str | None = None) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = str(message)
        self.status_code = int(status_code)
        self.run_id = run_id
        self.ledger: dict[str, Any] | None = None


# ── durable append-only proof ledger ────────────────────────────────────────
def default_ledger_path(base: str | Path | None = None) -> Path:
    explicit = (os.environ.get("NIBLIT_PAPER_LOOP_LEDGER") or "").strip()
    if explicit:
        return Path(explicit)
    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "outputs")
    return Path(base) / "paper_runs.sqlite3"


class PaperRunLedger:
    """Append-only SQLite ledger with a SHA-256 hash chain over canonical rows."""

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
                CREATE TABLE IF NOT EXISTS paper_runs (
                    seq INTEGER PRIMARY KEY,
                    run_id TEXT NOT NULL UNIQUE,
                    idempotency_key TEXT NOT NULL UNIQUE,
                    created_at REAL NOT NULL,
                    symbol TEXT NOT NULL,
                    timeframe TEXT NOT NULL,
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
            "run_id": row["run_id"],
            "idempotency_key": row["idempotency_key"],
            "created_at": float(row["created_at"]),
            "symbol": row["symbol"],
            "timeframe": row["timeframe"],
            "status": row["status"],
            "request_sha256": row["request_sha256"],
            "payload_sha256": hashlib.sha256(payload_json.encode("utf-8")).hexdigest(),
        }

    @classmethod
    def _entry_hash(cls, previous_hash: str, row: Mapping[str, Any]) -> str:
        return _digest({"previous_hash": previous_hash, **cls._entry_body(row)})

    def get(self, run_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM paper_runs WHERE run_id=?", (run_id,)).fetchone()
        return self._row_payload(row) if row is not None else None

    def get_by_idempotency_key(self, key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM paper_runs WHERE idempotency_key=?", (key,)
            ).fetchone()
        return self._row_payload(row) if row is not None else None

    def recent(self, limit: int = 20) -> list[dict[str, Any]]:
        """Newest-first summaries of stored paper runs for the Market Desk."""
        try:
            count = max(1, min(int(limit), 100))
        except (TypeError, ValueError):
            count = 20
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT * FROM paper_runs ORDER BY seq DESC LIMIT ?", (count,)
            ).fetchall()
        summaries: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                payload = {}
            request = payload.get("request") or {}
            result = payload.get("result") or {}
            simulation = payload.get("simulation") or {}
            permit = simulation.get("permit") or {}
            summaries.append({
                "seq": int(row["seq"]),
                "run_id": row["run_id"],
                "created_at": float(row["created_at"]),
                "operation": payload.get("operation") or "run",
                "status": payload.get("status") or row["status"],
                "symbol": row["symbol"],
                "timeframe": row["timeframe"],
                "side": request.get("side"),
                "volume": request.get("volume"),
                "stop_loss": request.get("stop_loss"),
                "take_profit": request.get("take_profit"),
                "position_id": request.get("position_id") or result.get("position_id"),
                "permit_reasons": result.get("permit_reasons") or [],
                "fill_price": result.get("fill_price") or result.get("entry_price"),
                "exit_price": result.get("exit_price"),
                "last_mark": result.get("last_mark"),
                "realized_pnl": result.get("realized_pnl"),
                "unrealized_pnl": result.get("unrealized_pnl"),
                "close_reason": result.get("close_reason"),
                "volatility_points": permit.get("volatility_points"),
                "error": payload.get("error"),
                "ledger": {
                    "seq": int(row["seq"]),
                    "entry_hash": row["entry_hash"],
                    "previous_hash": row["previous_hash"],
                },
            })
        return summaries


    def position_runs(self, position_id: str, limit: int = 50) -> list[dict[str, Any]]:
        """Newest-first ledger records that mention one paper position id."""
        pid = str(position_id or "").strip()
        if not pid:
            return []
        try:
            count = max(1, min(int(limit), 200))
        except (TypeError, ValueError):
            count = 50
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM paper_runs ORDER BY seq DESC").fetchall()
        found: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload"])
            except (TypeError, ValueError):
                continue
            request = payload.get("request") or {}
            result = payload.get("result") or {}
            values = {str(request.get("position_id") or ""), str(result.get("position_id") or "")}
            if pid in values:
                found.append(self._row_payload(row))
                if len(found) >= count:
                    break
        return found

    def record(self, *, run_id: str, idempotency_key: str, request_sha256: str,
               symbol: str, timeframe: str, status: str, payload: Mapping[str, Any],
               created_at: float | None = None) -> tuple[dict[str, Any], bool]:
        """Append one run. Returns (record, created). Duplicate keys are idempotent."""
        payload_json = _canonical(dict(payload))
        stamp = float(created_at if created_at is not None else time.time())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM paper_runs WHERE idempotency_key=?", (idempotency_key,)
            ).fetchone()
            if existing is not None:
                if existing["request_sha256"] != request_sha256:
                    raise PaperLoopError(
                        "idempotency_conflict",
                        "idempotency_key already belongs to a different paper request",
                        409,
                    )
                return self._row_payload(existing), False
            existing_run = connection.execute(
                "SELECT * FROM paper_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if existing_run is not None:
                return self._row_payload(existing_run), False
            last = connection.execute(
                "SELECT seq, entry_hash FROM paper_runs ORDER BY seq DESC LIMIT 1"
            ).fetchone()
            seq = 1 if last is None else int(last["seq"]) + 1
            previous_hash = GENESIS_HASH if last is None else last["entry_hash"]
            row = {
                "seq": seq,
                "run_id": run_id,
                "idempotency_key": idempotency_key,
                "created_at": stamp,
                "symbol": symbol,
                "timeframe": timeframe,
                "status": status,
                "request_sha256": request_sha256,
                "payload": payload_json,
                "previous_hash": previous_hash,
            }
            row["entry_hash"] = self._entry_hash(previous_hash, row)
            connection.execute(
                "INSERT INTO paper_runs(seq,run_id,idempotency_key,created_at,symbol,timeframe,"
                "status,request_sha256,payload,previous_hash,entry_hash) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (row["seq"], row["run_id"], row["idempotency_key"], row["created_at"],
                 row["symbol"], row["timeframe"], row["status"], row["request_sha256"],
                 row["payload"], row["previous_hash"], row["entry_hash"]),
            )
        stored = self.get(run_id)
        assert stored is not None
        return stored, True

    def verify_chain(self) -> dict[str, Any]:
        with self._connect() as connection:
            rows = connection.execute("SELECT * FROM paper_runs ORDER BY seq ASC").fetchall()
        previous = GENESIS_HASH
        broken_at: int | None = None
        for expected_seq, row in enumerate(rows, start=1):
            body = self._entry_body(row)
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


# ── dependency defaults ─────────────────────────────────────────────────────
def default_bars_fetcher(symbol: str, timeframe: str, bar_count: int) -> dict[str, Any]:
    from . import market_api

    return market_api.fetch_bars(symbol, source="mt5", timeframe=timeframe, bars=bar_count)


def default_evaluation_runner(bars: Sequence[Mapping[str, Any]], *, symbol: str,
                              timeframe: str, split: str, parameters: Mapping[str, Any],
                              actor: str, timeout: float) -> dict[str, Any]:
    from .evaluation_jobs import (
        COMPLETED, TERMINAL, EvaluationJobStore, default_store_path,
    )

    store = EvaluationJobStore(default_store_path())
    try:
        job = store.submit(
            symbol=symbol, timeframe=timeframe, candles=bars, split=split,
            parameters=dict(parameters), source="mt5:closed_bars_only", requested_by=actor,
        )
    except Exception as exc:
        raise PaperLoopError("evaluation_rejected", str(exc)[:600], 422) from exc
    job_id = str(job["job_id"])
    deadline = time.monotonic() + max(1.0, float(timeout))
    while True:
        status = store.status(job_id)
        state = str(status.get("state") or "")
        if state in TERMINAL:
            if state != COMPLETED:
                message = f"{state}: {status.get('error') or 'evaluation did not complete'}"
                raise PaperLoopError("evaluation_failed", message[:600], 503)
            try:
                results = store.results(job_id)
            except Exception as exc:
                raise PaperLoopError("evaluation_failed", str(exc)[:600], 503) from exc
            result = results.get("result")
            return {
                "job_id": job_id,
                "state": state,
                "dataset_sha256": results.get("dataset_sha256"),
                "result_sha256": results.get("result_sha256"),
                "result": result if isinstance(result, dict) else {},
                "created_at": results.get("created_at"),
                "finished_at": results.get("finished_at"),
                "job_symbol": status.get("symbol"),
                "job_timeframe": status.get("timeframe"),
                "job_split": status.get("split"),
                "job_source": status.get("source"),
            }
        if time.monotonic() >= deadline:
            try:
                store.cancel(job_id)
            except Exception:
                pass
            raise PaperLoopError(
                "evaluation_timeout", f"{job_id} did not complete within {timeout:.0f}s", 504
            )
        time.sleep(0.1)


def default_quote_provider(symbol: str) -> dict[str, Any]:
    """Fetch a fresh tick from Core's bound MT5 bridge; never invent a quote."""
    from . import market_api
    from .mt5_bridge import LOCK, MT5Unavailable

    try:
        trading = market_api._trading()
        adapter = (getattr(trading, "adapters", {}) or {}).get("mt5")
        bridge = getattr(adapter, "bridge", None)
        if bridge is None:
            raise PaperLoopError("quote_unavailable", "MT5 bridge is not bound in Core", 503)
        with LOCK:
            api, account, _terminal = bridge.connect()
            deadline = time.monotonic() + 5.0
            last: dict[str, Any] = {}
            while time.monotonic() < deadline:
                last = bridge.tick(api, symbol, account) or {}
                if last.get("fresh"):
                    break
                time.sleep(0.2)
        if not last.get("fresh"):
            raise PaperLoopError(
                "stale_quote",
                "MT5 tick did not advance within the freshness window: "
                + json.dumps({k: last.get(k) for k in ("fresh", "age_seconds", "valid")}, sort_keys=True),
                409,
            )
        bid = last.get("bid")
        ask = last.get("ask")
        if not (_finite(bid) and _finite(ask)) or float(bid) <= 0 or float(ask) <= 0 or float(ask) < float(bid):
            raise PaperLoopError("invalid_quote", "MT5 tick returned an invalid bid/ask", 409)
        return {
            "symbol": symbol,
            "bid": float(bid),
            "ask": float(ask),
            "source": "mt5_bridge.tick",
            "observed_at": time.time(),
            "tick_timestamp": last.get("timestamp"),
            "fresh": True,
            "age_seconds": last.get("age_seconds"),
            "freshness_basis": "latest broker tick advanced since previous observation",
        }
    except PaperLoopError:
        raise
    except MT5Unavailable as exc:
        raise PaperLoopError("quote_unavailable", str(exc)[:500], 503) from exc
    except Exception as exc:
        raise PaperLoopError("quote_unavailable", f"{type(exc).__name__}: {exc}"[:500], 503) from exc


def default_cloud_runner(payload: Mapping[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException
    from .trading_control_api import cloud_post

    try:
        return cloud_post("/trading/sim/cycle", dict(payload))
    except HTTPException as exc:
        detail = exc.detail
        if not isinstance(detail, str):
            detail = json.dumps(detail, sort_keys=True)
        raise PaperLoopError("cloud_refused", detail[:800], int(exc.status_code or 502)) from exc
    except Exception as exc:
        raise PaperLoopError("cloud_unavailable", f"{type(exc).__name__}: {exc}"[:500], 503) from exc


# ── validation helpers ──────────────────────────────────────────────────────
def _normalise_request(*, symbol: str, timeframe: str, side: str, volume: float,
                       stop_loss: float, take_profit: float, idempotency_key: str,
                       bar_count: int, split: str, parameters: Mapping[str, Any]) -> dict[str, Any]:
    if symbol != SYMBOL:
        raise PaperLoopError("unsupported_symbol", f"paper lane is limited to {SYMBOL}", 422)
    if timeframe != TIMEFRAME:
        raise PaperLoopError("unsupported_timeframe", f"paper lane is limited to {TIMEFRAME}", 422)
    if side not in ("long", "short"):
        raise PaperLoopError("invalid_side", "side must be long or short", 422)
    if not _finite(volume) or not (0 < float(volume) <= MAX_VOLUME):
        raise PaperLoopError("invalid_volume", f"volume must be > 0 and <= {MAX_VOLUME}", 422)
    if not _finite(stop_loss) or float(stop_loss) <= 0:
        raise PaperLoopError("invalid_stop_loss", "stop_loss must be a positive finite price", 422)
    if not _finite(take_profit) or float(take_profit) <= 0:
        raise PaperLoopError("invalid_take_profit", "take_profit must be a positive finite price", 422)
    key = str(idempotency_key or "").strip()
    if len(key) < 8 or len(key) > 120:
        raise PaperLoopError("invalid_idempotency_key", "idempotency_key must be 8..120 characters", 422)
    if not isinstance(bar_count, int) or isinstance(bar_count, bool) or not (120 <= bar_count <= 5000):
        raise PaperLoopError("invalid_bar_count", "bar_count must be 120..5000", 422)
    if split not in ("full", "development", "validation", "holdout"):
        raise PaperLoopError("invalid_split", "split must be full, development, validation or holdout", 422)
    if not isinstance(parameters, Mapping):
        raise PaperLoopError("invalid_parameters", "parameters must be an object", 422)
    return {
        "symbol": symbol,
        "timeframe": timeframe,
        "side": side,
        "volume": float(volume),
        "stop_loss": float(stop_loss),
        "take_profit": float(take_profit),
        "idempotency_key": key,
        "bar_count": int(bar_count),
        "split": split,
        "parameters": dict(parameters),
    }


def _evaluation_summary(record: Mapping[str, Any], *, symbol: str, timeframe: str,
                        split: str) -> dict[str, Any]:
    result = record.get("result")
    if not isinstance(result, Mapping):
        raise PaperLoopError("evaluation_invalid", "evaluation result is missing", 503)
    if result.get("contract_version") != EVALUATION_CONTRACT:
        raise PaperLoopError("evaluation_contract_mismatch", "unexpected Lean evaluation contract", 409)
    if result.get("symbol") != symbol or result.get("timeframe") != timeframe:
        raise PaperLoopError("evaluation_binding_mismatch", "evaluation symbol/timeframe differs from request", 409)
    split_info = result.get("split") or {}
    if split_info.get("name") != split:
        raise PaperLoopError("evaluation_binding_mismatch", "evaluation split differs from request", 409)
    dataset_sha = str(record.get("dataset_sha256") or "")
    result_sha = str(record.get("result_sha256") or "")
    if len(dataset_sha) != 64 or any(c not in "0123456789abcdef" for c in dataset_sha):
        raise PaperLoopError("evaluation_hash_mismatch", "dataset_sha256 is missing or malformed", 409)
    if len(result_sha) != 64 or any(c not in "0123456789abcdef" for c in result_sha):
        raise PaperLoopError("evaluation_hash_mismatch", "result_sha256 is missing or malformed", 409)
    parent = result.get("parent_dataset") or {}
    if parent.get("sha256") != dataset_sha:
        raise PaperLoopError(
            "dataset_hash_mismatch",
            "Lean parent dataset hash differs from the Core evaluation job dataset",
            409,
        )
    fields = ("dataset", "split", "configuration", "trades", "metrics", "algorithm_versions")
    computed = _digest({key: result.get(key) for key in fields})
    if computed != result_sha:
        raise PaperLoopError(
            "result_hash_mismatch",
            "stored evaluation result bytes do not match result_sha256",
            409,
        )
    return {
        "job_id": record.get("job_id"),
        "state": record.get("state"),
        "dataset_sha256": dataset_sha,
        "result_sha256": result_sha,
        "parent_dataset": {
            "sha256": parent.get("sha256"),
            "bars": parent.get("bars"),
            "start_timestamp": parent.get("start_timestamp"),
            "end_timestamp": parent.get("end_timestamp"),
        },
        "selected_dataset": {
            "sha256": (result.get("dataset") or {}).get("sha256"),
            "bars": (result.get("dataset") or {}).get("bars"),
            "dataset_id": (result.get("dataset") or {}).get("dataset_id"),
        },
        "split": split_info,
        "configuration": result.get("configuration"),
        "metrics": result.get("metrics"),
        "trade_count": len(result.get("trades") or []),
        "algorithm_versions": result.get("algorithm_versions"),
        "created_at": record.get("created_at"),
        "finished_at": record.get("finished_at"),
    }


def _validate_quote(quote: Mapping[str, Any], symbol: str) -> dict[str, Any]:
    if not isinstance(quote, Mapping):
        raise PaperLoopError("quote_unavailable", "quote provider returned no quote", 503)
    if quote.get("symbol") != symbol:
        raise PaperLoopError("invalid_quote", "quote symbol differs from request", 409)
    if quote.get("fresh") is not True:
        raise PaperLoopError("stale_quote", "quote is not marked fresh", 409)
    bid = quote.get("bid")
    ask = quote.get("ask")
    if not (_finite(bid) and _finite(ask)) or float(bid) <= 0 or float(ask) <= 0 or float(ask) < float(bid):
        raise PaperLoopError("invalid_quote", "quote bid/ask is invalid", 409)
    observed = quote.get("observed_at")
    if not _finite(observed):
        raise PaperLoopError("stale_quote", "quote observed_at is missing", 409)
    age = time.time() - float(observed)
    if age < -1.0 or age > 5.0:
        raise PaperLoopError("stale_quote", f"quote age {age:.3f}s exceeds the 5s freshness window", 409)
    return {
        "symbol": symbol,
        "bid": float(bid),
        "ask": float(ask),
        "source": str(quote.get("source") or "unknown"),
        "observed_at": float(observed),
        "tick_timestamp": quote.get("tick_timestamp"),
        "fresh": True,
        "age_seconds": quote.get("age_seconds"),
        "freshness_basis": str(quote.get("freshness_basis") or "provider freshness check"),
    }


def _simulation_result(simulation: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(simulation, Mapping):
        raise PaperLoopError("cloud_invalid_response", "Cloud simulation returned no object", 502)
    if simulation.get("environment") != SIM_ENVIRONMENT or simulation.get("simulated") is not True:
        raise PaperLoopError("cloud_invalid_response", "response is not a Niblit local simulation", 502)
    permit = simulation.get("permit") or {}
    order = simulation.get("order") or None
    closed_raw = simulation.get("closed") or []
    closed = closed_raw[0] if isinstance(closed_raw, list) and closed_raw else None
    reconcile = simulation.get("reconcile") or {}
    account = simulation.get("account") or {}
    permitted = bool(permit.get("permitted"))
    if not permitted:
        status = "risk_rejected"
    elif order and closed and reconcile.get("matched") is True:
        status = "completed"
    elif order:
        status = "execution_incomplete"
    else:
        status = "refused"
    fills = (order or {}).get("fills") or []
    fill_price = fills[0].get("price") if isinstance(fills, list) and fills else None
    start_balance = account.get("starting_balance")
    equity = account.get("equity")
    peak = max(float(start_balance or 0.0), float(equity or 0.0))
    drawdown = max(0.0, (peak - float(equity or 0.0)) / peak) if peak > 0 else 0.0
    reasons: Any = permit.get("reasons") if isinstance(permit, Mapping) else None
    if not reasons and isinstance(permit, Mapping):
        failed = []
        for check in permit.get("permits") or []:
            if isinstance(check, Mapping) and check.get("passed") is False:
                name = str(check.get("name") or "check")
                detail = str(check.get("detail") or "").strip()
                failed.append(f"{name}: {detail}" if detail else name)
        reasons = failed or ([str(permit.get("detail"))] if permit.get("detail") else [])
    if reasons is None:
        reasons = []
    return {
        "status": status,
        "result": {
            "permitted": permitted,
            "permit_id": permit.get("permit_id"),
            "permit_reasons": reasons,
            "steps": simulation.get("steps"),
            "order_id": (order or {}).get("order_id"),
            "position_id": (order or {}).get("position_id"),
            "order_status": (order or {}).get("status"),
            "fill_price": fill_price,
            "exit_price": (closed or {}).get("exit_price"),
            "close_reason": (closed or {}).get("close_reason"),
            "realized_pnl": (closed or {}).get("realized_pnl"),
            "reconcile_matched": reconcile.get("matched"),
            "reconcile_discrepancies": reconcile.get("discrepancies"),
            "account": account,
            "drawdown": drawdown,
            "simulated": True,
        },
    }


def _expected_vs_actual(side: str, quote: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    expected_entry = quote["ask"] if side == "long" else quote["bid"]
    expected_exit = quote["bid"] if side == "long" else quote["ask"]
    fill = result.get("fill_price")
    exit_price = result.get("exit_price")
    return {
        "expected_entry_price": expected_entry,
        "actual_fill_price": fill,
        "entry_difference": None if not _finite(fill) else float(fill) - expected_entry,
        "expected_exit_price": expected_exit,
        "actual_exit_price": exit_price,
        "exit_difference": None if not _finite(exit_price) else float(exit_price) - expected_exit,
    }


# ── public entry point ──────────────────────────────────────────────────────
def run_paper(
    *, symbol: str = SYMBOL, timeframe: str = TIMEFRAME, side: str, volume: float,
    stop_loss: float, take_profit: float, idempotency_key: str,
    bar_count: int = DEFAULT_BAR_COUNT, split: str = DEFAULT_SPLIT,
    parameters: Mapping[str, Any] | None = None, actor: str = "local-operator",
    ledger: PaperRunLedger | None = None,
    bars_fetcher: Callable[[str, str, int], Mapping[str, Any]] | None = None,
    evaluation_runner: Callable[..., Mapping[str, Any]] | None = None,
    quote_provider: Callable[[str], Mapping[str, Any]] | None = None,
    cloud_runner: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Execute one paper run and append its proof record.

    Idempotent by ``idempotency_key``: the same request returns the stored run
    without touching the simulator. A different request under the same key is
    refused. Every accepted key is recorded, including refused runs.
    """
    request = _normalise_request(
        symbol=symbol, timeframe=timeframe, side=side, volume=volume,
        stop_loss=stop_loss, take_profit=take_profit, idempotency_key=idempotency_key,
        bar_count=bar_count, split=split, parameters=parameters or {},
    )
    request_sha = _digest(request)
    ledger = ledger or PaperRunLedger(default_ledger_path())
    existing = ledger.get_by_idempotency_key(request["idempotency_key"])
    if existing is not None:
        if existing["ledger"]["request_sha256"] != request_sha:
            raise PaperLoopError(
                "idempotency_conflict",
                "idempotency_key already belongs to a different paper request",
                409,
            )
        return {**existing["payload"], "duplicate": True, "ledger": existing["ledger"]}

    run_id = "paper-" + uuid.uuid4().hex[:16]
    started = time.time()
    job_timeout = float(timeout if timeout is not None else
                        os.environ.get("NIBLIT_PAPER_LOOP_TIMEOUT", "120"))
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "run_id": run_id,
        "status": "started",
        "mode": "paper",
        "live": False,
        "symbol": request["symbol"],
        "timeframe": request["timeframe"],
        "actor": actor,
        "request": request,
        "started_at": started,
    }
    fetch_bars = bars_fetcher or default_bars_fetcher
    evaluate = evaluation_runner or default_evaluation_runner
    quote_for = quote_provider or default_quote_provider
    submit_cloud = cloud_runner or default_cloud_runner

    try:
        fetched = fetch_bars(request["symbol"], request["timeframe"], request["bar_count"])
        if not isinstance(fetched, Mapping) or fetched.get("status") != "available":
            detail = fetched.get("detail") if isinstance(fetched, Mapping) else "no dataset response"
            raise PaperLoopError("dataset_unavailable", str(detail)[:500], 409)
        bars = fetched.get("bars") or []
        if len(bars) < 120:
            raise PaperLoopError("dataset_unavailable", f"only {len(bars)} closed bars returned", 409)
        base["dataset"] = {
            "symbol": request["symbol"],
            "timeframe": request["timeframe"],
            "bar_count": len(bars),
            "source": fetched.get("source"),
            "split": request["split"],
            "first_timestamp": bars[0].get("timestamp") if isinstance(bars[0], Mapping) else None,
            "last_timestamp": bars[-1].get("timestamp") if isinstance(bars[-1], Mapping) else None,
        }

        evaluation_record = evaluate(
            bars, symbol=request["symbol"], timeframe=request["timeframe"],
            split=request["split"], parameters=request["parameters"],
            actor=actor, timeout=job_timeout,
        )
        evaluation = _evaluation_summary(
            evaluation_record, symbol=request["symbol"], timeframe=request["timeframe"],
            split=request["split"],
        )
        base["evaluation"] = evaluation

        quote = _validate_quote(quote_for(request["symbol"]), request["symbol"])
        base["quote"] = quote
        volatility_fields = volatility_fields_from_bars(bars, fetched.get("source"))
        base["volatility_inputs"] = volatility_fields

        cycle_body = {
            "symbol": request["symbol"],
            "side": request["side"],
            "volume": request["volume"],
            "stop_loss": request["stop_loss"],
            "take_profit": request["take_profit"],
            "entry_bid": quote["bid"],
            "entry_ask": quote["ask"],
            "exit_bid": quote["bid"],
            "exit_ask": quote["ask"],
            "outcome": "manual",
            "idempotency_key": request["idempotency_key"],
            **volatility_fields,
        }
        simulation = dict(submit_cloud(cycle_body))
        base["simulation"] = simulation
        summary = _simulation_result(simulation)
        base["expected_vs_actual"] = _expected_vs_actual(request["side"], quote, summary["result"])
        base["result"] = summary["result"]
        base["status"] = summary["status"]
        base["finished_at"] = time.time()
        stored, _created = ledger.record(
            run_id=run_id, idempotency_key=request["idempotency_key"],
            request_sha256=request_sha, symbol=request["symbol"],
            timeframe=request["timeframe"], status=base["status"], payload=base,
            created_at=base["finished_at"],
        )
        return {**stored["payload"], "duplicate": False, "ledger": stored["ledger"]}
    except PaperLoopError as exc:
        if exc.code == "idempotency_conflict":
            raise
        base["status"] = "refused"
        base["error"] = {"code": exc.code, "detail": exc.message}
        base["finished_at"] = time.time()
        try:
            stored, _created = ledger.record(
                run_id=run_id, idempotency_key=request["idempotency_key"],
                request_sha256=request_sha, symbol=request["symbol"],
                timeframe=request["timeframe"], status="refused", payload=base,
                created_at=base["finished_at"],
            )
            exc.run_id = run_id
            exc.ledger = stored["ledger"]
        except PaperLoopError as ledger_exc:
            exc.message = f"{exc.message}; ledger record failed: {ledger_exc.code}"
        raise


def default_cloud_call(path: str, payload: Mapping[str, Any]) -> dict[str, Any]:
    from fastapi import HTTPException
    from .trading_control_api import cloud_post

    try:
        return cloud_post(path, dict(payload))
    except HTTPException as exc:
        detail = exc.detail
        if not isinstance(detail, str):
            detail = json.dumps(detail, sort_keys=True)
        raise PaperLoopError("cloud_refused", detail[:800], int(exc.status_code or 502)) from exc
    except Exception as exc:
        raise PaperLoopError("cloud_unavailable", f"{type(exc).__name__}: {exc}"[:500], 503) from exc


def _normalise_position_request(operation: str, position_id: str,
                                idempotency_key: str) -> dict[str, Any]:
    pid = str(position_id or "").strip()
    if len(pid) < 4 or len(pid) > 64:
        raise PaperLoopError("invalid_position_id", "position_id must be 4..64 characters", 422)
    key = str(idempotency_key or "").strip()
    if len(key) < 8 or len(key) > 120:
        raise PaperLoopError("invalid_idempotency_key", "idempotency_key must be 8..120 characters", 422)
    return {"operation": operation, "position_id": pid, "idempotency_key": key}


def _permit_reasons(permit: Mapping[str, Any]) -> list[str]:
    reasons = permit.get("reasons")
    if isinstance(reasons, list) and reasons:
        return [str(item) for item in reasons]
    failed: list[str] = []
    for check in permit.get("permits") or []:
        if isinstance(check, Mapping) and check.get("passed") is False:
            name = str(check.get("name") or "check")
            detail = str(check.get("detail") or "").strip()
            failed.append(f"{name}: {detail}" if detail else name)
    if failed:
        return failed
    detail = permit.get("detail")
    return [str(detail)] if detail else []


def _position_fields(position: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "position_id": position.get("position_id"),
        "order_id": position.get("order_id"),
        "symbol": position.get("symbol"),
        "side": position.get("side"),
        "volume": position.get("volume"),
        "entry_price": position.get("entry_price"),
        "stop_loss": position.get("stop_loss"),
        "take_profit": position.get("take_profit"),
        "position_status": position.get("status"),
        "opened_at": position.get("opened_at"),
        "last_mark": position.get("last_mark"),
        "unrealized_pnl": position.get("unrealized_pnl"),
        "marks": position.get("marks"),
        "exit_price": position.get("exit_price"),
        "closed_at": position.get("closed_at"),
        "close_reason": position.get("close_reason"),
        "realized_pnl": position.get("realized_pnl"),
        "gross_pnl": position.get("gross_pnl"),
        "commission_cost": position.get("commission_cost"),
        "financing_cost": position.get("financing_cost"),
        "costs_status": position.get("costs_status"),
        "costs_missing": list(position.get("costs_missing") or []),
    }


def _sim_identity(simulation: Any) -> dict[str, Any]:
    if not isinstance(simulation, Mapping):
        raise PaperLoopError("cloud_invalid_response", "Cloud simulation returned no object", 502)
    if simulation.get("environment") != SIM_ENVIRONMENT or simulation.get("simulated") is not True:
        raise PaperLoopError("cloud_invalid_response", "response is not a Niblit local simulation", 502)
    return dict(simulation)


def _enter_result(simulation: Mapping[str, Any]) -> dict[str, Any]:
    response = _sim_identity(simulation)
    permit = response.get("permit") or {}
    order = response.get("order") or None
    position = response.get("position") or None
    reconcile = response.get("reconcile") or {}
    account = response.get("account") or {}
    permitted = bool(permit.get("permitted"))
    if not permitted:
        status = "risk_rejected"
    elif order and isinstance(position, Mapping) and position.get("status") == "open":
        status = "open"
    elif order:
        status = "execution_incomplete"
    else:
        status = "refused"
    fills = (order or {}).get("fills") or []
    fill_price = fills[0].get("price") if isinstance(fills, list) and fills else None
    result = {
        "permitted": permitted,
        "permit_id": permit.get("permit_id"),
        "permit_reasons": _permit_reasons(permit),
        "steps": response.get("steps"),
        "order_id": (order or {}).get("order_id"),
        "order_status": (order or {}).get("status"),
        "position_id": (position or {}).get("position_id") or (order or {}).get("position_id"),
        "fill_price": fill_price,
        "entry_price": (position or {}).get("entry_price") or fill_price,
        "stop_loss": (position or {}).get("stop_loss"),
        "take_profit": (position or {}).get("take_profit"),
        "volume": (position or {}).get("volume"),
        "side": (position or {}).get("side"),
        "position_status": (position or {}).get("status"),
        "opened_at": (position or {}).get("opened_at"),
        "last_mark": (position or {}).get("last_mark"),
        "unrealized_pnl": (position or {}).get("unrealized_pnl"),
        "reconcile_matched": reconcile.get("matched"),
        "reconcile_discrepancies": reconcile.get("discrepancies"),
        "account": account,
        "simulated": True,
    }
    return {"status": status, "result": result}


def _mark_result(simulation: Mapping[str, Any]) -> dict[str, Any]:
    response = _sim_identity(simulation)
    position = response.get("position")
    if not isinstance(position, Mapping):
        raise PaperLoopError("cloud_invalid_response", "mark response has no position", 502)
    reconcile = response.get("reconcile") or {}
    state = str(position.get("status") or "")
    status = "closed" if state == "closed" else ("open" if state == "open" else "refused")
    result = {
        "open": state == "open",
        "closed_now": bool(response.get("closed_now")),
        "reconcile_matched": reconcile.get("matched"),
        "reconcile_discrepancies": reconcile.get("discrepancies"),
        "account": response.get("account") or {},
        "simulated": True,
        **_position_fields(position),
    }
    return {"status": status, "result": result}


def _close_result(simulation: Mapping[str, Any]) -> dict[str, Any]:
    response = _sim_identity(simulation)
    position = response.get("position")
    if not isinstance(position, Mapping):
        raise PaperLoopError("cloud_invalid_response", "close response has no position", 502)
    reconcile = response.get("reconcile") or {}
    state = str(position.get("status") or "")
    status = "closed" if state == "closed" else "refused"
    result = {
        "open": state == "open",
        "closed_now": status == "closed",
        "reconcile_matched": reconcile.get("matched"),
        "reconcile_discrepancies": reconcile.get("discrepancies"),
        "account": response.get("account") or {},
        "simulated": True,
        **_position_fields(position),
    }
    return {"status": status, "result": result}


def _expected_exit(side: str, quote: Mapping[str, Any], result: Mapping[str, Any]) -> dict[str, Any]:
    expected_exit = quote["bid"] if side == "long" else quote["ask"]
    exit_price = result.get("exit_price")
    return {
        "expected_exit_price": expected_exit,
        "actual_exit_price": exit_price,
        "exit_difference": None if not _finite(exit_price) else float(exit_price) - expected_exit,
    }


def _replay_or_conflict(ledger: PaperRunLedger, key: str, request_sha: str) -> dict[str, Any] | None:
    existing = ledger.get_by_idempotency_key(key)
    if existing is None:
        return None
    if existing["ledger"]["request_sha256"] != request_sha:
        raise PaperLoopError(
            "idempotency_conflict",
            "idempotency_key already belongs to a different paper request",
            409,
        )
    return {**existing["payload"], "duplicate": True, "ledger": existing["ledger"]}


def _record_failure(ledger: PaperRunLedger, *, run_id: str, request: Mapping[str, Any],
                    request_sha: str, base: dict[str, Any], exc: PaperLoopError) -> None:
    if exc.code == "idempotency_conflict":
        raise exc
    base["status"] = "refused"
    base["error"] = {"code": exc.code, "detail": exc.message}
    base["finished_at"] = time.time()
    try:
        stored, _created = ledger.record(
            run_id=run_id, idempotency_key=request["idempotency_key"],
            request_sha256=request_sha, symbol=str(request.get("symbol") or SYMBOL),
            timeframe=str(request.get("timeframe") or TIMEFRAME), status="refused",
            payload=base, created_at=base["finished_at"],
        )
        exc.run_id = run_id
        exc.ledger = stored["ledger"]
    except PaperLoopError as ledger_exc:
        exc.message = f"{exc.message}; ledger record failed: {ledger_exc.code}"
    raise exc


def open_paper(
    *, symbol: str = SYMBOL, timeframe: str = TIMEFRAME, side: str, volume: float,
    stop_loss: float, take_profit: float, idempotency_key: str,
    bar_count: int = DEFAULT_BAR_COUNT, split: str = DEFAULT_SPLIT,
    parameters: Mapping[str, Any] | None = None, actor: str = "local-operator",
    ledger: PaperRunLedger | None = None,
    bars_fetcher: Callable[[str, str, int], Mapping[str, Any]] | None = None,
    evaluation_runner: Callable[..., Mapping[str, Any]] | None = None,
    quote_provider: Callable[[str], Mapping[str, Any]] | None = None,
    cloud_caller: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Open one held paper position: bars -> evaluation -> fresh quote -> risk -> entry."""
    request = {
        **_normalise_request(
            symbol=symbol, timeframe=timeframe, side=side, volume=volume,
            stop_loss=stop_loss, take_profit=take_profit, idempotency_key=idempotency_key,
            bar_count=bar_count, split=split, parameters=parameters or {},
        ),
        "operation": "open",
    }
    request_sha = _digest(request)
    ledger = ledger or PaperRunLedger(default_ledger_path())
    replayed = _replay_or_conflict(ledger, request["idempotency_key"], request_sha)
    if replayed is not None:
        return replayed
    run_id = "paper-" + uuid.uuid4().hex[:16]
    started = time.time()
    job_timeout = float(timeout if timeout is not None else
                        os.environ.get("NIBLIT_PAPER_LOOP_TIMEOUT", "120"))
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "operation": "open",
        "run_id": run_id,
        "status": "started",
        "mode": "paper",
        "live": False,
        "symbol": request["symbol"],
        "timeframe": request["timeframe"],
        "actor": actor,
        "request": request,
        "started_at": started,
    }
    fetch_bars = bars_fetcher or default_bars_fetcher
    evaluate = evaluation_runner or default_evaluation_runner
    quote_for = quote_provider or default_quote_provider
    call_cloud = cloud_caller or default_cloud_call
    try:
        fetched = fetch_bars(request["symbol"], request["timeframe"], request["bar_count"])
        if not isinstance(fetched, Mapping) or fetched.get("status") != "available":
            detail = fetched.get("detail") if isinstance(fetched, Mapping) else "no dataset response"
            raise PaperLoopError("dataset_unavailable", str(detail)[:500], 409)
        bars = fetched.get("bars") or []
        if len(bars) < 120:
            raise PaperLoopError("dataset_unavailable", f"only {len(bars)} closed bars returned", 409)
        base["dataset"] = {
            "symbol": request["symbol"],
            "timeframe": request["timeframe"],
            "bar_count": len(bars),
            "source": fetched.get("source"),
            "split": request["split"],
            "first_timestamp": bars[0].get("timestamp") if isinstance(bars[0], Mapping) else None,
            "last_timestamp": bars[-1].get("timestamp") if isinstance(bars[-1], Mapping) else None,
        }
        evaluation_record = evaluate(
            bars, symbol=request["symbol"], timeframe=request["timeframe"],
            split=request["split"], parameters=request["parameters"],
            actor=actor, timeout=job_timeout,
        )
        base["evaluation"] = _evaluation_summary(
            evaluation_record, symbol=request["symbol"], timeframe=request["timeframe"],
            split=request["split"],
        )
        quote = _validate_quote(quote_for(request["symbol"]), request["symbol"])
        base["quote"] = quote
        volatility_fields = volatility_fields_from_bars(bars, fetched.get("source"))
        base["volatility_inputs"] = volatility_fields
        simulation = dict(call_cloud("/trading/sim/enter", {
            "symbol": request["symbol"],
            "side": request["side"],
            "volume": request["volume"],
            "stop_loss": request["stop_loss"],
            "take_profit": request["take_profit"],
            "bid": quote["bid"],
            "ask": quote["ask"],
            "idempotency_key": request["idempotency_key"],
            **volatility_fields,
        }))
        base["simulation"] = simulation
        summary = _enter_result(simulation)
        base["expected_vs_actual"] = _expected_vs_actual(request["side"], quote, summary["result"])
        base["result"] = summary["result"]
        base["status"] = summary["status"]
        base["finished_at"] = time.time()
        stored, _created = ledger.record(
            run_id=run_id, idempotency_key=request["idempotency_key"],
            request_sha256=request_sha, symbol=request["symbol"],
            timeframe=request["timeframe"], status=base["status"], payload=base,
            created_at=base["finished_at"],
        )
        return {**stored["payload"], "duplicate": False, "ledger": stored["ledger"]}
    except PaperLoopError as exc:
        _record_failure(ledger, run_id=run_id, request=request, request_sha=request_sha, base=base, exc=exc)


def mark_paper(
    position_id: str, idempotency_key: str, *, symbol: str = SYMBOL,
    actor: str = "local-operator", ledger: PaperRunLedger | None = None,
    quote_provider: Callable[[str], Mapping[str, Any]] | None = None,
    cloud_caller: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Apply one fresh quote to a held paper position and record the outcome."""
    request = _normalise_position_request("mark", position_id, idempotency_key)
    request_sha = _digest(request)
    ledger = ledger or PaperRunLedger(default_ledger_path())
    replayed = _replay_or_conflict(ledger, request["idempotency_key"], request_sha)
    if replayed is not None:
        return replayed
    run_id = "paper-" + uuid.uuid4().hex[:16]
    started = time.time()
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "operation": "mark",
        "run_id": run_id,
        "status": "started",
        "mode": "paper",
        "live": False,
        "symbol": symbol,
        "timeframe": TIMEFRAME,
        "actor": actor,
        "request": request,
        "started_at": started,
    }
    quote_for = quote_provider or default_quote_provider
    call_cloud = cloud_caller or default_cloud_call
    try:
        quote = _validate_quote(quote_for(symbol), symbol)
        base["quote"] = quote
        simulation = dict(call_cloud("/trading/sim/mark", {
            "position_id": request["position_id"],
            "symbol": symbol,
            "bid": quote["bid"],
            "ask": quote["ask"],
            "source": "paper_mark",
        }))
        base["simulation"] = simulation
        summary = _mark_result(simulation)
        side = str(summary["result"].get("side") or "")
        if side in ("long", "short"):
            base["expected_vs_actual"] = _expected_exit(side, quote, summary["result"])
        base["result"] = summary["result"]
        base["status"] = summary["status"]
        base["finished_at"] = time.time()
        stored, _created = ledger.record(
            run_id=run_id, idempotency_key=request["idempotency_key"],
            request_sha256=request_sha,
            symbol=str(summary["result"].get("symbol") or symbol),
            timeframe=TIMEFRAME, status=base["status"], payload=base,
            created_at=base["finished_at"],
        )
        return {**stored["payload"], "duplicate": False, "ledger": stored["ledger"]}
    except PaperLoopError as exc:
        _record_failure(ledger, run_id=run_id, request=request, request_sha=request_sha, base=base, exc=exc)


def close_paper(
    position_id: str, idempotency_key: str, *, actor: str = "local-operator",
    ledger: PaperRunLedger | None = None,
    cloud_caller: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Close a held paper position at the current simulated quote."""
    request = _normalise_position_request("close", position_id, idempotency_key)
    request_sha = _digest(request)
    ledger = ledger or PaperRunLedger(default_ledger_path())
    replayed = _replay_or_conflict(ledger, request["idempotency_key"], request_sha)
    if replayed is not None:
        return replayed
    run_id = "paper-" + uuid.uuid4().hex[:16]
    started = time.time()
    base: dict[str, Any] = {
        "contract": CONTRACT,
        "operation": "close",
        "run_id": run_id,
        "status": "started",
        "mode": "paper",
        "live": False,
        "symbol": SYMBOL,
        "timeframe": TIMEFRAME,
        "actor": actor,
        "request": request,
        "started_at": started,
    }
    call_cloud = cloud_caller or default_cloud_call
    try:
        simulation = dict(call_cloud("/trading/sim/close", {"position_id": request["position_id"]}))
        base["simulation"] = simulation
        summary = _close_result(simulation)
        base["result"] = summary["result"]
        base["status"] = summary["status"]
        base["finished_at"] = time.time()
        stored, _created = ledger.record(
            run_id=run_id, idempotency_key=request["idempotency_key"],
            request_sha256=request_sha,
            symbol=str(summary["result"].get("symbol") or SYMBOL),
            timeframe=TIMEFRAME, status=base["status"], payload=base,
            created_at=base["finished_at"],
        )
        return {**stored["payload"], "duplicate": False, "ledger": stored["ledger"]}
    except PaperLoopError as exc:
        _record_failure(ledger, run_id=run_id, request=request, request_sha=request_sha, base=base, exc=exc)


__all__ = [
    "ATR_PERIOD", "CONTRACT", "EVALUATION_CONTRACT", "MAX_VOLUME", "PaperLoopError",
    "PaperRunLedger", "SYMBOL", "TIMEFRAME", "VOLATILITY_MEASURE",
    "atr_price_from_bars", "close_paper", "default_bars_fetcher",
    "default_cloud_call", "default_cloud_runner", "default_evaluation_runner",
    "default_ledger_path", "default_quote_provider", "mark_paper", "open_paper",
    "run_paper", "volatility_fields_from_bars",
]
