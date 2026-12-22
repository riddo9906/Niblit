"""Small offline check for the workspace map and memory map tools.

Run: python scripts/eval_workspace_memory.py
No service start, no model call, no writes to the memory ledger.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.workspace_map import build_workspace_map  # noqa: E402


def main() -> int:
    result = build_workspace_map(max_files=200)
    print(json.dumps({
        "roots": result["roots"],
        "files_scanned": result["files_scanned"],
        "count": result["count"],
        "truncated": result["truncated"],
        "errors": result["errors"],
        "sample": [item["path"] for item in result["entries"][:10]],
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
