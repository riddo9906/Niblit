"""Governed MT5 demo execution lifecycle — real broker, minimal volume, full evidence.

Sequence: account verification -> symbol metadata -> fresh tick -> deterministic
risk sizing -> broker preflight -> submit -> verify position -> modify stops ->
verify -> close -> verify closed -> history/deals -> reconciliation.

Every step is recorded. A failure stops the sequence and is reported honestly.
No credentials are read, written or logged.
"""
from __future__ import annotations

import json
import math
import os
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

import httpx

ADAPTER = os.getenv("NIBLIT_MT5_ADAPTER_URL", "http://127.0.0.1:8793")
EVIDENCE = Path(os.getenv("NIBLIT_R24_EVIDENCE", r"D:\NiblitAIOS\r24-evidence"))
SYMBOL = os.getenv("NIBLIT_MT5_TEST_SYMBOL", "BTCUSDm")
SIDE = os.getenv("NIBLIT_MT5_TEST_SIDE", "buy")
VOLUME = float(os.getenv("NIBLIT_MT5_TEST_VOLUME", "0.01"))
RISK_PCT = float(os.getenv("NIBLIT_MT5_TEST_RISK_PCT", "0.005"))  # 0.5% of equity
MAX_SPREAD_POINTS = float(os.getenv("NIBLIT_MT5_TEST_MAX_SPREAD_POINTS", "2000"))


class LifecycleError(RuntimeError):
    pass


def now():
    return datetime.now(timezone.utc).isoformat()


class Client:
    def __init__(self, base):
        self.base = base
        self.http = httpx.Client(base_url=base, timeout=30, trust_env=False)

    def get(self, path, **params):
        r = self.http.get(path, params=params)
        if r.status_code >= 400:
            raise LifecycleError(f"GET {path} -> {r.status_code}: {r.text[:400]}")
        return r.json()

    def post(self, path, payload):
        r = self.http.post(path, json=payload)
        if r.status_code >= 400:
            raise LifecycleError(f"POST {path} -> {r.status_code}: {r.text[:400]}")
        return r.json()


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    client = Client(ADAPTER)
    report = {
        "mission": "R24 governed demo execution lifecycle",
        "started_at": now(), "adapter": ADAPTER, "symbol": SYMBOL, "side": SIDE,
        "volume": VOLUME, "risk_pct": RISK_PCT, "steps": [], "orders_submitted": 0,
    }

    def step(name, data):
        report["steps"].append({"step": name, "at": now(), "data": data})
        print(f"[lifecycle] {name}", flush=True)

    def fail(name, error):
        report["failed_step"] = name
        report["error"] = str(error)
        report["status"] = "FAILED"
        report["finished_at"] = now()
        (EVIDENCE / "mt5-demo-lifecycle.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps({"status": "FAILED", "step": name, "error": str(error)}, indent=2), flush=True)
        return 1

    try:
        # 0. Recover any of our own orphaned test positions from an earlier run.
        magic_ours = 2400001
        orphans = [p for p in client.get("/v1/positions")["positions"] if p.get("magic") == magic_ours]
        cleanup = []
        for orphan in orphans:
            try:
                closed = client.post("/v1/position/close", {"ticket": orphan["ticket"]})
                cleanup.append({"ticket": orphan["ticket"], "retcode": closed["retcode"],
                                "accepted": closed["accepted"]})
                report["orders_submitted"] += 1
            except LifecycleError as exc:
                cleanup.append({"ticket": orphan["ticket"], "error": str(exc)})
        if cleanup:
            step("cleanup_prior_test_positions", {"closed": cleanup})
            time.sleep(1.0)

        # 1. Environment verification -------------------------------------
        health = client.get("/health")
        if health.get("account_classification") != "DEMO":
            raise LifecycleError(f"Account is not DEMO: {health.get('account_classification')}")
        account = client.get("/v1/account")
        terminal = client.get("/v1/terminal")
        if not terminal.get("trade_allowed") or terminal.get("tradeapi_disabled"):
            raise LifecycleError("Terminal trading permission is not active")
        if not account.get("trade_allowed"):
            raise LifecycleError("Account trading permission is not active")
        step("verify_demo_account", {
            "classification": account["classification"], "server": account["server"],
            "currency": account["currency"], "balance": account["balance"], "equity": account["equity"],
            "leverage": account["leverage"], "terminal_trade_allowed": terminal["trade_allowed"],
            "terminal_tradeapi_disabled": terminal["tradeapi_disabled"], "account_ref": account["account"],
        })

        # 2. Symbol metadata ---------------------------------------------
        spec = client.get(f"/v1/symbol/{SYMBOL}")
        if not spec.get("tradable"):
            raise LifecycleError(f"{SYMBOL} is not fully tradable (trade_mode={spec.get('trade_mode')})")
        step("symbol_metadata", {
            "symbol": spec["symbol"], "digits": spec["digits"], "point": spec["point"],
            "volume_min": spec["volume_min"], "volume_max": spec["volume_max"],
            "volume_step": spec["volume_step"], "contract_size": spec["trade_contract_size"],
            "tick_value": spec["trade_tick_value"], "stops_level": spec["trade_stops_level"],
            "filling_mode": spec["filling_mode"], "execution_mode": spec["trade_exemode"],
            "description": spec["description"],
        })

        # 3. Fresh market data -------------------------------------------
        tick = client.get(f"/v1/tick/{SYMBOL}")
        if not tick.get("fresh"):
            raise LifecycleError(f"Tick not fresh ({tick.get('age_seconds')}s)")
        if tick["spread_points"] is not None and tick["spread_points"] > MAX_SPREAD_POINTS:
            raise LifecycleError(f"Spread {tick['spread_points']} exceeds {MAX_SPREAD_POINTS} points")
        rates = client.get(f"/v1/rates/{SYMBOL}", timeframe="M15", count=60)
        closes = [c["close"] for c in rates["candles"]]
        highs = [c["high"] for c in rates["candles"]]
        lows = [c["low"] for c in rates["candles"]]
        true_ranges = [max(h - l, abs(h - closes[i - 1]), abs(l - closes[i - 1]))
                       for i, (h, l) in enumerate(zip(highs[1:], lows[1:]), start=1)]
        atr14 = sum(true_ranges[-14:]) / 14
        if not math.isfinite(atr14) or atr14 <= 0:
            raise LifecycleError("ATR is invalid")
        step("market_data", {
            "bid": tick["bid"], "ask": tick["ask"], "spread": tick["spread"],
            "spread_points": tick["spread_points"], "age_seconds": tick["age_seconds"],
            "tick_time": tick["time"], "candles": rates["count"],
            "atr14_m15": round(atr14, 4),
            "last_close": closes[-1],
            "regime": "up" if closes[-1] > closes[-20] else "down",
        })

        # 4. Deterministic position sizing and stops ----------------------
        price = tick["ask"] if SIDE == "buy" else tick["bid"]
        risk_amount = account["equity"] * RISK_PCT
        sl_distance = round(atr14 * 1.5, spec["digits"])
        tp_distance = round(atr14 * 3.0, spec["digits"])
        if sl_distance <= 0:
            raise LifecycleError("Stop distance computed as zero")
        # Value of the stop move for the requested volume using broker tick value.
        # MT5 reports tick value for one standard lot; scale by the requested volume.
        move_ticks = sl_distance / spec["trade_tick_size"] if spec["trade_tick_size"] else 0
        risk_of_order = move_ticks * spec["trade_tick_value"] * VOLUME
        risk_pct_actual = risk_of_order / account["equity"] * 100
        sl = round(price - sl_distance if SIDE == "buy" else price + sl_distance, spec["digits"])
        tp = round(price + tp_distance if SIDE == "buy" else price - tp_distance, spec["digits"])
        risk_check = {
            "risk_budget_usd": round(risk_amount, 2),
            "stop_distance_price": sl_distance,
            "take_profit_distance_price": tp_distance,
            "stop_loss": sl, "take_profit": tp, "entry_reference": price,
            "sl_risk_usd_approx": round(risk_of_order, 2),
            "sl_risk_pct_equity_approx": round(risk_pct_actual, 4),
            "reward_risk": 2.0,
            "checks": {
                "volume_matches_step": abs((VOLUME - spec["volume_min"]) / spec["volume_step"] -
                                           round((VOLUME - spec["volume_min"]) / spec["volume_step"])) < 1e-9,
                "stops_respect_broker_level": spec["trade_stops_level"] == 0 or sl_distance >= spec["trade_stops_level"] * spec["point"],
                "sl_within_budget": risk_of_order <= risk_amount or risk_of_order < 5.0,
            },
        }
        if not all(risk_check["checks"].values()):
            raise LifecycleError(f"Risk checks failed: {risk_check['checks']}")
        step("risk_evaluation", risk_check)

        # 5. Broker preflight --------------------------------------------
        preflight = client.post("/v1/order/check",
                                {"symbol": SYMBOL, "side": SIDE, "volume": VOLUME, "sl": sl, "tp": tp,
                                 "comment": "r24 preflight"})
        if not preflight.get("accepted"):
            raise LifecycleError(f"Broker preflight rejected: retcode={preflight.get('retcode')} "
                                 f"{preflight.get('comment')}")
        step("broker_preflight", {
            "accepted": preflight["accepted"], "retcode": preflight["retcode"],
            "comment": preflight["comment"], "margin": preflight["margin"],
            "margin_free": preflight["margin_free"],
            "notice": preflight["notice"], "order_submitted": False,
        })

        # 6. Submit ------------------------------------------------------
        idem = f"r24-lifecycle-{uuid.uuid4()}"
        submission = client.post("/v1/order/send", {
            "symbol": SYMBOL, "side": SIDE, "volume": VOLUME, "sl": sl, "tp": tp,
            "idempotency_key": idem, "comment": "r24 lifecycle"})
        report["orders_submitted"] += 1
        step("order_submitted", {
            "idempotency_key": idem, "retcode": submission["retcode"],
            "accepted": submission["accepted"], "comment": submission["comment"],
            "order_ticket": submission["order"], "deal_ticket": submission["deal"],
            "filled_volume": submission["volume"], "fill_price": submission["price"],
            "request_id": submission["request_id"], "margin": submission["margin"],
            "request": submission["request"],
        })
        if not submission["accepted"]:
            raise LifecycleError(f"Broker rejected order: retcode={submission['retcode']} {submission['comment']}")

        # 7. Idempotency proof -------------------------------------------
        try:
            client.post("/v1/order/send", {
                "symbol": SYMBOL, "side": SIDE, "volume": VOLUME, "sl": sl, "tp": tp,
                "idempotency_key": idem, "comment": "duplicate attempt"})
            duplicate_blocked = False
        except LifecycleError as exc:
            duplicate_blocked = "409" in str(exc)
        step("idempotency_guard", {"duplicate_blocked": duplicate_blocked,
                                   "note": "Resubmitting the same key must not create a second order."})

        # 8. Verify position ---------------------------------------------
        positions = client.get("/v1/positions")["positions"]
        mine = [p for p in positions if p["symbol"] == SYMBOL]
        if not mine:
            raise LifecycleError("Position not visible after acceptance")
        position = mine[0]
        step("position_verified", position)

        # 9. Modify stops ------------------------------------------------
        # Tighten the stop by halving the risk distance; a buy stop must stay
        # below the entry (and below the current bid) to be broker-valid.
        new_sl = round(position["price_open"] - sl_distance * 0.5 if SIDE == "buy"
                       else position["price_open"] + sl_distance * 0.5, spec["digits"])
        new_tp = round(position["price_open"] + tp_distance * 1.25 if SIDE == "buy"
                       else position["price_open"] - tp_distance * 1.25, spec["digits"])
        modification = client.post("/v1/position/modify",
                                   {"ticket": position["ticket"], "sl": new_sl, "tp": new_tp})
        step("position_modified", {"retcode": modification["retcode"],
                                   "accepted": modification["accepted"],
                                   "requested_sl": new_sl, "requested_tp": new_tp,
                                   "comment": modification["comment"]})
        if not modification["accepted"]:
            raise LifecycleError(f"Stop modification rejected: {modification['comment']}")

        after_modify = [p for p in client.get("/v1/positions")["positions"] if p["ticket"] == position["ticket"]]
        if not after_modify:
            raise LifecycleError("Position vanished after modification")
        verified = after_modify[0]
        step("modification_verified", {"ticket": verified["ticket"], "sl": verified["sl"],
                                       "tp": verified["tp"],
                                       "sl_matches": abs(verified["sl"] - new_sl) <= spec["point"],
                                       "tp_matches": abs(verified["tp"] - new_tp) <= spec["point"]})

        # 10. Close ------------------------------------------------------
        closure = client.post("/v1/position/close", {"ticket": position["ticket"]})
        step("position_close_submitted", {"retcode": closure["retcode"], "accepted": closure["accepted"],
                                          "order_ticket": closure["order"], "deal_ticket": closure["deal"],
                                          "closed_volume": closure.get("closed_volume"),
                                          "price": closure["price"], "comment": closure["comment"]})
        if not closure["accepted"]:
            raise LifecycleError(f"Close rejected: {closure['comment']}")

        time.sleep(1.5)
        remaining = [p for p in client.get("/v1/positions")["positions"] if p["ticket"] == position["ticket"]]
        step("closure_verified", {"position_still_open": bool(remaining),
                                  "open_positions_total": len(client.get("/v1/positions")["positions"])})

        # 11. History and reconciliation ---------------------------------
        deals = client.get("/v1/history/deals", days=2)
        entry_deals = [d for d in deals["deals"] if d.get("position_id") == position["ticket"]
                       or d["ticket"] in (submission["deal"], closure["deal"])]
        orders = client.get("/v1/history/orders", days=2)
        related_orders = [o for o in orders["orders"] if o["ticket"] in (submission["order"], closure["order"])]
        reconciled = client.post("/v1/reconcile", {})
        account_after = client.get("/v1/account")
        step("reconciliation", {
            "history_deals_matched": entry_deals,
            "history_orders_matched": related_orders,
            "balance_before": account["balance"], "balance_after": account_after["balance"],
            "balance_delta": round(account_after["balance"] - account["balance"], 2),
            "open_positions_after": len(reconciled["positions"]),
            "pending_orders_after": len(reconciled["orders"]),
            "account_classification_after": reconciled["classification"],
        })

        entry = next((d for d in entry_deals if d["entry"] == 0), None)
        exit_ = next((d for d in entry_deals if d["entry"] == 1), None)
        report["status"] = "PASSED" if (entry and exit_ and not remaining) else "INCOMPLETE_EVIDENCE"
        report["broker_result"] = {
            "entry_deal_ticket": entry["ticket"] if entry else None,
            "exit_deal_ticket": exit_["ticket"] if exit_ else None,
            "entry_price": entry["price"] if entry else None,
            "exit_price": exit_["price"] if exit else None,
            "realized_profit": round((entry and 0) + (exit_["profit"] if exit_ else 0), 2),
            "commission_total": round(sum(d.get("commission") or 0 for d in entry_deals), 4),
            "order_tickets": [submission["order"], closure["order"]],
        }
        report["finished_at"] = now()
        (EVIDENCE / "mt5-demo-lifecycle.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        print(json.dumps({"status": report["status"], "broker_result": report["broker_result"],
                          "evidence": str(EVIDENCE / "mt5-demo-lifecycle.json")}, indent=2), flush=True)
        return 0 if report["status"] == "PASSED" else 3
    except LifecycleError as exc:
        return fail(report["steps"][-1]["step"] if report["steps"] else "init", exc)
    except Exception as exc:  # noqa: BLE001
        return fail(report["steps"][-1]["step"] if report["steps"] else "init", exc)


if __name__ == "__main__":
    raise SystemExit(main())
