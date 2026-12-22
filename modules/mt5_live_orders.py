from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
import json
import math
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Callable

from modules.mt5_bridge import (
    LOCK,
    MT5Unavailable,
    PORTABLE_MT5_TERMINAL,
    require_known_mt5_account,
    require_portable_terminal,
)

LIVE_MAGIC = 29102027
LIVE_MAX_VOLUME = 0.01
LIVE_MAX_ORDERS_PER_DAY = 1
LIVE_SAME_SYMBOL_COOLDOWN_SECONDS = 900.0
LIVE_MAX_OPEN_POSITIONS = 1


class LiveExecutionState(str, Enum):
    PREVIEW = "preview"
    SENDING = "sending"
    FILLED = "filled"
    PARTIAL = "partial"
    PLACED = "placed"
    REJECTED = "rejected"
    UNKNOWN = "unknown"
    RECONCILED = "reconciled"


@dataclass(frozen=True)
class LiveRiskPolicy:
    max_volume: float = LIVE_MAX_VOLUME
    max_risk_cash_per_trade: float = 10.0
    max_daily_loss_cash: float = 25.0
    max_open_live_positions: int = LIVE_MAX_OPEN_POSITIONS
    max_orders_per_day: int = LIVE_MAX_ORDERS_PER_DAY
    same_symbol_cooldown_seconds: float = LIVE_SAME_SYMBOL_COOLDOWN_SECONDS
    max_consecutive_rejections_or_unknowns: int = 3
    preview_ttl_seconds: float = 30.0
    max_quote_age_seconds: float = 15.0
    max_price_drift_fraction: float = 0.0001
    require_stop_loss: bool = True
    require_take_profit: bool = True
    allowed_symbols: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # Riyaad's live caps are fixed, not defaults to tune.
        if (
            type(self.max_volume) not in (int, float)
            or not math.isfinite(self.max_volume)
            or not 0 < self.max_volume <= LIVE_MAX_VOLUME
        ):
            raise ValueError(
                f"Live max_volume {self.max_volume} refused: the hard cap is {LIVE_MAX_VOLUME} lots"
            )
        if self.max_open_live_positions != LIVE_MAX_OPEN_POSITIONS:
            raise ValueError(
                f"Live max_open_live_positions {self.max_open_live_positions} refused: fixed at {LIVE_MAX_OPEN_POSITIONS}"
            )
        if self.max_orders_per_day != LIVE_MAX_ORDERS_PER_DAY:
            raise ValueError(
                f"Live max_orders_per_day {self.max_orders_per_day} refused: fixed at {LIVE_MAX_ORDERS_PER_DAY}"
            )
        if not math.isfinite(self.same_symbol_cooldown_seconds) or self.same_symbol_cooldown_seconds < LIVE_SAME_SYMBOL_COOLDOWN_SECONDS:
            raise ValueError(
                f"Live same_symbol_cooldown_seconds {self.same_symbol_cooldown_seconds} refused: "
                f"at least {LIVE_SAME_SYMBOL_COOLDOWN_SECONDS} seconds required"
            )

    @classmethod
    def from_env(cls) -> "LiveRiskPolicy":
        raw_syms = os.getenv("NIBLIT_MT5_LIVE_SYMBOLS", "").strip()
        allowed = tuple(s.strip() for s in raw_syms.split(",") if s.strip())
        # An environment value cannot raise the fixed 0.01 lot cap.
        try:
            requested_volume = float(os.getenv("NIBLIT_MT5_LIVE_MAX_VOLUME", str(LIVE_MAX_VOLUME)))
        except (TypeError, ValueError):
            requested_volume = LIVE_MAX_VOLUME
        if not math.isfinite(requested_volume):
            requested_volume = LIVE_MAX_VOLUME
        return cls(
            max_volume=min(LIVE_MAX_VOLUME, max(requested_volume, 0.0001) if requested_volume < LIVE_MAX_VOLUME else LIVE_MAX_VOLUME),
            max_risk_cash_per_trade=max(0.01, float(os.getenv("NIBLIT_MT5_LIVE_MAX_RISK_CASH", "10.0"))),
            max_daily_loss_cash=max(0.01, float(os.getenv("NIBLIT_MT5_LIVE_MAX_DAILY_LOSS", "25.0"))),
            max_open_live_positions=LIVE_MAX_OPEN_POSITIONS,
            max_orders_per_day=LIVE_MAX_ORDERS_PER_DAY,
            same_symbol_cooldown_seconds=LIVE_SAME_SYMBOL_COOLDOWN_SECONDS,
            max_consecutive_rejections_or_unknowns=max(1, int(os.getenv("NIBLIT_MT5_LIVE_MAX_FAILURES", "3"))),
            preview_ttl_seconds=float(os.getenv("NIBLIT_MT5_LIVE_TTL_SECONDS", "30.0")),
            max_quote_age_seconds=float(os.getenv("NIBLIT_MT5_LIVE_MAX_QUOTE_AGE", "15.0")),
            max_price_drift_fraction=min(0.0001, max(0.0, float(os.getenv("NIBLIT_MT5_LIVE_MAX_DRIFT", "0.0001")))),
            require_stop_loss=os.getenv("NIBLIT_MT5_LIVE_REQUIRE_SL", "1").strip() != "0",
            require_take_profit=os.getenv("NIBLIT_MT5_LIVE_REQUIRE_TP", "1").strip() != "0",
            allowed_symbols=allowed,
        )


class LiveKillSwitch:
    """Fail-closed kill switch backed by an explicit flag file and/or environment variable."""

    def __init__(self, flag_path: str | Path) -> None:
        self.flag_path = Path(flag_path)

    def tripped_reason(self) -> str | None:
        if os.getenv("NIBLIT_MT5_LIVE_KILL_SWITCH", "").strip() in ("1", "true", "yes", "on"):
            return "NIBLIT_MT5_LIVE_KILL_SWITCH environment variable is active"
        if self.flag_path.exists():
            try:
                content = self.flag_path.read_text(encoding="utf-8").strip()
            except OSError:
                content = ""
            return content or f"Kill-switch flag present at {self.flag_path}"
        return None

    def trip(self, reason: str) -> dict[str, Any]:
        self.flag_path.parent.mkdir(parents=True, exist_ok=True)
        self.flag_path.write_text(reason.strip() or "Manual or circuit-breaker trip", encoding="utf-8")
        return {"tripped": True, "reason": self.tripped_reason(), "flag_path": str(self.flag_path)}

    def clear(self) -> dict[str, Any]:
        if os.getenv("NIBLIT_MT5_LIVE_KILL_SWITCH", "").strip() in ("1", "true", "yes", "on"):
            raise PermissionError("Cannot clear kill switch while NIBLIT_MT5_LIVE_KILL_SWITCH env flag is set")
        if self.flag_path.exists():
            self.flag_path.unlink()
        return {"tripped": False, "reason": None, "flag_path": str(self.flag_path)}


class LiveOrders:
    """Fail-closed two-step (preview -> confirm) live MT5 execution controller.

    Defaults to disabled unless NIBLIT_MT5_LIVE_ENABLED=1 and an explicit real-account
    binding are supplied. Never retries ambiguous ('sending'/'unknown') deliveries.
    """

    def __init__(
        self,
        bridge: Any,
        path: str | Path,
        *,
        expected_live_binding: dict[str, Any] | None = None,
        policy: LiveRiskPolicy | None = None,
        kill_switch: LiveKillSwitch | None = None,
        execution_transport: Callable[[dict[str, Any]], Any] | None = None,
        live_enabled: bool | None = None,
    ) -> None:
        self.bridge = bridge
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.policy = policy or LiveRiskPolicy.from_env()
        self.kill_switch = kill_switch or LiveKillSwitch(self.path.parent / "mt5_live_kill.flag")
        self.execution_transport = execution_transport
        self.live_enabled = (
            os.getenv("NIBLIT_MT5_LIVE_ENABLED", "").strip() in ("1", "true", "yes", "on")
            if live_enabled is None
            else bool(live_enabled)
        )
        self.expected_live_binding = dict(expected_live_binding) if expected_live_binding else None
        if self.expected_live_binding is not None:
            required = {"identity", "environment", "server", "broker", "terminal_id"}
            if not required <= self.expected_live_binding.keys():
                raise ValueError("Live binding missing required identity/broker/server/terminal fields")
            if self.expected_live_binding.get("environment") != "live":
                raise ValueError("Live binding environment must be explicitly 'live'")
        self._lock = threading.RLock()
        with self._db() as db:
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS mt5_live_tickets(
                    id TEXT PRIMARY KEY,
                    created REAL,
                    state TEXT,
                    body TEXT,
                    result TEXT
                )
                """
            )
            db.execute(
                """
                CREATE TABLE IF NOT EXISTS mt5_live_audit(
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL,
                    event TEXT,
                    ticket_id TEXT,
                    detail TEXT
                )
                """
            )

    def _db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=10)
        conn.row_factory = sqlite3.Row
        return conn

    def _audit(self, event: str, ticket_id: str | None, detail: dict[str, Any]) -> None:
        with self._db() as db:
            with db:
                db.execute(
                    "INSERT INTO mt5_live_audit(ts, event, ticket_id, detail) VALUES(?, ?, ?, ?)",
                    (time.time(), event, ticket_id, json.dumps(detail)),
                )

    def status(self) -> dict[str, Any]:
        tripped = self.kill_switch.tripped_reason()
        with self._db() as db:
            unresolved = db.execute(
                "SELECT COUNT(*) AS c FROM mt5_live_tickets WHERE state IN ('sending', 'unknown', 'placed')"
            ).fetchone()["c"]
            recent = [
                dict(r)
                for r in db.execute(
                    "SELECT state, result FROM mt5_live_tickets ORDER BY created DESC LIMIT 10"
                ).fetchall()
            ]
        consecutive_failures = 0
        for row in recent:
            if row["state"] in ("rejected", "unknown"):
                consecutive_failures += 1
            else:
                break
        circuit_open = consecutive_failures >= self.policy.max_consecutive_rejections_or_unknowns
        return {
            "live_enabled": self.live_enabled,
            "transport_wired": callable(self.execution_transport),
            "binding_configured": self.expected_live_binding is not None,
            "kill_switch_tripped": tripped is not None,
            "kill_switch_reason": tripped,
            "circuit_breaker_open": circuit_open,
            "consecutive_failures": consecutive_failures,
            "unresolved_tickets": unresolved,
            "ready_for_live": (
                self.live_enabled
                and callable(self.execution_transport)
                and self.expected_live_binding is not None
                and tripped is None
                and not circuit_open
                and unresolved == 0
            ),
            "orders_today": self._orders_today(),
            "policy": {
                "max_volume": self.policy.max_volume,
                "max_risk_cash_per_trade": self.policy.max_risk_cash_per_trade,
                "max_daily_loss_cash": self.policy.max_daily_loss_cash,
                "max_open_live_positions": self.policy.max_open_live_positions,
                "max_orders_per_day": self.policy.max_orders_per_day,
                "same_symbol_cooldown_seconds": self.policy.same_symbol_cooldown_seconds,
                "require_stop_loss": self.policy.require_stop_loss,
                "require_take_profit": self.policy.require_take_profit,
                "preview_ttl_seconds": self.policy.preview_ttl_seconds,
                "allowed_symbols": list(self.policy.allowed_symbols),
            },
        }

    @staticmethod
    def _utc_day_start(now: float) -> float:
        day = datetime.fromtimestamp(now, tz=timezone.utc).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        return day.timestamp()

    def _orders_today(self, now: float | None = None) -> int:
        now = time.time() if now is None else float(now)
        with self._db() as db:
            return int(db.execute(
                "SELECT COUNT(*) AS c FROM mt5_live_tickets WHERE created >= ? AND state != ?",
                (self._utc_day_start(now), LiveExecutionState.PREVIEW.value),
            ).fetchone()["c"])

    def _symbol_ordered_within(self, symbol: str, window_seconds: float, now: float | None = None) -> bool:
        now = time.time() if now is None else float(now)
        wanted = str(symbol or "").strip()
        if not wanted:
            return False
        with self._db() as db:
            rows = db.execute(
                "SELECT body FROM mt5_live_tickets WHERE created >= ? AND state != ?",
                (now - window_seconds, LiveExecutionState.PREVIEW.value),
            ).fetchall()
        for row in rows:
            try:
                ordered_symbol = str(json.loads(row["body"]).get("intent", {}).get("symbol") or "").strip()
            except (TypeError, ValueError):
                continue
            if ordered_symbol == wanted:
                return True
        return False

    def _check_gates(self, api: Any, account: Any, terminal: Any, body: dict[str, Any]) -> dict[str, Any]:
        if not self.live_enabled:
            raise PermissionError("Live MT5 execution is disabled (set NIBLIT_MT5_LIVE_ENABLED=1 to opt in)")
        if not callable(self.execution_transport):
            raise PermissionError("Live execution transport is not wired")
        if self.expected_live_binding is None:
            raise PermissionError("Explicit verified live account binding is required")
        kill_reason = self.kill_switch.tripped_reason()
        if kill_reason:
            raise PermissionError(f"Live kill switch active: {kill_reason}")

        real_mode = getattr(api, "ACCOUNT_TRADE_MODE_REAL", 2)
        if getattr(account, "trade_mode", None) != real_mode:
            raise PermissionError("Refusing non-REAL account on live execution path")
        if terminal is None or not getattr(terminal, "connected", False):
            raise MT5Unavailable("MT5 terminal is disconnected")
        if not getattr(account, "trade_allowed", False) or not getattr(terminal, "trade_allowed", False):
            raise PermissionError("Account or terminal trading permission is disabled")
        if getattr(terminal, "tradeapi_disabled", False):
            raise PermissionError("MT5 Python trade API is disabled")

        require_known_mt5_account(account, api)
        binding = self.bridge.account_record(api, account, terminal)
        terminal_path = (
            binding.get("terminal_path")
            or getattr(terminal, "path", "")
            or (os.getenv("NIBLIT_MT5_TERMINAL") or PORTABLE_MT5_TERMINAL)
        )
        require_portable_terminal(terminal_path)
        for k, v in self.expected_live_binding.items():
            if binding.get(k) != v:
                raise PermissionError(f"Live account binding mismatch on '{k}'")
        if body.get("account_identity") != self.bridge.identity(account):
            raise PermissionError("Intent account_identity does not match active live account")

        symbol = body.get("symbol", "")
        if self.policy.allowed_symbols and symbol not in self.policy.allowed_symbols:
            raise PermissionError(f"Symbol '{symbol}' is outside the live allow-list")

        volume = body.get("volume")
        if (
            type(volume) not in (int, float)
            or not math.isfinite(volume)
            or volume <= 0
            or volume > LIVE_MAX_VOLUME
            or volume > self.policy.max_volume
        ):
            raise ValueError(
                f"Refusing live volume {volume}: the hard cap is {LIVE_MAX_VOLUME} lots"
            )

        action = body.get("action")
        side = body.get("side")
        if action not in ("open", "close") or side not in ("buy", "sell"):
            raise ValueError("Unsupported live action or side")

        st = self.status()
        if st["unresolved_tickets"] > 0:
            raise ValueError("Unresolved live order ticket exists; reconcile before new orders")
        if st["circuit_breaker_open"]:
            self.kill_switch.trip("Consecutive live rejections/unknowns circuit breaker tripped")
            raise PermissionError("Live circuit breaker tripped consecutive failures")

        positions = api.positions_get()
        if positions is None:
            raise MT5Unavailable("Cannot read live positions")
        live_owned = [p for p in positions if getattr(p, "magic", None) == LIVE_MAGIC]
        if action == "open" and len(live_owned) >= self.policy.max_open_live_positions:
            raise ValueError("Max concurrent live positions reached (1 open live position)")

        now = time.time()
        if self._symbol_ordered_within(symbol, self.policy.same_symbol_cooldown_seconds, now):
            raise ValueError(
                f"A live order on {symbol} was placed within the last 15 minutes; refusing a repeat order"
            )
        if self._orders_today(now) >= self.policy.max_orders_per_day:
            raise ValueError("Only one live order per day is allowed; refusing a second live order")

        # Floating + realized loss check against policy.max_daily_loss_cash
        equity = float(getattr(account, "equity", 0.0) or 0.0)
        balance = float(getattr(account, "balance", 0.0) or 0.0)
        floating_loss = max(0.0, balance - equity)
        if floating_loss >= self.policy.max_daily_loss_cash:
            self.kill_switch.trip(f"Daily/floating loss {floating_loss:.2f} reached cap {self.policy.max_daily_loss_cash:.2f}")
            raise PermissionError("Live daily loss ceiling reached; kill switch tripped")

        return binding

    def preview(self, body: dict[str, Any]) -> dict[str, Any]:
        with LOCK, self._lock:
            api, account, terminal = self.bridge.connect()
            binding = self._check_gates(api, account, terminal, body)

            symbol = body["symbol"]
            info = api.symbol_info(symbol)
            if info is None or not getattr(info, "visible", False):
                raise ValueError("Symbol is not visible in MT5")
            if not (info.volume_min <= body["volume"] <= info.volume_max):
                raise ValueError("Volume outside broker min/max")

            tick = self.bridge.tick(api, symbol, account)
            if not tick.get("fresh") or (tick.get("age_seconds") is None) or tick["age_seconds"] > self.policy.max_quote_age_seconds:
                raise ValueError("Broker quote is stale or unverified")

            positions = api.positions_get()
            if positions is None:
                raise MT5Unavailable("Cannot read live positions")
            live_owned = [p for p in positions if getattr(p, "magic", None) == LIVE_MAGIC]
            if body["action"] == "open" and len(live_owned) >= self.policy.max_open_live_positions:
                raise ValueError("Max concurrent live positions reached")

            side = body["side"]
            order_type = api.ORDER_TYPE_BUY if side == "buy" else api.ORDER_TYPE_SELL
            price = tick["ask"] if side == "buy" else tick["bid"]
            point = float(getattr(info, "point", 0.00001) or 0.00001)
            digits = int(getattr(info, "digits", 5) or 5)

            sl = body.get("stop_loss")
            tp = body.get("take_profit")
            if body["action"] == "open":
                if self.policy.require_stop_loss and (sl is None or not math.isfinite(float(sl))):
                    raise ValueError("Explicit stop_loss is required for live open orders")
                if self.policy.require_take_profit and (tp is None or not math.isfinite(float(tp))):
                    raise ValueError("Explicit take_profit is required for live open orders")
                if sl is not None:
                    sl = round(float(sl), digits)
                    if (side == "buy" and sl >= price) or (side == "sell" and sl <= price):
                        raise ValueError("stop_loss is on the wrong side of entry")
                    est_loss = api.order_calc_profit(order_type, symbol, float(body["volume"]), float(price), float(sl))
                    if est_loss is None or not math.isfinite(float(est_loss)) or float(est_loss) >= 0:
                        raise ValueError("Invalid stop-loss risk calculation")
                    risk_cash = abs(float(est_loss))
                    if risk_cash > self.policy.max_risk_cash_per_trade:
                        raise ValueError(f"Stop risk {risk_cash:.2f} exceeds per-trade cap {self.policy.max_risk_cash_per_trade:.2f}")
                else:
                    risk_cash = None
                if tp is not None:
                    tp = round(float(tp), digits)
                    if (side == "buy" and tp <= price) or (side == "sell" and tp >= price):
                        raise ValueError("take_profit is on the wrong side of entry")
            else:
                pos_ticket = body.get("position_ticket")
                target = next((p for p in live_owned if getattr(p, "ticket", None) == pos_ticket), None)
                if target is None:
                    raise ValueError("Can only close an existing live position owned by LIVE_MAGIC")
                risk_cash = 0.0

            request: dict[str, Any] = {
                "action": api.TRADE_ACTION_DEAL,
                "symbol": symbol,
                "volume": float(body["volume"]),
                "type": api.ORDER_TYPE_SELL if (body["action"] == "close" and getattr(target, "type", 0) == api.ORDER_TYPE_BUY) else (
                    api.ORDER_TYPE_BUY if body["action"] == "close" else order_type
                ),
                "price": float(price),
                "deviation": 10,
                "magic": LIVE_MAGIC,
                "type_time": api.ORDER_TIME_GTC,
                "type_filling": api.ORDER_FILLING_IOC,
            }
            if body["action"] == "open":
                if sl is not None:
                    request["sl"] = sl
                if tp is not None:
                    request["tp"] = tp
            else:
                request["position"] = int(body["position_ticket"])

            check = api.order_check(request)
            if check is None or getattr(check, "retcode", -1) != 0:
                raise ValueError(f"Broker order_check rejected: {getattr(check, 'comment', 'no detail')}")

            ticket_id = os.urandom(16).hex()
            request["comment"] = f"niblit_live_{ticket_id[:10]}"
            review = {
                "mode": "live",
                "symbol": symbol,
                "action": body["action"],
                "side": side,
                "volume": float(body["volume"]),
                "price": float(price),
                "stop_loss": request.get("sl"),
                "take_profit": request.get("tp"),
                "estimated_stop_risk": risk_cash,
                "max_price_drift": max(10 * point, abs(float(price)) * self.policy.max_price_drift_fraction),
                "account_binding": binding,
            }
            payload = {"intent": body, "request": request, "review": review}
            now = time.time()
            with self._db() as db:
                with db:
                    db.execute(
                        "INSERT INTO mt5_live_tickets(id, created, state, body, result) VALUES(?, ?, ?, ?, ?)",
                        (ticket_id, now, LiveExecutionState.PREVIEW.value, json.dumps(payload), None),
                    )
            self._audit("preview_created", ticket_id, {"symbol": symbol, "action": body["action"], "volume": body["volume"]})
            return {"ticket": ticket_id, "review": review, "expires_in": self.policy.preview_ttl_seconds}

    def confirm(self, ticket_id: str) -> dict[str, Any]:
        with LOCK, self._lock:
            with self._db() as db:
                row = db.execute("SELECT * FROM mt5_live_tickets WHERE id=?", (ticket_id,)).fetchone()
                if row is None:
                    raise ValueError("Unknown live order ticket")
                if row["state"] != LiveExecutionState.PREVIEW.value:
                    return {
                        "state": row["state"],
                        "result": json.loads(row["result"]) if row["result"] else None,
                        "mode": "live",
                        "idempotent_replay": True,
                    }
                if time.time() - float(row["created"]) > self.policy.preview_ttl_seconds:
                    raise ValueError("Live preview ticket expired; create a fresh preview")

            stored = json.loads(row["body"])
            intent = stored["intent"]
            orig_req = stored["request"]
            orig_review = stored["review"]

            api, account, terminal = self.bridge.connect()
            binding = self._check_gates(api, account, terminal, intent)
            if binding != orig_review.get("account_binding"):
                raise PermissionError("Live account/terminal binding changed between preview and confirm")

            tick = self.bridge.tick(api, intent["symbol"], account)
            fresh_price = tick["ask"] if orig_req["type"] == api.ORDER_TYPE_BUY else tick["bid"]
            drift = abs(float(fresh_price) - float(orig_req["price"]))
            if drift > float(orig_review["max_price_drift"]):
                raise ValueError(f"Price drift {drift} exceeded max_price_drift {orig_review['max_price_drift']}")

            send_req = dict(orig_req)
            send_req["price"] = float(fresh_price)

            with self._db() as db:
                with db:
                    db.execute(
                        "UPDATE mt5_live_tickets SET state=? WHERE id=?",
                        (LiveExecutionState.SENDING.value, ticket_id),
                    )
            self._audit("delivery_sending", ticket_id, {"symbol": send_req["symbol"], "price": send_req["price"]})

            try:
                resp = self.execution_transport(send_req)
            except Exception as exc:
                res = {"error": str(exc), "message": "Live delivery uncertain; inspect MT5 before any retry"}
                with self._db() as db:
                    with db:
                        db.execute(
                            "UPDATE mt5_live_tickets SET state=?, result=? WHERE id=?",
                            (LiveExecutionState.UNKNOWN.value, json.dumps(res), ticket_id),
                        )
                self._audit("delivery_unknown", ticket_id, res)
                return {"state": LiveExecutionState.UNKNOWN.value, "result": res, "mode": "live"}

            if resp is None:
                res = {"message": "Empty broker response; inspect MT5 before any retry"}
                state = LiveExecutionState.UNKNOWN.value
            else:
                res = {
                    k: getattr(resp, k, None)
                    for k in ("retcode", "deal", "order", "volume", "price", "comment")
                }
                retcode = res.get("retcode")
                if retcode == 10009:
                    state = LiveExecutionState.FILLED.value
                elif retcode == 10010:
                    state = LiveExecutionState.PARTIAL.value
                elif retcode == 10008:
                    state = LiveExecutionState.PLACED.value
                elif retcode in (10012, 10031):
                    state = LiveExecutionState.UNKNOWN.value
                else:
                    state = LiveExecutionState.REJECTED.value

            with self._db() as db:
                with db:
                    db.execute(
                        "UPDATE mt5_live_tickets SET state=?, result=? WHERE id=?",
                        (state, json.dumps(res), ticket_id),
                    )
            self._audit("delivery_completed", ticket_id, {"state": state, "result": res})
            return {"state": state, "result": res, "mode": "live"}

    def ticket_review(self, ticket_id: str) -> dict[str, Any] | None:
        """Read a stored live preview without changing state or sending anything."""
        with self._db() as db:
            row = db.execute("SELECT * FROM mt5_live_tickets WHERE id=?", (ticket_id,)).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["body"])
        except (TypeError, ValueError):
            return None
        return {"ticket": row["id"], "created": row["created"], "state": row["state"],
                "intent": payload.get("intent"), "request": payload.get("request"),
                "review": payload.get("review")}

    def reconcile(self) -> dict[str, Any]:
        from datetime import datetime, timedelta, timezone

        with LOCK, self._lock:
            api, account, _ = self.bridge.connect()
            positions = api.positions_get()
            if positions is None:
                raise MT5Unavailable("Cannot read live positions for reconciliation")
            deals = api.history_deals_get(
                datetime.now(timezone.utc) - timedelta(days=2),
                datetime.now(timezone.utc) + timedelta(days=1),
            )
            if deals is None:
                raise MT5Unavailable("Cannot read live deal history for reconciliation")

            resolved = 0
            with self._db() as db:
                rows = db.execute(
                    "SELECT * FROM mt5_live_tickets WHERE state IN ('sending', 'unknown', 'placed')"
                ).fetchall()
                for row in rows:
                    comment_prefix = f"niblit_live_{row['id'][:10]}"
                    matches = [
                        d
                        for d in deals
                        if getattr(d, "magic", None) == LIVE_MAGIC
                        and str(getattr(d, "comment", "")).startswith(comment_prefix)
                    ]
                    if matches:
                        deal_ticket = getattr(matches[0], "ticket", None)
                        with db:
                            db.execute(
                                "UPDATE mt5_live_tickets SET state=?, result=? WHERE id=?",
                                (
                                    LiveExecutionState.RECONCILED.value,
                                    json.dumps({"reconciled_deal": deal_ticket}),
                                    row["id"],
                                ),
                            )
                        resolved += 1
            self._audit("reconcile", None, {"resolved": resolved})
            return {
                "resolved": resolved,
                "live_open_positions": len([p for p in positions if getattr(p, "magic", None) == LIVE_MAGIC]),
            }
