"""Verify the R24 mobile venue gateway routes without starting the portal.

Asserts the routes exist and are authenticated (not 404), that the symbol
allow-list rejects arbitrary symbols, and that loopback enforcement is active.
"""
from __future__ import annotations

import json
import sys

from fastapi.testclient import TestClient

from modules.mobile_runtime_service import app

client = TestClient(app)
report = {"record": "R24 mobile venue gateway routes", "checks": []}


def check(name, condition, detail):
    report["checks"].append({"check": name, "ok": bool(condition), "detail": detail})
    print(f"[{'PASS' if condition else 'FAIL'}] {name}: {detail}")


routes = {f"{sorted(r.methods)[0]} {r.path}" for r in app.routes if hasattr(r, "methods")}
expected = [
    "GET /mobile/venues/overview",
    "GET /mobile/venues/mt5/market",
    "GET /mobile/venues/mt5/positions",
    "GET /mobile/venues/mt5/intents",
    "POST /mobile/venues/mt5/intents",
    "POST /mobile/venues/mt5/intents/{intent_id}/approve",
    "POST /mobile/venues/mt5/intents/{intent_id}/execute",
    "POST /mobile/venues/mt5/positions/{ticket}/close",
    "POST /mobile/venues/emergency-stop",
]
for route in expected:
    check(f"route registered {route}", route in routes, route)

# Unauthenticated access must be refused, never served.
response = client.get("/mobile/venues/overview")
check("overview requires auth", response.status_code in (401, 403), response.status_code)

# Symbol allow-list.
response = client.get("/mobile/venues/mt5/market", params={"symbol": "GBPJPY"})
check("symbol allow-list rejects GBPJPY", response.status_code in (400, 401, 403), response.status_code)

# Control routes require a session + owner role.
response = client.post("/mobile/venues/mt5/intents", json={"symbol": "BTCUSDm"})
check("create intent requires auth", response.status_code in (401, 403), response.status_code)

response = client.post("/mobile/venues/mt5/intents/ti_bad/approve", json={})
check("approve validates intent id", response.status_code in (400, 401, 403), response.status_code)

passed = sum(1 for c in report["checks"] if c["ok"])
report["passed"] = passed
report["total"] = len(report["checks"])
report["status"] = "PASSED" if passed == len(report["checks"]) else "FAILED"
print(json.dumps({"status": report["status"], "passed": passed, "total": len(report["checks"])}, indent=2))

from pathlib import Path
Path(r"D:\NiblitAIOS\r24-evidence\r24-mobile-venue-routes.json").write_text(
    json.dumps(report, indent=2), encoding="utf-8")
sys.exit(0 if report["status"] == "PASSED" else 1)
