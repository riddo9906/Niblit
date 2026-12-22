"""One thin trade path: adapter preview -> single-use Core ticket -> Cloud executor.

Core owns the decision. The MT5 adapter supplies market data. Cloud is the only
broker executor and may send only after Core consumes a bound approval and
issues a single-use execution lease. Live orders stay off until the operator's
explicit switch is on and never run without the human yes on the ticket.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx
from fastapi import HTTPException

from modules import approval_authority, executor_api, trade_protection
from modules.mt5_live_orders import (
    LIVE_MAX_OPEN_POSITIONS,
    LIVE_MAX_ORDERS_PER_DAY,
    LIVE_MAX_VOLUME,
    LIVE_SAME_SYMBOL_COOLDOWN_SECONDS,
)
from modules.trading_control_api import DEFAULT_CLOUD, CLOUD_URL_ENV, cloud_post

TOOL_NAME = "mt5.trade_order"
PRINCIPAL = "human.local_operator"
APPROVER_ROLE = "niblit.operator"
CHANNEL = "operator_ui"
DEFAULT_TICKET_TTL_SECONDS = 120
ADAPTER_URL_ENV = "NIBLIT_MT5_ADAPTER_URL"
DEFAULT_ADAPTER_URL = "http://127.0.0.1:8793"
LIVE_SWITCH_ENV = "NIBLIT_TRADE_LIVE_SWITCH_FILE"
CONFIRM_ENABLE = "ENABLE_LIVE_ORDERS"
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,40}$")


class TradePathError(Exception):
    def __init__(self, code: str, detail: str = "", status: int = 409) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code
        self.status = status


def _adapter_base() -> str:
    return (os.getenv(ADAPTER_URL_ENV) or DEFAULT_ADAPTER_URL).strip().rstrip("/")


def _adapter_get(path: str) -> dict[str, Any]:
    try:
        with httpx.Client(base_url=_adapter_base(), timeout=10.0, trust_env=False) as client:
            response = client.get(path)
    except httpx.HTTPError as exc:
        raise TradePathError("adapter_unavailable", f"MT5 adapter unreachable: {type(exc).__name__}", 503) from exc
    try:
        payload = response.json()
    except ValueError as exc:
        raise TradePathError("adapter_unavailable", "MT5 adapter returned non-JSON", 503) from exc
    if response.status_code >= 400 or not isinstance(payload, dict):
        detail = payload.get("error") if isinstance(payload, dict) else f"http_{response.status_code}"
        raise TradePathError("adapter_unavailable", f"MT5 adapter refused read: {detail}", 503)
    return payload


def _cloud_post(path: str, body: dict[str, Any]) -> dict[str, Any]:
    try:
        return cloud_post(path, body)
    except HTTPException as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"code": str(exc.detail)}
        raise TradePathError(
            str(detail.get("code") or "cloud_refused"),
            str(detail.get("detail") or detail.get("code") or "Cloud refused the order"),
            int(exc.status_code),
        ) from exc


def _descriptor_switch_value() -> str:
    """Read the switch path declared in the one runtime descriptor."""
    try:
        from modules.runtime_descriptor import block
        env = block("core").get("env")
        if isinstance(env, Mapping):
            return str(env.get(LIVE_SWITCH_ENV) or "").strip()
    except Exception:
        return ""
    return ""


def _switch_path() -> Path:
    """One switch file for every Core run: env override, then descriptor, then repo default."""
    raw = (os.getenv(LIVE_SWITCH_ENV) or "").strip() or _descriptor_switch_value()
    if raw:
        return Path(raw)
    return Path(__file__).resolve().parents[1] / "runtime" / "trading-desk" / "trade-live-switch.json"


def live_enabled() -> bool:
    path = _switch_path()
    if not path.is_file():
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(data, dict) and data.get("enabled") is True


def set_live_enabled(enabled: bool, *, confirm: str = "", actor: str = "local-operator") -> dict[str, Any]:
    if enabled and str(confirm or "").strip() != CONFIRM_ENABLE:
        raise TradePathError(
            "live_switch_confirmation_required",
            f"Send confirm={CONFIRM_ENABLE} to enable live orders.",
            428,
        )
    path = _switch_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    state = {"enabled": bool(enabled), "set_at": time.time(), "set_by": str(actor)[:120]}
    path.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    return {**state, "max_lots": LIVE_MAX_VOLUME, "path": str(path)}


def _utc_day_start(now: float) -> float:
    day = datetime.fromtimestamp(now, tz=timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return day.timestamp()


def _ticket_history(environment: str, limit: int = 100) -> list[dict[str, Any]]:
    workspace = f"mt5-trade:{environment}"
    rows = approval_authority.approval_history(TOOL_NAME, limit=limit)
    return [row for row in rows if str(row.get("workspace_root") or "") == workspace]


def _cap_state(
    environment: str,
    symbol: str,
    open_positions: int,
    *,
    now: float | None = None,
) -> dict[str, Any]:
    current = time.time() if now is None else float(now)
    day_start = _utc_day_start(current)
    window_start = current - LIVE_SAME_SYMBOL_COOLDOWN_SECONDS
    wanted = str(symbol or "").strip().upper()
    orders_today = 0
    same_symbol_last: float | None = None
    # The daily and 15-minute caps are live-order caps: demo tickets never use them.
    for row in _ticket_history("live"):
        consumed_at = row.get("consumed_at")
        if consumed_at is None:
            continue
        try:
            consumed = float(consumed_at)
        except (TypeError, ValueError):
            continue
        if consumed >= day_start:
            orders_today += 1
        if consumed >= window_start:
            action = row.get("action") if isinstance(row.get("action"), dict) else {}
            if str(action.get("symbol") or "").strip().upper() == wanted:
                same_symbol_last = consumed if same_symbol_last is None else max(same_symbol_last, consumed)
    same_symbol_blocked = same_symbol_last is not None and same_symbol_last >= window_start
    retry_after = max(0.0, same_symbol_last + LIVE_SAME_SYMBOL_COOLDOWN_SECONDS - current) if same_symbol_blocked else 0.0
    return {
        "max_lots": LIVE_MAX_VOLUME,
        "max_open_positions": LIVE_MAX_OPEN_POSITIONS,
        "max_orders_per_day": LIVE_MAX_ORDERS_PER_DAY,
        "same_symbol_cooldown_seconds": LIVE_SAME_SYMBOL_COOLDOWN_SECONDS,
        "open_positions_now": int(open_positions),
        "orders_used_today": int(orders_today),
        "orders_remaining_today": max(0, int(LIVE_MAX_ORDERS_PER_DAY) - int(orders_today)),
        "same_symbol_15m": {
            "blocked": bool(same_symbol_blocked),
            "window_seconds": LIVE_SAME_SYMBOL_COOLDOWN_SECONDS,
            "retry_after_seconds": round(retry_after, 1) if same_symbol_blocked else 0,
        },
        "checked_at": current,
    }


def _finite_positive(value: Any, field: str, *, required: bool = True) -> float | None:
    if value is None or value == "":
        if required:
            raise TradePathError("trade_args_invalid", f"{field} is required", 422)
        return None
    if isinstance(value, bool):
        raise TradePathError("trade_args_invalid", f"{field} must be a number", 422)
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise TradePathError("trade_args_invalid", f"{field} must be a number", 422) from exc
    if not math.isfinite(number) or number <= 0:
        raise TradePathError("trade_args_invalid", f"{field} must be a positive finite number", 422)
    return number


def _normalise_request(body: Mapping[str, Any], *, require_action_open: bool = True) -> dict[str, Any]:
    if not isinstance(body, Mapping):
        raise TradePathError("trade_args_invalid", "Request body must be an object", 422)
    environment = str(body.get("environment") or "demo").strip().lower()
    if environment not in {"demo", "live"}:
        raise TradePathError("environment_invalid", "environment must be demo or live", 422)
    action = str(body.get("action") or "open").strip().lower()
    if require_action_open and action != "open":
        raise TradePathError("trade_args_invalid", "This path places open orders only", 422)
    symbol = str(body.get("symbol") or "").strip()
    if not _SYMBOL_RE.fullmatch(symbol):
        raise TradePathError("trade_args_invalid", "symbol is required", 422)
    side = str(body.get("side") or "").strip().lower()
    if side not in {"buy", "sell"}:
        raise TradePathError("trade_args_invalid", "side must be buy or sell", 422)
    volume = _finite_positive(body.get("volume"), "volume")
    stop_loss = _finite_positive(body.get("stop_loss", body.get("sl")), "stop_loss", required=False)
    take_profit = _finite_positive(body.get("take_profit", body.get("tp")), "take_profit", required=False)
    return {
        "environment": environment,
        "symbol": symbol,
        "side": side,
        "volume": float(volume),
        "stop_loss": stop_loss,
        "take_profit": take_profit,
    }


def _account_identity(account: Mapping[str, Any]) -> str:
    value = str(account.get("account") or "").strip()
    if not value:
        raise TradePathError("adapter_unavailable", "Adapter account identity unavailable", 503)
    return value


def _executing_identity(account_id: str) -> str:
    return "mt5-trade:" + account_id


def _check_caps(
    environment: str,
    caps: Mapping[str, Any],
    volume: float,
) -> None:
    if volume > LIVE_MAX_VOLUME:
        raise TradePathError(
            "over_max_lots",
            f"Volume {volume} exceeds the {LIVE_MAX_VOLUME} lot cap.",
        )
    if int(caps["open_positions_now"]) >= LIVE_MAX_OPEN_POSITIONS:
        raise TradePathError(
            "max_open_positions",
            f"Open position cap reached ({caps['open_positions_now']} open; maximum {LIVE_MAX_OPEN_POSITIONS}).",
        )
    if environment == "live":
        if caps["same_symbol_15m"]["blocked"]:
            raise TradePathError(
                "same_symbol_15m",
                f"A live order on this symbol was placed within the last 15 minutes; retry after {caps['same_symbol_15m']['retry_after_seconds']} seconds.",
            )
        if int(caps["orders_used_today"]) >= LIVE_MAX_ORDERS_PER_DAY:
            raise TradePathError(
                "max_orders_per_day",
                f"Only {LIVE_MAX_ORDERS_PER_DAY} live order per day is allowed; used {caps['orders_used_today']} today.",
            )


def _adapter_snapshot(environment: str, symbol: str) -> dict[str, Any]:
    account = _adapter_get("/v1/account")
    classification = str(account.get("classification") or "").strip().upper()
    expected = "DEMO" if environment == "demo" else "LIVE"
    if classification != expected:
        raise TradePathError(
            "account_class_mismatch",
            f"{environment} order requires a {expected} adapter account; adapter reports {classification or 'UNKNOWN'}.",
        )
    account_id = _account_identity(account)
    spec = _adapter_get(f"/v1/symbol/{symbol}")
    if not bool(spec.get("tradable")):
        raise TradePathError("symbol_not_tradable", f"{symbol} is not fully tradable.", 409)
    tick = _adapter_get(f"/v1/tick/{symbol}")
    if not bool(tick.get("fresh")):
        raise TradePathError(
            "quote_stale",
            f"{symbol} quote is stale or invalid (age {tick.get('age_seconds')}s); no order preview created.",
        )
    bid = float(tick.get("bid") or 0.0)
    ask = float(tick.get("ask") or 0.0)
    if not (math.isfinite(bid) and math.isfinite(ask) and bid > 0 and ask > 0 and ask >= bid):
        raise TradePathError("quote_stale", f"{symbol} tick is not usable.")
    positions_payload = _adapter_get("/v1/positions")
    positions = positions_payload.get("positions")
    if not isinstance(positions, list):
        raise TradePathError("adapter_unavailable", "Adapter positions list unavailable", 503)
    return {
        "account_id": account_id,
        "classification": classification,
        "spec": spec,
        "tick": tick,
        "bid": bid,
        "ask": ask,
        "open_positions": len(positions),
    }


def _adapter_candles(symbol: str) -> list[dict[str, Any]]:
    """Closed M5 bars from the adapter, used only for protection maths."""
    try:
        payload = _adapter_get(
            f"/v1/rates/{symbol}?timeframe={trade_protection.ATR_TIMEFRAME}&"
            f"start_pos=1&count={max(64, trade_protection.MIN_BARS + 10)}"
        )
    except TradePathError as exc:
        raise TradePathError(
            "protection_unavailable",
            f"{symbol} protection price history unavailable: {exc.detail}",
            503,
        ) from exc
    candles = payload.get("candles")
    if not isinstance(candles, list) or len(candles) < trade_protection.MIN_BARS:
        raise TradePathError(
            "protection_unavailable",
            f"{symbol} has fewer than {trade_protection.MIN_BARS} closed bars for the protection policy.",
            503,
        )
    return candles


def _price_for(side: str, snapshot: Mapping[str, Any]) -> float:
    raw = snapshot["ask"] if side == "buy" else snapshot["bid"]
    digits = int(snapshot["spec"].get("digits", 5) or 5)
    return round(float(raw), digits)


def _validate_volume_against_broker(volume: float, spec: Mapping[str, Any]) -> None:
    vmin = float(spec.get("volume_min") or 0.01)
    vmax = float(spec.get("volume_max") or math.inf)
    step = float(spec.get("volume_step") or 0.01)
    if volume < vmin or (math.isfinite(vmax) and volume > vmax):
        raise TradePathError("volume_invalid", f"Volume {volume} is outside broker range {vmin}..{vmax}.", 422)
    if step > 0:
        steps = round((volume - vmin) / step)
        aligned = round(vmin + steps * step, 8)
        if abs(aligned - volume) > step / 1000.0:
            raise TradePathError("volume_invalid", f"Volume {volume} does not match broker step {step}.", 422)


def preview(body: Mapping[str, Any], *, now: float | None = None) -> dict[str, Any]:
    request = _normalise_request(body)
    environment = request["environment"]
    if environment == "live" and not live_enabled():
        raise TradePathError("live_disabled", "Live orders are switched off. Flip the explicit live switch first.", 409)
    symbol = request["symbol"]
    snapshot = _adapter_snapshot(environment, symbol)
    _validate_volume_against_broker(request["volume"], snapshot["spec"])
    caps = _cap_state(environment, symbol, snapshot["open_positions"], now=now)
    _check_caps(environment, caps, request["volume"])
    price = _price_for(request["side"], snapshot)
    candles = _adapter_candles(symbol)
    try:
        protection = trade_protection.build_protection(
            request["side"], snapshot["bid"], snapshot["ask"], snapshot["spec"], candles,
            stop_loss=request["stop_loss"], take_profit=request["take_profit"],
        )
    except trade_protection.ProtectionError as exc:
        status = 503 if exc.code == "protection_unavailable" else 422
        raise TradePathError(exc.code, exc.detail, status) from exc
    stop_loss = protection["stop_loss"]
    take_profit = protection["take_profit"]
    executing_identity = _executing_identity(snapshot["account_id"])
    action = {
        "tool": TOOL_NAME,
        "environment": environment,
        "symbol": symbol,
        "side": request["side"],
        "volume": request["volume"],
        "price": price,
        "bid": snapshot["bid"],
        "ask": snapshot["ask"],
        "sl": stop_loss,
        "tp": take_profit,
        "protection": protection,
        "account_identity": snapshot["account_id"],
        "executing_identity": executing_identity,
    }
    preview_obj = {
        "symbol": symbol,
        "side": request["side"],
        "lots": request["volume"],
        "current_price": price,
        "price_side": "ask" if request["side"] == "buy" else "bid",
        "bid": snapshot["bid"],
        "ask": snapshot["ask"],
        "digits": int(snapshot["spec"].get("digits", 5) or 5),
        "quote_age_seconds": snapshot["tick"].get("age_seconds"),
        "quote_source": snapshot["tick"].get("source") or "mt5_adapter_tick",
        "account_identity": snapshot["account_id"],
        "account_classification": snapshot["classification"],
        "cap_state": caps,
        "max_lots": caps["max_lots"],
        "open_positions_now": caps["open_positions_now"],
        "orders_used_today": caps["orders_used_today"],
        "same_symbol_15m": caps["same_symbol_15m"],
        "stop_loss": stop_loss,
        "take_profit": take_profit,
        "protection": protection,
        "protection_policy": trade_protection.policy(),
    }
    workspace = f"mt5-trade:{environment}"
    try:
        record = approval_authority.issue_approval(
            principal_id=PRINCIPAL,
            tool_name=TOOL_NAME,
            workspace_root=workspace,
            action=action,
            ttl_seconds=DEFAULT_TICKET_TTL_SECONDS,
            preview=preview_obj,
        )
    except approval_authority.ApprovalAuthorityError as exc:
        raise TradePathError(exc.code, exc.detail, 409) from exc
    return {
        "ticket": record["approval_id"],
        "ticket_id": record["approval_id"],
        "approval_id": record["approval_id"],
        "action_digest": record["action_digest"],
        "expires_at": record["expires_at"],
        "expires_in": DEFAULT_TICKET_TTL_SECONDS,
        "single_use": True,
        "environment": environment,
        "live_enabled": live_enabled(),
        "approval_required": environment == "live",
        "preview": preview_obj,
        "review": preview_obj,
        "authority": "niblit-core",
    }


def _read_ticket(ticket_id: str, expected_action_digest: str) -> tuple[dict[str, Any], dict[str, Any], str, str]:
    supplied = str(ticket_id or "").strip()
    if not supplied:
        raise TradePathError("ticket_unknown", "Ticket id is required.", 404)
    row = approval_authority.approval_record(supplied)
    if row is None or str(row.get("tool_name") or "") != TOOL_NAME:
        raise TradePathError("ticket_unknown", "Order ticket not found.", 404)
    workspace = str(row.get("workspace_root") or "")
    if workspace not in {"mt5-trade:demo", "mt5-trade:live"}:
        raise TradePathError("ticket_unknown", "Order ticket not found.", 404)
    environment = workspace.split(":", 1)[1]
    action = row.get("action")
    if not isinstance(action, dict):
        raise TradePathError("ticket_unknown", "Stored order ticket has no action binding.", 404)
    expected = str(expected_action_digest or "").strip()
    if not expected:
        raise TradePathError("binding_missing", "action_digest from the preview is required.", 422)
    rebuilt = approval_authority.canonical_action_digest(
        principal_id=str(row.get("principal_id") or ""),
        tool_name=TOOL_NAME,
        workspace_root=workspace,
        action=action,
    )
    stored_digest = str(row.get("action_digest") or "")
    if not hmac.compare_digest(expected, stored_digest) or not hmac.compare_digest(rebuilt, stored_digest):
        raise TradePathError("binding_mismatch", "Ticket is not bound to this exact order action.", 409)
    return row, action, environment, supplied


def _effective_status(row: Mapping[str, Any], now: float) -> str:
    status = str(row.get("status") or "pending")
    if status in {"pending", "approved"} and float(row.get("expires_at") or 0) <= now:
        return "expired"
    return status


def confirm(
    ticket_id: str,
    *,
    expected_action_digest: str,
    approve: bool = False,
    actor: str = "local-operator",
    now: float | None = None,
) -> dict[str, Any]:
    row, action, environment, supplied = _read_ticket(ticket_id, expected_action_digest)
    current = time.time() if now is None else float(now)
    status = _effective_status(row, current)
    if status == "consumed":
        raise TradePathError("approval_replayed", "This single-use order ticket was already used.", 409)
    if status == "denied":
        raise TradePathError("approval_denied", "This order ticket was denied.", 409)
    if status == "expired":
        raise TradePathError("approval_expired", "This order ticket expired; create a fresh preview.", 410)
    if status not in {"pending", "approved"}:
        raise TradePathError("ticket_unavailable", f"Ticket is {status}.", 409)
    if environment == "live":
        if not live_enabled():
            raise TradePathError("live_disabled", "Live orders are switched off.", 409)
        if status == "pending" and approve is not True:
            raise TradePathError(
                "explicit_approval_required",
                "Live order needs the operator's explicit yes on the approval card.",
                428,
            )

    if action.get("sl") in (None, "") or action.get("tp") in (None, ""):
        raise TradePathError(
            "protection_required",
            "This ticket has no bound stop loss and take profit; create a fresh preview.",
            409,
        )

    # Re-check adapter state and caps at confirm time, so a second ticket cannot
    # slip through beside the first one.
    symbol = str(action.get("symbol") or "")
    snapshot = _adapter_snapshot(environment, symbol)
    if snapshot["account_id"] != str(action.get("account_identity") or ""):
        raise TradePathError("account_changed", "Broker account changed since preview; create a fresh preview.", 409)
    caps = _cap_state(environment, symbol, snapshot["open_positions"], now=current)
    _check_caps(environment, caps, float(action.get("volume") or 0.0))
    try:
        trade_protection.validate_levels(
            str(action["side"]), _price_for(str(action["side"]), snapshot),
            action.get("sl"), action.get("tp"), snapshot["spec"],
            bid=snapshot["bid"], ask=snapshot["ask"],
        )
    except trade_protection.ProtectionError as exc:
        raise TradePathError(
            exc.code,
            f"{exc.detail}; create a fresh preview for the current quote.",
            409 if exc.code == "protection_invalid" else 422,
        ) from exc
    expected_identity = _executing_identity(snapshot["account_id"])
    if expected_identity != str(action.get("executing_identity") or ""):
        raise TradePathError("executor_identity_mismatch", "Executor identity changed since preview.", 409)

    workspace = str(row["workspace_root"])
    principal = str(row["principal_id"])
    if status == "pending":
        approved_by = actor if environment == "live" else "trade-path-demo-no-approval"
        try:
            approval_authority.approve_approval(
                approval_id=supplied,
                principal_id=principal,
                tool_name=TOOL_NAME,
                workspace_root=workspace,
                action=action,
                approved_by=approved_by,
                approver_role=APPROVER_ROLE,
                channel=CHANNEL,
                now=current,
            )
        except approval_authority.ApprovalAuthorityError as exc:
            if exc.code == "approval_already_decided":
                latest = approval_authority.approval_record(supplied)
                if latest is not None and str(latest.get("status")) == "consumed":
                    raise TradePathError("approval_replayed", "This single-use order ticket was already used.", 409) from exc
            raise TradePathError(exc.code, exc.detail, 409) from exc
    try:
        approval_authority.consume_approval(
            approval_id=supplied,
            principal_id=principal,
            tool_name=TOOL_NAME,
            workspace_root=workspace,
            action=action,
            now=current,
        )
    except approval_authority.ApprovalAuthorityError as exc:
        code = "approval_replayed" if exc.code == "approval_replayed" else exc.code
        raise TradePathError(code, exc.detail, 409) from exc

    ticket_payload = {
        "symbol": symbol,
        "side": str(action["side"]),
        "volume": float(action["volume"]),
        "price": float(action["price"]),
        "sl": action.get("sl"),
        "tp": action.get("tp"),
        "executing_identity": str(action["executing_identity"]),
    }
    trace_id = "trade-" + uuid.uuid4().hex
    try:
        core_approval = executor_api.issue_approval(
            ticket_payload=ticket_payload,
            trace_id=trace_id,
            ttl_seconds=DEFAULT_TICKET_TTL_SECONDS,
        )
    except executor_api.ExecutorAuthorityError as exc:
        raise TradePathError(exc.code, exc.detail, 409) from exc
    if ticket_payload["sl"] is None or ticket_payload["tp"] is None:
        raise TradePathError(
            "protection_required", "Every order requires a stop loss and take profit.", 409)
    order_request = {
        "symbol": symbol,
        "side": ticket_payload["side"],
        "volume": ticket_payload["volume"],
        "price": ticket_payload["price"],
        "deviation": 200,
        "stop_loss": float(ticket_payload["sl"]),
        "take_profit": float(ticket_payload["tp"]),
    }
    result = _cloud_post(
        "/trading/governed/trade/dispatch",
        {
            "environment": environment,
            "approval_id": core_approval["approval_id"],
            "trace_id": trace_id,
            "order_request": order_request,
            "ticket": ticket_payload,
            "actor": str(actor)[:80],
        },
    )
    return {
        "ok": True,
        "ticket_id": supplied,
        "approval_id": supplied,
        "action_digest": str(row["action_digest"]),
        "environment": environment,
        "approval_consumed": True,
        "single_use": True,
        "actor": str(actor)[:80],
        "core_approval": core_approval,
        "trace_id": trace_id,
        "execution": result,
        "dispatched": bool(result.get("dispatched")),
        "fill": result.get("fill"),
        "position": result.get("position"),
        "positions_after": result.get("positions_after"),
        "broker_response": result.get("broker_response"),
        "audit": result.get("receipt") or result.get("audit"),
        "preview": row.get("preview"),
    }


def deny(
    ticket_id: str,
    *,
    expected_action_digest: str,
    note: str = "",
    actor: str = "local-operator",
) -> dict[str, Any]:
    row, action, environment, supplied = _read_ticket(ticket_id, expected_action_digest)
    current = time.time()
    status = _effective_status(row, current)
    if status != "pending":
        raise TradePathError("approval_not_pending", f"Ticket is {status}; only a pending ticket can be denied.", 409)
    try:
        result = approval_authority.deny_approval(
            approval_id=supplied,
            principal_id=str(row["principal_id"]),
            tool_name=TOOL_NAME,
            workspace_root=str(row["workspace_root"]),
            action=action,
            denied_by=actor,
            denied_role=APPROVER_ROLE,
            channel=CHANNEL,
        )
    except approval_authority.ApprovalAuthorityError as exc:
        raise TradePathError(exc.code, exc.detail, 409) from exc
    return {"ticket_id": supplied, "approval_id": supplied, "action_digest": row["action_digest"],
            "environment": environment, "approval": result, "sent": False, "note": note}


def live_status() -> dict[str, Any]:
    pending: list[dict[str, Any]] = []
    for row in approval_authority.approval_history(TOOL_NAME, limit=50):
        if row.get("workspace_root") != "mt5-trade:live":
            continue
        status = _effective_status(row, time.time())
        if status == "pending":
            pending.append({**row, "effective_status": status})
    now = time.time()
    caps = _cap_state("live", "", 0, now=now)
    return {
        "live_enabled": live_enabled(),
        "switch_confirm_phrase": CONFIRM_ENABLE,
        "max_lots": LIVE_MAX_VOLUME,
        "max_open_positions": LIVE_MAX_OPEN_POSITIONS,
        "max_orders_per_day": LIVE_MAX_ORDERS_PER_DAY,
        "same_symbol_cooldown_seconds": LIVE_SAME_SYMBOL_COOLDOWN_SECONDS,
        "orders_used_today": caps["orders_used_today"],
        "pending_approvals": pending,
        "approval_tool": TOOL_NAME,
        "protection_policy": trade_protection.policy(),
        "switch_file": str(_switch_path()),
        "checked_at": now,
    }


__all__ = [
    "TradePathError", "preview", "confirm", "deny", "live_enabled",
    "set_live_enabled", "live_status", "TOOL_NAME", "CONFIRM_ENABLE",
]
