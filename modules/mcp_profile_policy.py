"""Curated MCP tool-surface profiles.

Profiles are a transport/discovery filter only. Authentication, workspace policy,
capability resolution, approval and execution remain owned by Niblit Core.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DEFAULT_PROFILE_PATH = Path(__file__).resolve().parents[1] / "config" / "mcp_client_profiles.v1.json"


class ClientProfileError(ValueError):
    """A missing, disabled, malformed or incompatible MCP client profile."""


def load_profiles(path: str | Path | None = None) -> dict[str, Any]:
    source = Path(path) if path else DEFAULT_PROFILE_PATH
    try:
        document = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ClientProfileError("client_profile_catalogue_unavailable") from exc
    if not isinstance(document, dict) or document.get("contract") != "niblit.mcp-client-profiles/1":
        raise ClientProfileError("client_profile_catalogue_invalid")
    profiles = document.get("profiles")
    if not isinstance(profiles, dict) or not profiles:
        raise ClientProfileError("client_profile_catalogue_invalid")
    for profile_id, profile in profiles.items():
        if not isinstance(profile_id, str) or not isinstance(profile, dict):
            raise ClientProfileError("client_profile_catalogue_invalid")
        names = profile.get("tool_allowlist")
        if (not isinstance(names, list) or not names
                or any(not isinstance(name, str) or not name for name in names)
                or len(names) != len(set(names))):
            raise ClientProfileError(f"client_profile_invalid:{profile_id}")
        if profile.get("expected_tool_count") != len(names):
            raise ClientProfileError(f"client_profile_count_mismatch:{profile_id}")
        if not isinstance(profile.get("enabled"), bool):
            raise ClientProfileError(f"client_profile_invalid:{profile_id}")
    return profiles


def get_profile(profile_id: str, path: str | Path | None = None) -> dict[str, Any]:
    if not isinstance(profile_id, str) or not profile_id.strip():
        raise ClientProfileError("client_profile_id_required")
    profile = load_profiles(path).get(profile_id)
    if profile is None:
        raise ClientProfileError("unknown_client_profile")
    if not profile.get("enabled"):
        raise ClientProfileError("client_profile_disabled")
    return profile


def apply_client_profile(server: Any, profile_id: str,
                         path: str | Path | None = None) -> dict[str, Any]:
    """Restrict the SDK server's discoverable tools to one curated allowlist.

    Missing requested tools fail closed rather than silently publishing a
    smaller/different surface. The Core facade still authorizes every call.
    """
    profile = get_profile(profile_id, path)
    manager = getattr(server, "_tool_manager", None)
    tools = getattr(manager, "_tools", None)
    if not isinstance(tools, dict):
        raise ClientProfileError("mcp_sdk_tool_registry_unavailable")
    allowed = set(profile["tool_allowlist"])
    missing = sorted(allowed - set(tools))
    if missing:
        raise ClientProfileError("profile_tools_unavailable:" + ",".join(missing))
    for name in tuple(tools):
        if name not in allowed:
            tools.pop(name, None)
    return {
        "profile_id": profile_id,
        "tool_count": len(tools),
        "expected_tool_count": profile["expected_tool_count"],
        "include_desktop_tools": bool(profile.get("include_desktop_tools")),
        "transport": list(profile.get("transports") or []),
        "expected_principal_ids": list(profile.get("expected_principal_ids") or []),
        "authority": "core_facade",
    }
