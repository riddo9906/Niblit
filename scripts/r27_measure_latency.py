"""R27: measure external-surface latency, cold and warm.

Run immediately after a Core restart to capture the cold path, then again to
capture the warm path. Records the first and subsequent timings for the
read-only projection endpoints and for one governed capability call.

Usage::

    PYTHONPATH=. C:/Python314/python.exe scripts/r27_measure_latency.py --label cold
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

EVIDENCE = Path("D:/NiblitAIOS/r27-evidence/latency")
CORE = (os.environ.get("NIBLIT_CORE_URL") or "http://127.0.0.1:8801").rstrip("/")
SECRET = Path(os.environ.get("NIBLIT_EXTERNAL_SECRET_FILE")
              or "D:/NiblitAIOS/secrets/external-jwt.secret")

PROBES = [
    ("GET", "/v1/external/health", None),
    ("GET", "/v1/external/capabilities", None),
    ("GET", "/v1/external/system/status", None),
    ("GET", "/v1/external/workspaces", None),
]


def token() -> str:
    from modules import external_identity

    os.environ.setdefault("NIBLIT_EXTERNAL_JWT_SECRET",
                          SECRET.read_text(encoding="utf-8").strip())
    os.environ.setdefault("NIBLIT_EXTERNAL_ISSUER", "http://127.0.0.1:8794")
    os.environ.setdefault("NIBLIT_EXTERNAL_AUDIENCE", "niblit-mcp-gateway")
    return external_identity.issue_token("freebuff.engineering_operator", ttl_seconds=600)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--warmup-timeout", type=float, default=180.0)
    args = parser.parse_args()

    import httpx

    bearer = token()
    headers = {"Authorization": f"Bearer {bearer}", "Accept": "application/json"}
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    out: dict = {"label": args.label, "core": CORE,
                 "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "rounds": []}

    with httpx.Client(base_url=CORE, timeout=httpx.Timeout(180.0, connect=5.0),
                      follow_redirects=False, trust_env=False) as client:
        # Startup warm-up: a fresh Core builds Core and the governed loop in a
        # background thread. Record how long that takes and whether the first
        # external call still has to wait for it.
        poll = httpx.Client(base_url=CORE, timeout=httpx.Timeout(3.0, connect=2.0),
                            follow_redirects=False, trust_env=False)
        started = time.perf_counter()
        state, warmup = "not_started", {}
        while time.perf_counter() - started < args.warmup_timeout:
            try:
                response = poll.get("/v1/external/health", headers=headers)
                if response.status_code == 200:
                    body = response.json()
                    warmup = body.get("warmup") or {}
                    state = warmup.get("state") or "not_started"
                    if state in {"ready", "failed"}:
                        break
            except httpx.HTTPError:
                pass  # the loop is still being built in the warm-up thread
            time.sleep(0.5)
        poll.close()
        out["warmup"] = {"state": state, "waited_ms": round((time.perf_counter() - started) * 1000, 1),
                         "detail": warmup}

        for round_index in range(args.rounds):
            round_record: dict = {"round": round_index, "probes": []}
            for method, path, body in PROBES:
                started = time.perf_counter()
                response = client.request(method, path, headers=headers, json=body)
                elapsed = round((time.perf_counter() - started) * 1000, 1)
                payload = response.json() if response.content else {}
                round_record["probes"].append({
                    "path": path, "status": response.status_code, "ms": elapsed,
                    "trace_id": (payload or {}).get("trace_id"),
                })
            started = time.perf_counter()
            response = client.post("/v1/external/invoke", headers=headers,
                                   json={"tool": "niblit_list_repositories", "arguments": {}})
            elapsed = round((time.perf_counter() - started) * 1000, 1)
            body_json = response.json() if response.content else {}
            round_record["invoke_list_repositories"] = {
                "status": response.status_code, "ms": elapsed, "ok": body_json.get("ok")}
            out["rounds"].append(round_record)

    out["first_round_total_ms"] = round(
        sum(p["ms"] for p in out["rounds"][0]["probes"])
        + out["rounds"][0]["invoke_list_repositories"]["ms"], 1)
    if len(out["rounds"]) > 1:
        out["second_round_total_ms"] = round(
            sum(p["ms"] for p in out["rounds"][1]["probes"])
            + out["rounds"][1]["invoke_list_repositories"]["ms"], 1)
    path = EVIDENCE / f"latency-{args.label}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({"artifact": str(path),
                      "warmup": out.get("warmup", {}).get("state"),
                      "warmup_waited_ms": out.get("warmup", {}).get("waited_ms"),
                      "first_round_ms": out["first_round_total_ms"],
                      "second_round_ms": out.get("second_round_total_ms"),
                      "first_probe_ms": out["rounds"][0]["probes"][0]["ms"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
