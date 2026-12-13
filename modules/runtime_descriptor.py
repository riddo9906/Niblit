"""Read the one canonical Niblit runtime descriptor.

Every Python consumer takes service names, ports and health routes from
``config/runtime.r23.json``. This module is the only Python reader. It fails
closed: a missing descriptor or an undeclared service raises instead of
falling back to a port remembered in code.

The PowerShell consumers use ``scripts/NiblitRuntimeDescriptor.psm1``, which
reads the same file and applies the same rules.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DESCRIPTOR = ROOT / "config" / "runtime.r23.json"
ENV_VAR = "NIBLIT_RUNTIME_CONFIG"

INVALID_KINDS = ("managed", "external")


class RuntimeDescriptorError(RuntimeError):
    """The descriptor is missing, unreadable or does not declare the name."""


_cache: dict[str, Any] = {"path": "", "mtime": -1, "data": None}


def descriptor_path() -> Path:
    """The descriptor path. ``NIBLIT_RUNTIME_CONFIG`` overrides the repository default."""
    override = os.getenv(ENV_VAR)
    return Path(override) if override else DEFAULT_DESCRIPTOR


def load() -> dict[str, Any]:
    """Load and cache the descriptor; reload when the file changes."""
    path = descriptor_path()
    if not path.is_file():
        raise RuntimeDescriptorError(f"runtime descriptor not found: {path}")
    mtime = path.stat().st_mtime_ns
    if _cache["path"] == str(path) and _cache["mtime"] == mtime:
        return _cache["data"]
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeDescriptorError(
            f"runtime descriptor is not readable JSON: {path}"
        ) from exc
    if not isinstance(data, dict):
        raise RuntimeDescriptorError(f"runtime descriptor is not a JSON object: {path}")
    _cache.update(path=str(path), mtime=mtime, data=data)
    return data


def revision() -> str:
    return str(load().get("revision", ""))


def dependencies() -> list[dict[str, Any]]:
    items = load().get("dependencies")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def service(name: str) -> dict[str, Any]:
    """The dependency contract for one declared service."""
    for item in dependencies():
        if item.get("name") == name:
            return item
    raise RuntimeDescriptorError(
        f"service '{name}' is not declared in {descriptor_path()}"
    )


def block(name: str) -> dict[str, Any]:
    """The start-up configuration block for one declared service."""
    service(name)
    data = load()
    value = data.get(name)
    if not isinstance(value, dict):
        raise RuntimeDescriptorError(
            f"service '{name}' is declared but has no configuration block in {descriptor_path()}"
        )
    return value


def health_url(name: str) -> str:
    url = str(service(name).get("url") or "")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise RuntimeDescriptorError(
            f"service '{name}' has no loopback HTTP health route in {descriptor_path()}"
        )
    return url


def base_url(name: str) -> str:
    """Scheme and authority of the declared health route, e.g. http://127.0.0.1:8801."""
    parts = urlsplit(health_url(name))
    return f"{parts.scheme}://{parts.netloc}"


def port(name: str) -> int:
    parts = urlsplit(health_url(name))
    if parts.port:
        return int(parts.port)
    return 443 if parts.scheme == "https" else 80


def host_prerequisites() -> list[dict[str, Any]]:
    """Host-level prerequisites (PostgreSQL, PgBouncer, llama.cpp). Not Niblit services."""
    items = load().get("host_prerequisites")
    return [item for item in items if isinstance(item, dict)] if isinstance(items, list) else []


def host_prerequisite(name: str) -> dict[str, Any]:
    for item in host_prerequisites():
        if item.get("name") == name:
            return item
    raise RuntimeDescriptorError(
        f"host prerequisite '{name}' is not declared in {descriptor_path()}"
    )


def vps_profile(profile: str) -> dict[str, Any]:
    """The generated VPS edge runtime declaration for one profile (primary, backup)."""
    section = load().get("vps_mcp")
    if not isinstance(section, dict) or not isinstance(section.get(profile), dict):
        raise RuntimeDescriptorError(
            f"VPS MCP profile '{profile}' is not declared in {descriptor_path()}"
        )
    return section[profile]
