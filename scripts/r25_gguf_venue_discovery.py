"""R25 acceptance: a real GGUF model discovers venue capabilities via R23.

Every workflow here is READ-ONLY. The model receives no venue URL, no symbol
list and no fixture: it selects a capability from the governed registry, Core
validates the schema, applies the permission manager, dispatches through the
tool runtime and returns the real service observation.

Evidence is appended to ``D:/NiblitAIOS/r25-evidence/r25-gguf-venue-discovery
.json`` so a partially completed run keeps what it proved.

Usage:  PYTHONPATH=. python scripts/r25_gguf_venue_discovery.py [case ...]
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from pathlib import Path

CORE = os.getenv("NIBLIT_CORE_URL", "http://127.0.0.1:8801")
MODEL = os.getenv("NIBLIT_R25_MODEL", "qwen2.5-coder-3b")
EVIDENCE = Path(r"D:/NiblitAIOS/r25-evidence")
OUT = EVIDENCE / "r25-gguf-venue-discovery.json"

WORKFLOWS = {
    "mt5_account": {
        "intent": "What is my MT5 demo account balance and equity right now?",
        "expect": "mt5_demo_account_status",
        "must_contain_any": ["10006"],
    },
    "mt5_market": {
        "intent": "Show me the current MT5 quote and recent candle data for BTCUSDm.",
        "expect": "mt5_market_snapshot",
        "must_contain_any": ["bid", "ask", "BTCUSDm"],
    },
    "binance_spot": {
        "intent": "What is the latest BTC/USDT price on Binance Spot Testnet?",
        "expect": "binance_testnet_market_snapshot",
        "must_contain_any": ["59", "spot"],
    },
    "binance_futures": {
        "intent": "Give me the Binance USD-M Futures Testnet BTC/USDT perpetual price.",
        "expect": "binance_testnet_market_snapshot",
        "must_contain_any": ["59", "usdm"],
    },
    "freqtrade": {
        "intent": "Inspect Freqtrade: is it in dry run, what strategy and exchange is it using, and how many open trades are there?",
        "expect": "freqtrade_runtime_status",
        "must_contain_any": ["dry", "NiblitLabManager", "binance"],
    },
}


def _post(path: str, payload: dict, timeout: int = 300) -> dict:
    request = urllib.request.Request(
        f"{CORE}{path}", data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read())


def _get(path: str, timeout: int = 60) -> dict:
    with urllib.request.urlopen(f"{CORE}{path}", timeout=timeout) as response:
        return json.loads(response.read())


def _registry_entry(tool_id: str) -> dict:
    for tool in (_get("/api/capabilities/registry").get("tools") or []):
        if tool.get("tool_id") == tool_id:
            return tool
    return {}


def run_case(name: str) -> dict:
    spec = WORKFLOWS[name]
    record: dict = {
        "case": name, "intent": spec["intent"], "model": MODEL,
        "started_at": time.time(), "http_route": "POST /chat",
    }
    started = time.time()
    try:
        body = _post("/chat", {"text": spec["intent"], "model": MODEL})
    except Exception as exc:  # noqa: BLE001 - a failure is the result
        record.update(status="failed", error=f"{type(exc).__name__}: {exc}")
        record["duration_s"] = round(time.time() - started, 1)
        return record

    record["duration_s"] = round(time.time() - started, 1)
    record["request_id"] = body.get("request_id")
    record["governed"] = body.get("governed")
    record["reply"] = body.get("reply")
    trace = body.get("tool_trace") or []
    record["tool_trace"] = trace
    selected = [item.get("tool") for item in trace]
    record["selected_capabilities"] = selected
    record["call_forms"] = sorted({item.get("call_form") for item in trace
                                   if item.get("call_form")})
    record["execution_statuses"] = [item.get("status") for item in trace]
    record["registry_entry"] = _registry_entry(spec["expect"]) or _registry_entry(
        selected[0] if selected else "")

    observation = ""
    for receipt in (body.get("receipts") or []):
        if isinstance(receipt, dict) and receipt.get("result"):
            observation = json.dumps(receipt["result"])[:1200]
            break
    for item in trace:
        if item.get("result") and not observation:
            observation = json.dumps(item["result"])[:1200]
    record["observation_excerpt"] = observation

    reply_lower = (body.get("reply") or "").lower()
    grounded = any(token.lower() in reply_lower for token in spec["must_contain_any"])
    record["expectation"] = spec["expect"]
    record["expected_capability_called"] = spec["expect"] in selected
    record["answer_grounded_in_observation"] = bool(grounded)
    record["status"] = ("passed" if (spec["expect"] in selected and grounded
                                    and all(s == "success" for s in record["execution_statuses"]))
                        else "failed")
    return record


def main() -> int:
    names = sys.argv[1:] or list(WORKFLOWS)
    unknown = [n for n in names if n not in WORKFLOWS]
    if unknown:
        print(f"unknown cases: {unknown}")
        return 2

    EVIDENCE.mkdir(parents=True, exist_ok=True)
    existing = {"mission": "R25 GGUF venue capability discovery (read-only)",
                "core": CORE, "cases": []}
    if OUT.is_file():
        try:
            existing = json.loads(OUT.read_text(encoding="utf-8"))
        except ValueError:
            pass

    for name in names:
        print(f"[case] {name} ...", flush=True)
        record = run_case(name)
        print(f"       {record['status']} selected={record.get('selected_capabilities')} "
              f"forms={record.get('call_forms')} {record['duration_s']}s", flush=True)
        existing["cases"] = [c for c in existing.get("cases", []) if c.get("case") != name]
        existing["cases"].append(record)
        existing["updated_at"] = time.time()
        OUT.write_text(json.dumps(existing, indent=1), encoding="utf-8")

    passed = sum(1 for c in existing["cases"] if c.get("status") == "passed")
    print(f"\n{passed}/{len(existing['cases'])} cases passed -> {OUT}")
    return 0 if passed == len(existing["cases"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
