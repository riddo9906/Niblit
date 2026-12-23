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
from typing import Annotated, Any

from pydantic import Field

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp.server import MCPServer  # noqa: E402  (official SDK, v2 API)
from mcp.types import ToolAnnotations  # noqa: E402
from modules import repository_read  # noqa: E402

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


def read_registered_repository_file(repository_id: str, rel_path: str, *,
                                    start_line: int | None = None,
                                    end_line: int | None = None,
                                    max_chars: int | None = None) -> dict[str, Any]:
    """Read a bounded file from one registered repository through the policy."""
    try:
        repositories = registered_repositories()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "ok": False, "status": "error",
            "reason_code": "repository_registry_unavailable",
            "error": type(exc).__name__, "contract": repository_read.CONTRACT,
            "read_only": True, "repository_id": str(repository_id or ""),
            "path": str(rel_path or ""),
        }
    rid = str(repository_id or "").strip()
    repo_root = repositories.get(rid)
    if repo_root is None:
        return {
            "ok": False, "status": "denied", "reason_code": "unknown_repository_id",
            "error": "repository_id is not one of the registered repositories",
            "registered_ids": sorted(repositories), "contract": repository_read.CONTRACT,
            "read_only": True, "repository_id": rid, "path": str(rel_path or ""),
        }
    if not repo_root.is_dir():
        return {
            "ok": False, "status": "error", "reason_code": "repository_unavailable",
            "error": "registered repository root is not a directory",
            "contract": repository_read.CONTRACT, "read_only": True,
            "repository_id": rid, "path": str(rel_path or ""),
        }
    return repository_read.read_repository_file(
        repo_root, rel_path, repository_id=rid, start_line=start_line,
        end_line=end_line, max_chars=max_chars,
    )


def search_registered_repository(repository_id: str, *, query: str | None = None,
                                 rel_path: str = "", max_results: int | None = None) -> dict[str, Any]:
    """Search paths/content or list files in one registered repository."""
    try:
        repositories = registered_repositories()
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        return {
            "ok": False, "status": "error",
            "reason_code": "repository_registry_unavailable",
            "error": type(exc).__name__, "contract": repository_read.CONTRACT,
            "read_only": True, "repository_id": str(repository_id or ""),
            "path": str(rel_path or ""),
        }
    rid = str(repository_id or "").strip()
    repo_root = repositories.get(rid)
    if repo_root is None:
        return {
            "ok": False, "status": "denied", "reason_code": "unknown_repository_id",
            "error": "repository_id is not one of the registered repositories",
            "registered_ids": sorted(repositories), "contract": repository_read.CONTRACT,
            "read_only": True, "repository_id": rid, "path": str(rel_path or ""),
        }
    if not repo_root.is_dir():
        return {
            "ok": False, "status": "error", "reason_code": "repository_unavailable",
            "error": "registered repository root is not a directory",
            "contract": repository_read.CONTRACT, "read_only": True,
            "repository_id": rid, "path": str(rel_path or ""),
        }
    return repository_read.search_repository(
        repo_root, repository_id=rid, query=query, rel_path=rel_path,
        max_results=max_results,
    )


@server.tool(
    description=(
        "Read a text or source file from a registered Niblit repository. Read-only; "
        "bounded by line range and character limit. repository_id must be a "
        "registered id (for example niblit-core or niblit-ui), and path must be "
        "relative to that repository root. Secret and credential files are refused."
    ),
    title="Read a repository file",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                idempotentHint=True, openWorldHint=False),
)
def read_repository_file(
    repository_id: Annotated[str, Field(min_length=1, max_length=120, description="Registered Niblit repository id, for example niblit-core.")],
    path: Annotated[str, Field(min_length=1, max_length=500, description="File path relative to the registered repository root, for example modules/server.py.")],
    start_line: Annotated[int | None, Field(ge=1, description="Optional first line, 1-based.")] = None,
    end_line: Annotated[int | None, Field(ge=1, description="Optional last line, inclusive.")] = None,
    max_chars: Annotated[int | None, Field(ge=1, description="Maximum characters to return; Core bounds the value.")] = None,
) -> dict[str, Any]:
    """Return bounded source text from one registered repository file."""
    return read_registered_repository_file(
        repository_id, path, start_line=start_line, end_line=end_line,
        max_chars=max_chars,
    )


@server.tool(
    description=(
        "Read-only repository search and file list for a registered Niblit repository. "
        "Omit query to list permitted files under path; pass query to search file paths "
        "and bounded UTF-8 text content. Secret and credential files and oversized files "
        "are skipped. Use read_repository_file to read a matched path in detail."
    ),
    title="Search or list repository files",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                idempotentHint=True, openWorldHint=False),
)
def search_repository(
    repository_id: Annotated[str, Field(min_length=1, max_length=120, description="Registered Niblit repository id, for example niblit-core.")],
    query: Annotated[str | None, Field(max_length=200, description="Text to find in permitted paths and content; omit to list files.")] = None,
    path: Annotated[str | None, Field(max_length=500, description="Optional directory path relative to the repository root; default root.")] = None,
    max_results: Annotated[int | None, Field(ge=1, le=200, description="Maximum files or matches; Core bounds the value.")] = None,
) -> dict[str, Any]:
    """Return bounded file paths or search matches from one registered repository."""
    return search_registered_repository(
        repository_id, query=query, rel_path=str(path or ""),
        max_results=max_results,
    )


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
