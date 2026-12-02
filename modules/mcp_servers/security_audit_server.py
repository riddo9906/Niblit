"""First-party read-only MCP tools for static security and repository hygiene.

Targets are selected by an operator-maintained id registry. The caller never
supplies an absolute path. The server performs no network requests, target
execution or target writes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from mcp.server import MCPServer  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402
from modules.security_audit import scan_repo_health, scan_saml_static  # noqa: E402

SERVER_ID = "mcp.niblit.security_audit"
SERVER_VERSION = "1.0.0"
_TARGETS_FILE = _REPO_ROOT / "config" / "security_audit_targets.json"

server = MCPServer(
    "niblit-security-audit",
    version=SERVER_VERSION,
    instructions=(
        "Read-only static security and repository-health inspection. Select only "
        "an operator-registered repository id; never provide an arbitrary path. "
        "The scanners do not execute target code, access the network, read secret "
        "files or write to scanned repositories. Findings are heuristic review leads."
    ),
)


def registered_targets() -> dict[str, Path]:
    """Load only explicitly registered roots; fail closed on malformed config."""
    payload = json.loads(_TARGETS_FILE.read_text(encoding="utf-8"))
    entries = payload.get("targets") if isinstance(payload, dict) else None
    if not isinstance(entries, dict) or not entries:
        raise ValueError("security audit target registry is empty")
    targets: dict[str, Path] = {}
    for target_id, entry in entries.items():
        raw = entry.get("path") if isinstance(entry, dict) else None
        if not isinstance(raw, str) or not raw.strip():
            continue
        targets[str(target_id)] = Path(raw).expanduser().resolve(strict=True)
    return targets


def _target(repository_id: str) -> Path:
    targets = registered_targets()
    target = targets.get(str(repository_id or "").strip())
    if target is None:
        raise ValueError("unknown_repository_id; choose one of: " + ", ".join(sorted(targets)))
    if not target.is_dir():
        raise ValueError("registered_target_unavailable")
    return target


@server.tool(
    description=(
        "Read-only SAML 2.0 static security audit of an operator-registered repository. "
        "Checks source/config indicators for XML parser hardening, signature validation, "
        "signature-wrapping node selection, issuer/NameID claim binding, replay and time "
        "windows, and ACS/redirect allowlisting. Heuristic only; never executes code or "
        "sends requests. repository_id must be a registered id, not a path."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def saml_static_scan(
    repository_id: Annotated[str, Field(min_length=1, max_length=80)],
    sub_path: Annotated[str, Field(max_length=240)] = "",
    max_files: Annotated[int, Field(ge=1, le=2500)] = 2000,
    max_findings: Annotated[int, Field(ge=1, le=100)] = 60,
) -> dict[str, Any]:
    root = _target(repository_id)
    result = scan_saml_static(root, sub_path, max_files=max_files, max_findings=max_findings)
    result["repository_id"] = repository_id
    result["read_only"] = True
    result["side_effect_level"] = "NONE"
    return result


@server.tool(
    description=(
        "Read-only repository hygiene inventory for an operator-registered repository. "
        "Checks dependency lockfile presence, tests/CI inventory, Docker build-context "
        "ignore rules and environment-file ignore configuration. Does not read .env "
        "contents, secrets, keys or certificates; never executes commands or writes files."
    ),
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def repo_health_scan(
    repository_id: Annotated[str, Field(min_length=1, max_length=80)],
    sub_path: Annotated[str, Field(max_length=240)] = "",
    max_files: Annotated[int, Field(ge=1, le=2500)] = 2500,
) -> dict[str, Any]:
    root = _target(repository_id)
    result = scan_repo_health(root, sub_path, max_files=max_files)
    result["repository_id"] = repository_id
    result["read_only"] = True
    result["side_effect_level"] = "NONE"
    return result


@server.tool(
    description="List the fixed repository ids that this read-only security-audit server is permitted to inspect.",
    annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False),
)
def list_audit_targets() -> dict[str, Any]:
    targets = registered_targets()
    payload = json.loads(_TARGETS_FILE.read_text(encoding="utf-8"))
    descriptions = payload.get("targets", {})
    return {
        "targets": [
            {
                "repository_id": target_id,
                "description": str(descriptions.get(target_id, {}).get("description") or "Registered repository"),
            }
            for target_id in sorted(targets)
        ],
        "count": len(targets),
        "read_only": True,
        "side_effect_level": "NONE",
    }


if __name__ == "__main__":
    server.run("stdio")
