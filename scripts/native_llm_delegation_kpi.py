#!/usr/bin/env python3
"""Operational KPI from chat traces: delegation rate, latency, overflow.

Delegation rate is the plan's first-class metric: it should fall release over
release while answer quality holds. The other numbers exist to catch the
regressions that chasing it would cause (latency, context overflow, failures).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.chat_trace import default_trace_dir, read_traces  # noqa: E402


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))
    return round(ordered[index], 2)


def summarize(turns: list[dict]) -> dict:
    total = len(turns)
    delegated = sum(1 for t in turns if (t.get("route") or {}).get("route") == "expert")
    failed = sum(1 for t in turns if (t.get("outcome") or "ok") != "ok")
    overflow = 0
    latencies: list[float] = []
    expert_tokens = 0
    total_tokens = 0
    for turn in turns:
        report = ((turn.get("assembler") or {}).get("budget_report") or {})
        history = report.get("history") or {}
        summary = report.get("summary") or {}
        if int(history.get("turns_dropped") or 0) > 0 or summary.get("dropped"):
            overflow += 1
        latencies.append(float(turn.get("duration_ms") or 0.0))
        answer_tokens = int(((turn.get("answer") or {}).get("tokens") or {})
                            .get("completion_tokens") or 0)
        total_tokens += answer_tokens
        if (turn.get("route") or {}).get("route") == "expert":
            expert_tokens += answer_tokens

    return {
        "contract": "niblit.kpi/1",
        "turns": total,
        "sessions": len({t.get("session_id") for t in turns}),
        "delegation_rate": round(delegated / total, 4) if total else 0.0,
        "error_rate": round(failed / total, 4) if total else 0.0,
        "context_overflow_rate": round(overflow / total, 4) if total else 0.0,
        "latency_ms": {"p50": _percentile(latencies, 0.50),
                       "p95": _percentile(latencies, 0.95)},
        "expert_token_share": round(expert_tokens / total_tokens, 4) if total_tokens else 0.0,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Delegation and operational KPI")
    parser.add_argument("--trace-dir", default=str(default_trace_dir()))
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    turns = list(read_traces([Path(args.trace_dir)]))
    report = summarize(turns)
    text = json.dumps(report, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
