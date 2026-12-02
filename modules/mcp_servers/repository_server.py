"""First-party Niblit MCP server: governed, read-only repository inspection.

This server exposes Niblit's *existing* repository inspection implementation
(``modules.desktop_commander.tool_inspect_repository``) over the official Model
Context Protocol. It is a transport adapter, not a second implementation:

* fixed, read-only git subcommands; no shell string concatenation;
* repository ids resolve through a registry file, so a caller can never pass an
  arbitrary filesystem path;
* unknown ids, non-repositories and unapproved roots are rejected;
* writes are impossible: only inspection is exposed.

Run as a stdio MCP child of Niblit Core:

    python -m modules.mcp_servers.repository_server
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp.server import MCPServer  # noqa: E402  (official SDK, v2 API)

SERVER_ID = "mcp.niblit.repository"
SERVER_VERSION = "1.0.0"

server = MCPServer(
    "niblit-repository",
    version=SERVER_VERSION,
    instructions=(
        "Read-only Niblit repository inspection. Resolve repositories by their "
        "registered id; never accept arbitrary filesystem paths. Never modify a "
        "working tree, index, branch or stash."
    ),
)


def _registry_path() -> Path:
    configured = (os.environ.get("NIBLIT_REPOSITORY_REGISTRY") or "").strip()
    return Path(configured) if configured else _REPO_ROOT / "config" / "repositories.json"


def registered_repositories() -> dict[str, Path]:
    """Load the approved repository id -> canonical path map.

    Missing or malformed configuration is an explicit error, never a silent
    fallback to an arbitrary directory.
    """
    path = _registry_path()
    payload = json.loads(path.read_text(encoding="utf-8"))
    entries = payload.get("repositories") if isinstance(payload, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise ValueError(f"repository registry {path} declares no repositories")
    resolved: dict[str, Path] = {}
    for repository_id, entry in entries.items():
        raw = entry.get("path") if isinstance(entry, dict) else entry
        if not isinstance(raw, str) or not raw.strip():
            continue
        resolved[str(repository_id)] = Path(raw).expanduser().resolve()
    return resolved


def inspect_resolved_repository(repository_id: str, include_diff_summary: bool = False) -> dict[str, Any]:
    """Inspect one registered repository through Core's governed implementation."""
    from modules.desktop_commander import execute

    repositories = registered_repositories()
    path = repositories.get(repository_id)
    if path is None:
        return {
            "error": "unknown_repository_id",
            "repository_id": repository_id,
            "registered_ids": sorted(repositories),
            "read_only": True,
        }
    outcome = execute("desktop.inspect_repository", {"path": str(path)},
                      approved=False, actor=SERVER_ID)
    if outcome.get("status") != "ok":
        return {
            "error": outcome.get("error") or "repository_inspection_failed",
            "repository_id": repository_id,
            "status": outcome.get("status"),
            "read_only": True,
        }
    result = dict(outcome.get("result") or {})
    files = list(result.get("modified") or []) + list(result.get("untracked") or [])
    payload: dict[str, Any] = {
        "repository_id": repository_id,
        "path": result.get("path"),
        "branch": result.get("branch"),
        "head": result.get("head"),
        "clean": bool(result.get("clean")),
        "working_tree": "clean" if result.get("clean") else "dirty",
        "modified_files": result.get("modified") or [],
        "untracked_files": result.get("untracked") or [],
        "changed_file_count": len(files),
        "latest_commit": result.get("latest_commit"),
        "read_only": True,
        "method": (result.get("evidence") or {}).get("method"),
    }
    if include_diff_summary:
        payload["diff_summary"] = {
            "modified": len(result.get("modified") or []),
            "untracked": len(result.get("untracked") or []),
            "note": "Porcelain status summary only; no diff content is executed or returned.",
        }
    return payload


@server.tool(
    description=(
        "Read-only inspection of a registered repository: branch, HEAD commit, "
        "whether the working tree is dirty, and the modified/untracked file names. "
        "Never modifies files. repository_id must be one of the registered ids "
        "(for example niblit-core)."
    )
)
def inspect_repository(repository_id: str, include_diff_summary: bool = False) -> dict[str, Any]:
    """Return real git branch, HEAD and working-tree state for a registered repository."""
    return inspect_resolved_repository(repository_id, include_diff_summary)


@server.tool(
    description=(
        "List the repository ids this server may inspect. Read-only; use this when "
        "you do not know which repository id to pass to inspect_repository."
    )
)
def list_repositories() -> dict[str, Any]:
    """Enumerate approved repository ids and their configured roots."""
    try:
        repositories = registered_repositories()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {"error": "repository_registry_unavailable", "detail": type(exc).__name__}
    return {
        "repositories": [
            {"repository_id": repository_id, "path": str(path)}
            for repository_id, path in sorted(repositories.items())
        ],
        "count": len(repositories),
        "read_only": True,
    }


if __name__ == "__main__":
    server.run("stdio")
