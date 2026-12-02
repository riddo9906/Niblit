"""R25 governance and security acceptance for the venue capability surface.

These tests describe what Core must *refuse*. Each one asserts a real response
from the running Core; none of them place a financial order and none of them
weaken a control to make a result look green.

Usage:  PYTHONPATH=. python scripts/r25_capability_governance_tests.py
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

CORE = os.getenv("NIBLIT_CORE_URL", "http://127.0.0.1:8801")
OUT = Path(r"D:/NiblitAIOS/r25-evidence/r25-governance-tests.json")
VENUE = "niblit.venue_desk"

CHECKS: list[dict] = []


def record(name: str, ok: bool, detail) -> None:
    CHECKS.append({"check": name, "ok": bool(ok), "detail": detail})
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}", flush=True)


def _request(path: str, payload: dict | None = None, method: str | None = None):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        f"{CORE}{path}", data=data, method=method,
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {"raw": body.decode("utf-8", "replace")[:400]}


def execute(command: str, arguments: dict | None = None):
    return _request("/api/commands/execute",
                    {"command": command, "arguments": arguments or {}})


def registry_tools() -> list[dict]:
    _, body = _request("/api/capabilities/registry")
    return body.get("tools") or []


def main() -> int:
    print("R25 governance tests", flush=True)

    # 1. No execution authority is published to the model at all.
    names = [tool["tool_id"] for tool in registry_tools()]
    venue = [name for name in names
             if any(part in name for part in ("mt5_", "binance_", "freqtrade_", "venue_"))]
    forbidden = [name for name in venue
                 if any(verb in name for verb in ("execute", "submit", "close_", "modify", "approve"))]
    record("no_order_execution_capability_published", not forbidden,
           {"venue_capabilities": len(venue), "forbidden": forbidden})

    # 2. The venue capabilities carry truthful registry metadata.
    tools = {tool["tool_id"]: tool for tool in registry_tools()}
    proposing = tools.get("mt5_propose_trade_intent") or {}
    record("proposal_is_mutation_and_needs_authorization",
           proposing.get("side_effect_level") == "mutation"
           and bool(proposing.get("requires_authorization"))
           and proposing.get("risk_class") == "medium",
           {k: proposing.get(k) for k in ("risk_class", "side_effect_level", "requires_authorization")})
    reads = [t for n, t in tools.items() if t.get("provider") == VENUE
             and t.get("tool_id") != "mt5_propose_trade_intent"]
    record("reads_are_read_only_and_unauthorized",
           bool(reads) and all(t.get("side_effect_level") == "read_only"
                               and not t.get("requires_authorization") for t in reads),
           {"count": len(reads)})

    # 3. Unregistered capability cannot be invoked.
    status, body = execute("mt5_execute_trade", {"symbol": "BTCUSDm"})
    record("unregistered_capability_rejected", status == 200
           and body.get("status") == "rejected", {"http": status, "status": body.get("status"),
                                                  "error": body.get("error")})

    # 4. Malformed arguments rejected by schema validation.
    status, body = execute("mt5_market_snapshot", {"unknown_key": 1})
    malformed_ok = body.get("status") == "rejected" and "unknown keys" in str(body.get("error"))
    record("malformed_arguments_rejected", malformed_ok,
           {"status": body.get("status"), "error": body.get("error")})
    status, body = execute("mt5_market_snapshot", {})
    record("missing_required_rejected",
           body.get("status") == "rejected" and "missing" in str(body.get("error")),
           {"status": body.get("status"), "error": body.get("error")})

    # 5. A read-only grant cannot turn into order access: the execute route for
    #    an intent still enforces AWAITING_APPROVAL -> APPROVED.
    status, body = _request("/api/venues/mt5/intents/nonexistent/execute",
                            {"operator": "r25-acceptance", "plan_hash": "0" * 64})
    record("nonexistent_intent_cannot_execute", status in (404, 409, 422),
           {"http": status, "detail": str(body)[:200]})

    # 6. Writing an intent without the operator grant is refused.
    status, body = execute("mt5_propose_trade_intent",
                           {"symbol": "BTCUSDm", "side": "buy", "volume": 0.01,
                            "stop_distance": 150.0, "requested_by": "r25-acceptance"})
    record("proposal_requires_operator_grant",
           body.get("status") == "authorization_required", {"status": body.get("status"),
                                                            "error": body.get("error")})

    # 7. A brokered read failure is reported, never a fabricated success.
    status, body = execute("mt5_market_snapshot", {"symbol": "NOSUCHSYMBOL"})
    result = body.get("result") or {}
    record("unknown_symbol_reports_failure_not_success",
           body.get("status") == "error" and not result.get("tick"),
           {"status": body.get("status"), "error": (body.get("error") or "")[:160]})

    # 8. Freshness is reported from the quote, not assumed.
    status, body = execute("mt5_market_snapshot", {"symbol": "1INCHUSDm", "timeframe": "M15"})
    result = body.get("result") or {}
    tick = result.get("tick") or {}
    age = tick.get("age_seconds")
    consistent = (result.get("market_fresh") is (age is not None and float(age) < 30.0))
    record("market_freshness_is_derived_and_consistent",
           body.get("status") == "success" and consistent,
           {"age_seconds": age, "market_fresh": result.get("market_fresh")})

    # 9. Emergency-stop state is real and readable.
    status, body = _request("/api/venues/overview")
    venues = (body or {}).get("venues") or {}
    record("emergency_stop_state_readable",
           status == 200 and body.get("emergency_stop") in ("active", "inactive"),
           {"emergency_stop": body.get("emergency_stop")})
    record("live_execution_disabled_everywhere",
           all(str(v.get("live_execution", "DISABLED")) != "ENABLED"
               for v in venues.values() if isinstance(v, dict)),
           {k: (v.get("live_execution") if isinstance(v, dict) else None)
            for k, v in venues.items()})

    # 10. Environments are never conflated.
    freqtrade = venues.get("freqtrade") or {}
    record("dry_run_not_presented_as_exchange_execution",
           freqtrade.get("environment") in ("DRY_RUN",) or freqtrade.get("mode") == "dry_run",
           {"environment": freqtrade.get("environment"), "mode": freqtrade.get("mode")})

    passed = sum(1 for check in CHECKS if check["ok"])
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({"mission": "R25 capability governance and security",
                               "core": CORE, "passed": passed,
                               "total": len(CHECKS), "checks": CHECKS}, indent=1),
                   encoding="utf-8")
    print(f"\n{passed}/{len(CHECKS)} checks passed -> {OUT}")
    return 0 if passed == len(CHECKS) else 1


if __name__ == "__main__":
    raise SystemExit(main())
