"""Benchmark LlmToolLoop single-pass native/structured vs two-stage constrained JSON
against Niblit Cloud's llama-server (/v1/chat/completions).
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from modules.llm_tool_loop import LlmToolLoop, make_runtime_status_tool


class _BenchExecutor:
    def niblit_status(self) -> Dict[str, Any]:
        return {"status": "Core: Ready", "services": "12/12 healthy"}


def _build_loop(cloud_url: str, single_pass: bool) -> LlmToolLoop:
    loop = LlmToolLoop(executor=_BenchExecutor(), cloud_root=cloud_url, single_pass_native=single_pass)
    loop.register_capability(
        "list_skills",
        lambda: {"count": 2, "skills": [{"name": "niblit-mcp-operations"}, {"name": "niblit-release-acceptance"}]},
        {
            "type": "function",
            "function": {
                "name": "list_skills",
                "description": "List available Niblit and user-installed SKILL.md instruction packs.",
                "parameters": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            },
        },
        metadata={"provider": "niblit_core", "scope": "native_runtime", "category": "skills", "keywords": ["skill", "skills"]},
    )
    return loop


CASES = [
    ("tool_status", "Check the Niblit runtime status right now.", "runtime_status"),
    ("tool_skills", "List the available Niblit skills.", "list_skills"),
    ("no_tool_chat", "In one short sentence, what is 2 + 2?", None),
]


def run_benchmark(cloud_url: str, model: str) -> Dict[str, Any]:
    tools = [make_runtime_status_tool()]
    summary: Dict[str, Any] = {"model": model, "cloud_url": cloud_url, "modes": {}}
    for mode_name, single_pass in (("single_pass", True), ("two_stage", False)):
        loop = _build_loop(cloud_url, single_pass=single_pass)
        tools_arg = [make_runtime_status_tool(), loop._schemas["list_skills"]]
        rows: List[Dict[str, Any]] = []
        for label, prompt, expected_tool in CASES:
            t0 = time.perf_counter()
            out = loop.chat([{"role": "user", "content": prompt}], tools=tools_arg, model=model, max_tokens=256)
            dt_ms = round((time.perf_counter() - t0) * 1000, 1)
            got_tool = out["trace"][0]["tool"] if out["trace"] else None
            row = {
                "mode": mode_name,
                "case": label,
                "expected": expected_tool,
                "got": got_tool,
                "call_form": out["trace"][0].get("call_form") if out["trace"] else None,
                "passed": got_tool == expected_tool,
                "total_ms": dt_ms,
                "timings_ms": out["timings_ms"],
                "stopped": out["stopped"],
            }
            print(json.dumps(row), flush=True)
            rows.append(row)
        avg_ms = round(sum(r["total_ms"] for r in rows) / max(len(rows), 1), 1)
        pass_count = sum(1 for r in rows if r["passed"])
        summary["modes"][mode_name] = {"passed": f"{pass_count}/{len(rows)}", "avg_ms": avg_ms, "rows": rows}
    return summary


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--cloud-url", default="http://127.0.0.1:8791")
    parser.add_argument("--model", default="qwen2.5-coder-3b")
    args = parser.parse_args()
    summary = run_benchmark(args.cloud_url, args.model)
    print(json.dumps({"summary": {k: {"passed": v["passed"], "avg_ms": v["avg_ms"]} for k, v in summary["modes"].items()}}, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
