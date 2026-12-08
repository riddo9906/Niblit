#!/usr/bin/env python3
"""Replay a stored chat trace and report whether the route/answer reproduce.

Usage::

    python scripts/native_llm_trace_replay.py list --dir D:/NiblitAIOS/r21-data/chat_traces
    python scripts/native_llm_trace_replay.py show --dir ... --id <trace_id>
    python scripts/native_llm_trace_replay.py replay --dir ... --id <trace_id> --live
    python scripts/native_llm_trace_replay.py golden --dir ... --golden config/native_llm/golden_set.v1.jsonl

``--live`` sends the stored messages through the governed gateway's active
binding; without it, replay uses an echo runner and only proves the stored
record's own determinism. Nothing here starts a server.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.chat_router import decide, parse_route  # noqa: E402
from modules.chat_trace import (  # noqa: E402
    default_trace_dir,
    find_trace,
    read_traces,
    replay,
    session_split,
)


def _gateway_runner(route: dict | None = None):
    def runner(messages):
        from modules.native_inference_gateway import get_native_inference_gateway

        response = get_native_inference_gateway().chat(
            messages, max_tokens=256, correlation_id="trace-replay"
        )
        return {
            "text": response["text"],
            "route": route or {},
            "model_id": response["model_id"],
            "tokens": response.get("usage") or {},
            "outcome": "ok",
        }

    return runner


def _echo_runner(messages):
    last = messages[-1]["content"] if messages else ""
    return {"text": f"echo:{last}", "route": {}, "model_id": ""}


def _golden(path: Path) -> int:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    agree = 0
    for row in rows:
        # The golden set names the expert it expects; routing without one can
        # only ever choose native for an expert turn.
        experts = [row["expert"]] if row.get("expert") else []
        decided = decide(row["text"], experts=experts)
        expected = row.get("expected_route")
        ok = decided["route"] == expected
        agree += 1 if ok else 0
        print(json.dumps({"id": row.get("id"), "expected": expected,
                          "got": decided["route"], "ok": ok}))
    total = len(rows) or 1
    rate = agree / total
    print(json.dumps({"agreement": round(rate, 4), "turns": len(rows),
                      "threshold": 0.85, "passed": rate >= 0.85}))
    return 0 if rate >= 0.85 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay chat traces")
    parser.add_argument("command", choices=("list", "show", "replay", "split", "golden"))
    parser.add_argument("--dir", default=str(default_trace_dir()))
    parser.add_argument("--id", default="")
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--golden", default=str(ROOT / "config/native_llm/golden_set.v1.jsonl"))
    args = parser.parse_args(argv)

    directory = Path(args.dir)
    if args.command == "golden":
        return _golden(Path(args.golden))

    turns = list(read_traces([directory]))
    if args.command == "list":
        for turn in turns:
            print(json.dumps({
                "trace_id": turn.get("trace_id"),
                "session_id": turn.get("session_id"),
                "route": (turn.get("route") or {}).get("route"),
                "outcome": turn.get("outcome"),
            }))
        print(f"{len(turns)} turn(s) in {directory}")
        return 0

    if args.command == "split":
        train, val = session_split(turns)
        print(json.dumps({"train": len(train), "val": len(val),
                          "sessions": len({t.get("session_id") for t in turns})}))
        return 0

    turn = find_trace([directory], args.id)
    if turn is None:
        print(f"trace {args.id!r} not found in {directory}")
        return 1
    if args.command == "show":
        print(json.dumps(turn, indent=2, ensure_ascii=False))
        return 0

    stored_route = turn.get("route") or {}
    runner = _gateway_runner(stored_route) if args.live else _echo_runner
    result = replay(turn, runner)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0 if result["deterministic"] or not args.live else 1


if __name__ == "__main__":
    raise SystemExit(main())
