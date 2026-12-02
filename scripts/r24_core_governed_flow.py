"""Verify the R24 governed flow through Core only (no direct adapter calls).

create intent -> reject unapproved execution -> approve with wrong hash ->
approve -> execute -> verify broker position -> close -> reconcile.
Writes an evidence record. One minimal demo order.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

CORE = os.getenv("NIBLIT_CORE_URL", "http://127.0.0.1:8801")
EVIDENCE = Path(os.getenv("NIBLIT_R24_EVIDENCE", r"D:\NiblitAIOS\r24-evidence"))
SYMBOL = os.getenv("NIBLIT_MT5_TEST_SYMBOL", "BTCUSDm")
OPERATOR = "operator:riyaad"


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    http = httpx.Client(base_url=CORE, timeout=60, trust_env=False)
    report = {"mission": "R24 Core governed multi-venue flow",
              "started_at": datetime.now(timezone.utc).isoformat(), "core": CORE,
              "checks": [], "operator": OPERATOR}

    def check(name, ok, detail):
        report["checks"].append({"check": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}", flush=True)
        return ok

    # 1. Market read through Core
    market = http.get("/api/venues/mt5/market", params={"symbol": SYMBOL, "timeframe": "M15", "count": 40}).json()
    check("core_market_read", market["tick"]["fresh"],
          {"symbol": SYMBOL, "bid": market["tick"]["bid"], "ask": market["tick"]["ask"],
           "age_seconds": market["tick"]["age_seconds"], "candles": len(market["candles"])})

    # 2. Create intent
    created = http.post("/api/venues/mt5/intents", json={
        "symbol": SYMBOL, "side": "buy", "volume": 0.01, "stop_distance": 250.0,
        "take_profit_distance": 500.0, "max_spread_points": 2000,
        "requested_by": OPERATOR, "note": "R24 governed acceptance run"}).json()
    intent_id = created["intent_id"]
    plan = created["plan"]
    check("intent_created_awaiting_approval", created["state"] == "AWAITING_APPROVAL",
          {"intent_id": intent_id, "plan_hash": plan["plan_hash"], "sl": plan["sl"], "tp": plan["tp"],
           "risk_usd": plan["risk_usd"], "notional_usd": plan["notional_usd"],
           "reward_risk": plan["reward_risk"], "spread_points": plan["spread_points"],
           "order_submitted": created["order_submitted"]})

    # 3. Execution must be refused before approval
    pre = http.post(f"/api/venues/mt5/intents/{intent_id}/execute",
                    json={"operator": OPERATOR, "plan_hash": plan["plan_hash"]})
    check("unapproved_execution_blocked", pre.status_code == 409,
          {"status": pre.status_code, "detail": pre.json().get("detail")})

    # 4. Wrong plan hash must be refused
    bad = http.post(f"/api/venues/mt5/intents/{intent_id}/approve",
                    json={"operator": OPERATOR, "plan_hash": "0" * 64})
    check("approval_hash_binding_enforced", bad.status_code == 409,
          {"status": bad.status_code, "detail": bad.json().get("detail")})

    # 5. Approve
    approved = http.post(f"/api/venues/mt5/intents/{intent_id}/approve",
                         json={"operator": OPERATOR, "plan_hash": plan["plan_hash"]}).json()
    check("intent_approved", approved["state"] == "APPROVED", approved["state"])

    # 6. Execute
    executed = http.post(f"/api/venues/mt5/intents/{intent_id}/execute",
                         json={"operator": OPERATOR, "plan_hash": plan["plan_hash"]})
    body = executed.json()
    exec_ok = executed.status_code == 200 and body.get("state") == "BROKER_ACCEPTED"
    check("governed_execution", exec_ok,
          {"status": executed.status_code, "state": body.get("state"),
           "retcode": (body.get("execution") or {}).get("retcode"),
           "order_ticket": (body.get("execution") or {}).get("order_ticket"),
           "deal_ticket": (body.get("execution") or {}).get("deal_ticket"),
           "fill_price": (body.get("execution") or {}).get("fill_price"),
           "position_verified": (body.get("execution") or {}).get("position_verified")})

    if not exec_ok:
        report["status"] = "FAILED"
    else:
        execution = body["execution"]
        # 7. Double execution must be impossible
        again = http.post(f"/api/venues/mt5/intents/{intent_id}/execute",
                          json={"operator": OPERATOR, "plan_hash": plan["plan_hash"]})
        check("duplicate_execution_blocked", again.status_code == 409,
              {"status": again.status_code, "detail": again.json().get("detail")})

        # 8. Position visible through Core
        positions = http.get("/api/venues/mt5/positions").json()["positions"]
        mine = [p for p in positions if p["ticket"] == execution["order_ticket"]]
        check("position_verified_through_core", bool(mine), mine[0] if mine else None)

        # 9. Close and reconcile
        if mine:
            closed = http.post(f"/api/venues/mt5/positions/{execution['order_ticket']}/close",
                               json={"operator": OPERATOR, "reason": "R24 acceptance cleanup"}).json()
            time.sleep(2)
            after = http.get("/api/venues/mt5/positions").json()["positions"]
            still_open = [p for p in after if p["ticket"] == execution["order_ticket"]]
            check("position_closed", not still_open,
                  {"close_retcode": closed.get("retcode"), "still_open": bool(still_open)})
            history = http.get("/api/venues/mt5/history", params={"days": 2}).json()
            entries = [d for d in history["deals"]["deals"]
                       if d["ticket"] in (execution["deal_ticket"], closed.get("deal"))]
            check("broker_history_recorded", len(entries) >= 1,
                  {"deals": entries})

        # 10. Emergency stop blocks new intents
        stop = http.post("/api/venues/emergency-stop",
                         json={"operator": OPERATOR, "reason": "R24 governance test"}).json()
        blocked = http.post("/api/venues/mt5/intents", json={
            "symbol": SYMBOL, "side": "buy", "volume": 0.01, "stop_distance": 250.0,
            "requested_by": OPERATOR})
        check("emergency_stop_blocks_intents", blocked.status_code == 423,
              {"stop": stop["emergency_stop"], "status": blocked.status_code,
               "detail": blocked.json().get("detail")})
        http.post("/api/venues/emergency-stop/clear",
                  json={"operator": OPERATOR, "reason": "R24 governance test complete"})
        cleared = http.get("/api/venues/overview").json()["emergency_stop"]
        check("emergency_stop_cleared", cleared == "inactive", cleared)

        report["status"] = "PASSED" if all(c["ok"] for c in report["checks"]) else "FAILED"

    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["intent_id"] = intent_id
    (EVIDENCE / "r24-core-governed-flow.json").write_text(json.dumps(report, indent=2, default=str),
                                                          encoding="utf-8")
    passed = sum(1 for c in report["checks"] if c["ok"])
    print(json.dumps({"status": report["status"], "passed": passed, "total": len(report["checks"]),
                      "evidence": str(EVIDENCE / "r24-core-governed-flow.json")}, indent=2), flush=True)
    return 0 if report["status"] == "PASSED" else 1


if __name__ == "__main__":
    raise SystemExit(main())
