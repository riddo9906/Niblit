"""Persisted market execution policy and strategy governance records.

Two things live here because they are the same concern — *what the desk is
allowed to do*:

* :class:`MarketPolicyStore` persists the numeric gates the market surface
  enforces (risk per trade, concurrency, confidence floor, allowed symbols and
  sides, loss guard). Every update appends to a history table, so a limit that
  was changed can always be traced back to who changed it and when. The policy
  is *enforced* by ``modules/market_api.py`` when it evaluates an opportunity;
  it is not decorative state.
* :class:`StrategyRegistry` records the operator-controlled state of the
  strategies that actually exist in ``modules.demo_strategy.STRATEGIES``. The
  definition text is read from the live registry on every read, so a record can
  never drift from the code that runs. Only the mutable governance fields
  (status, execution permission, risk budget) are persisted.

A rule that is not in the running registry cannot be given a record: inventing a
strategy record would imply a capability that does not exist.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping

SCHEMA_VERSION = 1
POLICY_VERSION = "niblit.market-policy/1"

DEFAULT_POLICY: dict[str, Any] = {
    "execution_mode": "observe",
    "demo_only": True,
    "max_concurrent_strategies": 3,
    "max_concurrent_positions": 2,
    "max_pending_orders": 2,
    "risk_per_trade_pct": 0.5,
    "max_daily_loss_pct": 2.0,
    "max_portfolio_exposure_pct": 20.0,
    "min_confidence": 0.55,
    "min_risk_reward": 1.5,
    "allowed_symbols": ["BTCUSDm", "ETHUSDm", "EURUSD", "XAUUSD"],
    "allowed_sides": ["buy", "sell"],
    "monitor_seconds": 1800,
    "observation_interval_seconds": 60,
}

#: ``field -> (kind, minimum, maximum)``. Values outside these bounds are refused,
#: not clamped: silently changing a risk limit is worse than rejecting it.
FIELD_BOUNDS: dict[str, tuple[type, float, float]] = {
    "max_concurrent_strategies": (int, 0, 20),
    "max_concurrent_positions": (int, 0, 20),
    "max_pending_orders": (int, 0, 50),
    "risk_per_trade_pct": (float, 0.01, 5.0),
    "max_daily_loss_pct": (float, 0.1, 50.0),
    "max_portfolio_exposure_pct": (float, 0.1, 100.0),
    "min_confidence": (float, 0.0, 1.0),
    "min_risk_reward": (float, 0.0, 20.0),
    "monitor_seconds": (int, 60, 3600),
    "observation_interval_seconds": (int, 5, 3600),
}

MODES = ("observe", "manual", "auto")
SIDES = ("buy", "sell")


class MarketPolicyError(ValueError):
    """The requested policy change is not valid."""


class MarketPolicyStore:
    """One persisted policy document with an append-only change history."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        self._initialise()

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
                CREATE TABLE IF NOT EXISTS market_schema (version INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS market_policy (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    updated_by TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS market_policy_history (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    version INTEGER NOT NULL,
                    payload TEXT NOT NULL,
                    patched TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS strategy_state (
                    strategy_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    execution_enabled INTEGER NOT NULL,
                    risk_budget_pct REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    updated_by TEXT NOT NULL
                );
                """
            )
            row = connection.execute("SELECT version FROM market_schema").fetchone()
            if row is None:
                connection.execute("INSERT INTO market_schema(version) VALUES(?)", (SCHEMA_VERSION,))
            elif int(row["version"]) > SCHEMA_VERSION:
                raise MarketPolicyError(
                    f"market schema {row['version']} is newer than this code ({SCHEMA_VERSION})"
                )
            if connection.execute("SELECT 1 FROM market_policy").fetchone() is None:
                now = self.clock()
                connection.execute(
                    "INSERT INTO market_policy(singleton,version,payload,updated_at,updated_by) "
                    "VALUES(1,1,?,?,?)",
                    (json.dumps(DEFAULT_POLICY, sort_keys=True), now, "system-default"),
                )
                connection.execute(
                    "INSERT INTO market_policy_history(version,payload,patched,actor,at) "
                    "VALUES(1,?,?,?,?)",
                    (json.dumps(DEFAULT_POLICY, sort_keys=True), "{}", "system-default", now),
                )

    def get(self) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM market_policy WHERE singleton=1").fetchone()
        return {"policy": json.loads(row["payload"]), "version": row["version"],
                "updated_at": row["updated_at"], "updated_by": row["updated_by"],
                "contract": POLICY_VERSION}

    def patch(self, patch: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        if not isinstance(patch, Mapping) or not patch:
            raise MarketPolicyError("an update needs at least one field")
        unknown = sorted(set(patch) - set(DEFAULT_POLICY))
        if unknown:
            raise MarketPolicyError("unknown policy fields: " + ", ".join(unknown))
        current = self.get()
        candidate = {**current["policy"], **patch}
        _validate(candidate)
        now = self.clock()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            version = int(current["version"]) + 1
            connection.execute(
                "UPDATE market_policy SET version=?,payload=?,updated_at=?,updated_by=? WHERE singleton=1",
                (version, json.dumps(candidate, sort_keys=True), now, actor),
            )
            connection.execute(
                "INSERT INTO market_policy_history(version,payload,patched,actor,at) VALUES(?,?,?,?,?)",
                (version, json.dumps(candidate, sort_keys=True),
                 json.dumps(dict(patch), sort_keys=True), actor, now),
            )
        return self.get()

    def history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT seq,version,patched,actor,at FROM market_policy_history "
                "ORDER BY seq DESC LIMIT ?", (max(1, min(limit, 500)),),
            ).fetchall()
        return [{**dict(row), "patched": json.loads(row["patched"])} for row in rows]


def _validate(policy: Mapping[str, Any]) -> None:
    if policy.get("execution_mode") not in MODES:
        raise MarketPolicyError(f"execution_mode must be one of {MODES}")
    if not isinstance(policy.get("demo_only"), bool):
        raise MarketPolicyError("demo_only must be a boolean")
    for field, (kind, low, high) in FIELD_BOUNDS.items():
        value = policy.get(field)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise MarketPolicyError(f"{field} must be numeric")
        if kind is int and int(value) != value:
            raise MarketPolicyError(f"{field} must be an integer")
        if not low <= float(value) <= high:
            raise MarketPolicyError(f"{field}={value} is outside [{low}, {high}]")
    symbols = policy.get("allowed_symbols")
    if not isinstance(symbols, list) or not symbols or len(symbols) > 50:
        raise MarketPolicyError("allowed_symbols must be a non-empty list of at most 50 symbols")
    if any(not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 40 for symbol in symbols):
        raise MarketPolicyError("each allowed symbol must be a non-empty string of at most 40 characters")
    sides = policy.get("allowed_sides")
    if not isinstance(sides, list) or not sides or any(side not in SIDES for side in sides):
        raise MarketPolicyError(f"allowed_sides must be a subset of {SIDES}")
    if policy["min_confidence"] > 1.0:
        raise MarketPolicyError("min_confidence must be at most 1.0")


def eligibility(policy: Mapping[str, Any], opportunity: Mapping[str, Any]) -> dict[str, Any]:
    """Apply the persisted policy to one opportunity. Returns reasons, not a bool."""
    reasons: list[str] = []
    if opportunity.get("symbol") not in policy["allowed_symbols"]:
        reasons.append(f"symbol {opportunity.get('symbol')} is not in the allowed list")
    if opportunity.get("side") not in policy["allowed_sides"]:
        reasons.append(f"side {opportunity.get('side')} is not permitted")
    if float(opportunity.get("confidence") or 0.0) < float(policy["min_confidence"]):
        reasons.append("confidence is below the policy floor")
    risk_reward = opportunity.get("risk_reward")
    if risk_reward is not None and float(risk_reward) < float(policy["min_risk_reward"]):
        reasons.append("reward/risk is below the policy floor")
    if policy["execution_mode"] == "observe":
        reasons.append("execution mode is observe: opportunities are research only")
    return {"eligible": not reasons, "reasons": reasons,
            "policy_version": POLICY_VERSION,
            "execution_mode": policy["execution_mode"]}


# ── strategy records ─────────────────────────────────────────────────────────
DEFAULT_RISK_BUDGET = 0.5


class StrategyRegistry:
    """Governance state for the strategies that exist in the running registry."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.clock = clock
        self._lock = threading.RLock()
        MarketPolicyStore(self.path, clock=clock)  # shares the database and schema

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        return connection

    def records(self) -> list[dict[str, Any]]:
        from modules.demo_strategy import STRATEGIES

        with self._connect() as connection:
            rows = {row["strategy_id"]: dict(row) for row in
                    connection.execute("SELECT * FROM strategy_state").fetchall()}
        records = []
        for name, rule in STRATEGIES.items():
            state = rows.get(name) or {}
            status = state.get("status") or "active"
            records.append({
                "strategy_id": name,
                "name": name,
                "status": status,
                "version": "1",
                "versions_recorded": 1,
                "risk_budget_pct": float(state.get("risk_budget_pct") or DEFAULT_RISK_BUDGET),
                "execution_enabled": bool(state.get("execution_enabled", 0)),
                "instruments": [],
                "definition": {
                    "thesis": rule,
                    "expects": ["completed M5 bars", "validated OHLC", "no look-ahead"],
                    "entry_rules": [rule],
                    "exit_rules": ["protective stop", "target at twice the stop distance"],
                    "invalidation_rules": ["changed regime", "opposing signal", "gap through the stop"],
                    "stop_loss_method": "broker ticket stop at the rule's invalidation level",
                    "take_profit_method": "twice the stop distance before costs",
                    "position_sizing_method": f"risk budget {state.get('risk_budget_pct') or DEFAULT_RISK_BUDGET}% of equity",
                    "expected_holding_period": "intraday M5 holding, no overnight assumption",
                },
                "latest_evaluation": None,
                "performance": {"closed_trades": 0, "realised_pnl": 0.0},
                "source": "modules.demo_strategy.STRATEGIES (live registry)",
                "updated_at": state.get("updated_at"),
            })
        return records

    def patch(self, strategy_id: str, patch: Mapping[str, Any], *, actor: str) -> dict[str, Any]:
        from modules.demo_strategy import STRATEGIES

        if strategy_id not in STRATEGIES:
            raise MarketPolicyError(f"unknown strategy: {strategy_id}")
        allowed = {"status", "execution_enabled", "risk_budget_pct"}
        unknown = sorted(set(patch) - allowed)
        if unknown:
            raise MarketPolicyError("unknown strategy fields: " + ", ".join(unknown))
        if "status" in patch and patch["status"] not in ("active", "suspended", "retired"):
            raise MarketPolicyError("status must be active, suspended or retired")
        if "risk_budget_pct" in patch:
            value = patch["risk_budget_pct"]
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.01 <= float(value) <= 5.0:
                raise MarketPolicyError("risk_budget_pct must be between 0.01 and 5.0")
        current = next((record for record in self.records()
                        if record["strategy_id"] == strategy_id), None)
        if current is None:
            raise MarketPolicyError(f"unknown strategy: {strategy_id}")
        now = self.clock()
        with self._lock, self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                "INSERT INTO strategy_state(strategy_id,status,execution_enabled,risk_budget_pct,"
                "updated_at,updated_by) VALUES(?,?,?,?,?,?) "
                "ON CONFLICT(strategy_id) DO UPDATE SET status=excluded.status,"
                "execution_enabled=excluded.execution_enabled,"
                "risk_budget_pct=excluded.risk_budget_pct,updated_at=excluded.updated_at,"
                "updated_by=excluded.updated_by",
                (strategy_id,
                 patch.get("status", current["status"]),
                 int(patch.get("execution_enabled", current["execution_enabled"])),
                 float(patch.get("risk_budget_pct", current["risk_budget_pct"])),
                 now, actor),
            )
        return next(record for record in self.records() if record["strategy_id"] == strategy_id)


def default_path(base: str | Path | None = None) -> Path:
    import os

    if base is None:
        base = os.environ.get("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "outputs")
    return Path(base) / "market_policy.sqlite3"


__all__ = ["DEFAULT_POLICY", "MarketPolicyError", "MarketPolicyStore", "POLICY_VERSION",
           "StrategyRegistry", "default_path", "eligibility"]
