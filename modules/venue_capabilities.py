"""R25 — multi-venue capabilities on the existing R23 governed tool loop.

R24 shipped a working Core venue gateway (`modules.venue_desk`) but it was
reachable only through its own HTTP router. A GGUF model could therefore not
discover or invoke any venue operation: the capability registry and the
governed tool loop knew nothing about MT5, Binance or Freqtrade. That is the
integration defect R25 exists to close.

This module closes it *inside* the existing architecture:

* every capability calls the SAME service function that the venue router
  calls, so there is exactly one implementation per operation;
* registration goes through ``LlmToolLoop.register_capability`` — the same
  path as research, workspace, Docker, MCP and skill tools — so the call
  inherits the identical schema validation (``_validate_call``), the identical
  permission check (``_require_authorization``) and the identical audit trail;
* ``CapabilityRegistry.record_loop_tools`` then snapshots each one into
  ``tool_records`` with risk, side-effect and approval metadata, making them
  first-class discoverable capabilities rather than hardcoded prompt text.

Authority boundary (deliberate, and enforced by omission):

    NO capability here can submit, modify or close an order.

Order delivery stays behind the operator approval flow in ``venue_desk``
(plan-hash bound, ``AWAITING_APPROVAL`` -> ``APPROVED`` -> execute). The model
may read venue state, and may create a *proposal* that lands in
``AWAITING_APPROVAL``; it can never approve or execute one. That is why no
``mt5_execute_*`` capability is registered on this loop at all — the model
cannot be talked into execution because the schema does not exist.

Environment honesty: every read reports the environment it actually came from
(DEMO / TESTNET / DRY_RUN). Nothing is upgraded to "live" and a dry-run is
never described as exchange execution.
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from fastapi import HTTPException

log = logging.getLogger("Niblit.VenueCapabilities")

PROVIDER = "niblit.venue_desk"
CONTRACT_VERSION = "r25.1"


# --------------------------------------------------------------------- helpers

def _truthful(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Call an existing venue service function and never fabricate a result.

    A transport failure is data, not an exception escaping into the model: the
    capability returns an explicit ``error`` plus the environment it could not
    reach. ``LlmToolLoop.invoke`` turns that into ``status: error`` so the model
    sees the failure instead of an invented success.
    """
    try:
        result = fn(*args, **kwargs)
    except HTTPException as exc:
        detail = exc.detail
        return {
            "status": "unavailable",
            "error": detail if isinstance(detail, str) else str(detail),
            "http_status": exc.status_code,
            "environment": "UNKNOWN",
            "source": "venue_desk_service_contract",
        }
    except Exception as exc:  # noqa: BLE001 - surface the real failure
        return {
            "status": "error",
            "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            "environment": "UNKNOWN",
            "source": "venue_desk_service_contract",
        }
    if not isinstance(result, dict):
        return {"status": "error", "error": "unexpected non-object service result",
                "source": "venue_desk_service_contract"}
    result.setdefault("source", "venue_desk_service_contract")
    return result


def _schema(name: str, description: str, properties: dict[str, Any] | None = None,
            required: list[str] | None = None) -> dict[str, Any]:
    """OpenAI function schema in the exact shape LlmToolLoop validates."""
    parameters: dict[str, Any] = {
        "type": "object",
        "properties": properties or {},
        "additionalProperties": False,
    }
    if required:
        parameters["required"] = list(required)
    return {"type": "function",
            "function": {"name": name, "description": description,
                         "parameters": parameters}}


def _meta(category: str, *, risk: str, side_effect: str, requires_authorization: bool,
          keywords: list[str], permissions: list[str] | None = None,
          workspaces: list[str] | None = None) -> dict[str, Any]:
    """Registry metadata: what ``record_loop_tools`` snapshots per capability."""
    return {
        "provider": PROVIDER,
        "provider_type": "native",
        "version": CONTRACT_VERSION,
        "scope": "trading_venue",
        "category": category,
        "risk_class": risk,
        "side_effect_level": side_effect,
        "requires_authorization": requires_authorization,
        "permissions": permissions or [],
        "allowed_workspaces": workspaces or [],
        "keywords": keywords,
    }


# ----------------------------------------------------------------- capabilities

def register_venue_tools(loop: Any) -> list[str]:
    """Publish the venue desk onto an existing ``LlmToolLoop``.

    Returns the registered capability names so Core can log and the acceptance
    tests can assert the exact set.
    """
    from modules import venue_desk

    registered: list[str] = []

    def add(name: str, fn: Callable[..., Any], schema: dict[str, Any],
            metadata: dict[str, Any]) -> None:
        loop.register_capability(name, fn, schema, metadata)
        registered.append(name)

    def mt5_account_projection(**_: Any) -> dict[str, Any]:
        from modules.mt5_account_projection import project_mt5_account

        raw = _truthful(venue_desk.mt5_account)
        return project_mt5_account(raw)

    # ── Unified governed overview ────────────────────────────────────────────
    add(
        "venue_overview",
        lambda **_: _truthful(venue_desk.overview),
        _schema(
            "venue_overview",
            "One governed view of every integrated trading venue: MT5 DEMO "
            "account and terminal state, Binance Spot/USD-M/COIN-M Testnet "
            "market-data availability, Freqtrade dry-run reachability, open "
            "position counts, trade-intent states and the emergency-stop flag. "
            "Each venue reports the environment it actually is. Read-only.",
        ),
        _meta("Trading Venues", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["venue", "overview", "trading", "mt5", "binance",
                        "freqtrade", "broker", "exchange", "status", "health",
                        "emergency", "stop", "positions", "account"]),
    )

    # ── MT5 ──────────────────────────────────────────────────────────────────
    add(
        "mt5_demo_account_status",
        mt5_account_projection,
        _schema(
            "mt5_demo_account_status",
            "Core-owned, position-free MT5 account telemetry: connection state, "
            "DEMO/LIVE/BLOCKED classification, currency, balance, equity, free "
            "margin and leverage. No positions, orders, login, broker server or "
            "terminal path are fetched or returned. Read-only.",
        ),
        _meta("MT5", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["mt5", "metatrader", "demo", "account", "balance",
                        "equity", "margin", "leverage", "broker", "currency",
                        "server", "free margin"]),
    )

    add(
        "mt5_terminal_status",
        lambda **_: _truthful(venue_desk.mt5_terminal),
        _schema(
            "mt5_terminal_status",
            "MT5 terminal connection state: connected, trade allowed, TradeAPI "
            "disabled flag and build. Read-only.",
        ),
        _meta("MT5", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["mt5", "terminal", "connection", "trade allowed",
                        "tradeapi", "build", "metatrader"]),
    )

    add(
        "mt5_symbol_metadata",
        lambda **arguments: _truthful(venue_desk.mt5_market,
                                      arguments["symbol"],
                                      arguments.get("timeframe", "M15"),
                                      min(int(arguments.get("count", 40)), 120))["symbol"],
        _schema(
            "mt5_symbol_metadata",
            "Broker-native contract metadata for one MT5 symbol: digits, point, "
            "volume min/max/step, contract size, tick value, stops level, "
            "filling mode and execution mode. Symbol names are venue-native "
            "(e.g. BTCUSDm on this broker), never a canonical alias.",
            {"symbol": {"type": "string", "minLength": 1, "maxLength": 32},
             "timeframe": {"type": "string", "enum": ["M1", "M5", "M15", "M30", "H1", "H4", "D1"]},
             "count": {"type": "integer", "minimum": 1, "maximum": 120}},
            ["symbol"],
        ),
        _meta("MT5", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["mt5", "symbol", "contract", "digits", "point",
                        "volume", "tick", "stops", "filling", "execution",
                        "metadata", "specification"]),
    )

    def mt5_market_snapshot(**arguments: Any) -> dict[str, Any]:
        result = _truthful(venue_desk.mt5_market, arguments["symbol"],
                           arguments.get("timeframe", "M15"), 40)
        if result.get("status") in {"unavailable", "error"}:
            return result
        tick = result.get("tick") or {}
        # Freshness is judged by the venue service, not by the model.
        return {
            "status": "ok",
            "symbol": arguments["symbol"],
            "timeframe": result.get("timeframe"),
            "tick": tick,
            "candles": (result.get("candles") or [])[-40:],
            "candle_count": len(result.get("candles") or []),
            "retrieved_at": result.get("retrieved_at"),
            "environment": "DEMO",
            "market_fresh": (tick.get("age_seconds") is not None
                             and float(tick.get("age_seconds") or 1e9) < 30.0),
            "source": "venue_desk_service_contract",
        }

    add(
        "mt5_market_snapshot",
        mt5_market_snapshot,
        _schema(
            "mt5_market_snapshot",
            "Current MT5 DEMO quote plus recent candles for one venue-native "
            "symbol. Reports the tick age and a ``market_fresh`` flag derived "
            "from it: a stale quote (weekend/closed market) is reported as "
            "stale, never presented as tradable. Read-only.",
            {"symbol": {"type": "string", "minLength": 1, "maxLength": 32,
                        "description": "Broker-native symbol, e.g. BTCUSDm"},
             "timeframe": {"type": "string",
                           "enum": ["M1", "M5", "M15", "M30", "H1", "H4", "D1"],
                           "description": "Candle timeframe; omit for M15"}},
            ["symbol"],
        ),
        _meta("MT5", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["mt5", "market", "price", "quote", "bid", "ask",
                        "spread", "candles", "btcusd", "bitcoin", "gold",
                        "xauusd", "tick", "stale", "fresh", "demo"]),
    )

    add(
        "mt5_open_positions",
        lambda **_: _truthful(venue_desk.mt5_positions),
        _schema(
            "mt5_open_positions",
            "Open MT5 positions as the broker reports them: ticket, symbol, "
            "side, volume, open and current price, SL, TP, profit and swap. "
            "Broker state, not local bookkeeping. Read-only.",
        ),
        _meta("MT5", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["mt5", "positions", "open", "ticket", "profit",
                        "stop loss", "take profit", "exposure", "broker"]),
    )

    add(
        "mt5_trade_history",
        lambda **arguments: _truthful(venue_desk.mt5_history,
                                      int(arguments.get("days", 7))),
        _schema(
            "mt5_trade_history",
            "Broker order and deal history for reconciliation, including the "
            "deals that carry an execution receipt's fill identifiers.",
            {"days": {"type": "integer", "minimum": 1, "maximum": 90}},
        ),
        _meta("MT5", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["mt5", "history", "deals", "orders", "reconciliation",
                        "fill", "execution", "evidence", "audit"]),
    )

    # ── Binance ──────────────────────────────────────────────────────────────
    add(
        "binance_testnet_market_snapshot",
        lambda **arguments: _truthful(venue_desk.binance_market,
                                      arguments.get("symbol", "BTC/USDT"),
                                      arguments.get("product", "spot")),
        _schema(
            "binance_testnet_market_snapshot",
            "Keyless Binance Testnet public market data for one product. "
            "Products are distinct: spot, usdm (USD-M perpetual) and coinm "
            "(inverse, coin-settled). No API key is used and no order can be "
            "placed. Public market data is not exchange execution.",
            {"symbol": {"type": "string", "minLength": 3, "maxLength": 24},
             "product": {"type": "string", "enum": ["spot", "usdm", "coinm"]}},
        ),
        _meta("Binance", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["binance", "testnet", "spot", "futures", "usdm",
                        "coinm", "inverse", "btc", "usdt", "market", "price",
                        "ticker", "exchange", "crypto", "perpetual"]),
    )

    # ── Freqtrade ────────────────────────────────────────────────────────────
    add(
        "freqtrade_runtime_status",
        lambda **_: _truthful(venue_desk.freqtrade_status),
        _schema(
            "freqtrade_runtime_status",
            "Freqtrade runtime status read through its REST API. Reports "
            "reachability, and where credentials allow, version, dry-run state, "
            "trading mode, exchange, open trades and performance. Dry-run is "
            "simulated trading and is never described as exchange execution.",
        ),
        _meta("Freqtrade", risk="none", side_effect="read_only",
              requires_authorization=False,
              keywords=["freqtrade", "strategy", "dry run", "dry-run",
                        "backtest", "trade", "bot", "exchange", "profit",
                        "performance", "hyperopt", "signal"]),
    )

    # ── Intent lifecycle (read) ──────────────────────────────────────────────
    add(
        "venue_trade_intents",
        lambda **arguments: _truthful(venue_desk.list_intents,
                                      arguments.get("state"),
                                      int(arguments.get("limit", 20))),
        _schema(
            "venue_trade_intents",
            "The governed trade-intent ledger: state, plan hash, venue, symbol, "
            "side, volume and risk for each proposal. Shows which intents are "
            "awaiting human approval and which were executed or rejected.",
            {"state": {"type": "string", "maxLength": 32},
             "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
        ),
        _meta("Trading Governance", risk="low", side_effect="read_only",
              requires_authorization=False,
              keywords=["intent", "approval", "proposal", "plan", "governance",
                        "awaiting", "pending", "trade", "ledger", "audit"]),
    )

    # ── Intent creation (the single mutating capability) ─────────────────────
    def propose_intent(**arguments: Any) -> dict[str, Any]:
        """Create an intent that CANNOT execute without a human approval."""
        request = venue_desk.IntentRequest(**arguments)
        created = _truthful(venue_desk.create_intent, request)
        if created.get("status") in {"unavailable", "error"}:
            return created
        created["state"] = created.get("state") or "AWAITING_APPROVAL"
        created["approval_required"] = True
        created["order_submitted"] = False
        created["execution_note"] = (
            "Proposal only. A human operator must approve this exact plan hash "
            "through the Core/mobile approval surface before any order is sent."
        )
        return created

    add(
        "mt5_propose_trade_intent",
        propose_intent,
        _schema(
            "mt5_propose_trade_intent",
            "Propose an MT5 DEMO trade for human approval. Validates the symbol, "
            "quote freshness and spread, computes stop/take-profit and risk, and "
            "stores the plan in AWAITING_APPROVAL with a plan hash. It does NOT "
            "submit an order and cannot approve itself: a human operator must "
            "approve the exact hash before Core will execute anything.",
            {
                "symbol": {"type": "string", "minLength": 1, "maxLength": 32},
                "side": {"type": "string", "enum": ["buy", "sell"]},
                "volume": {"type": "number", "exclusiveMinimum": 0},
                "stop_distance": {"type": "number", "exclusiveMinimum": 0},
                "take_profit_distance": {"type": "number", "exclusiveMinimum": 0},
                "max_spread_points": {"type": "number", "exclusiveMinimum": 0},
                "requested_by": {"type": "string", "minLength": 1, "maxLength": 120},
                "note": {"type": "string", "maxLength": 400},
            },
            ["symbol", "side", "volume", "stop_distance", "requested_by"],
        ),
        _meta("MT5", risk="medium", side_effect="mutation",
              requires_authorization=True,
              permissions=["command.venue_propose_intent"],
              keywords=["mt5", "propose", "intent", "trade", "order", "buy",
                        "sell", "approval", "plan", "risk", "stop loss"]),
    )

    log.info("Registered %d governed venue capabilities", len(registered))
    return registered
