"""Module-level MCP HTTP app for the managed gateway process.

The gateway is a transport adapter only. Every tool request is authenticated
and forwarded to the Core governed external-capability facade.
"""
from __future__ import annotations

import hmac
import os
from pathlib import Path

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from modules.mcp_servers.niblit_gateway_server import build_http_app

_HOST = (os.environ.get("NIBLIT_MCP_HOST") or "127.0.0.1").strip()
_PATH = (os.environ.get("NIBLIT_MCP_PATH") or "/mcp").strip() or "/mcp"

_CLIENT_PROFILE = (os.environ.get("NIBLIT_MCP_CLIENT_PROFILE") or "").strip() or None
app = build_http_app(host=_HOST, path=_PATH, client_profile_id=_CLIENT_PROFILE)

from modules.port_security_gate import PortSecurityGateMiddleware
app.add_middleware(PortSecurityGateMiddleware)


async def _request_graceful_shutdown(request: Request) -> JSONResponse:
    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1", "localhost"}:
        return JSONResponse({"error": "loopback access required"}, status_code=403)

    key_path = (os.environ.get("NIBLIT_MCP_SERVICE_CONTROL_KEY_FILE") or "").strip()
    try:
        expected = Path(key_path).read_text(encoding="utf-8").strip() if key_path else ""
    except OSError:
        expected = ""
    supplied = request.headers.get("X-Niblit-Service-Key", "")
    if not expected or not hmac.compare_digest(supplied, expected):
        return JSONResponse({"error": "service control authorization required"}, status_code=403)

    server = getattr(request.app.state, "uvicorn_server", None)
    if server is None:
        return JSONResponse({"error": "server lifecycle is not available"}, status_code=503)
    server.should_exit = True
    return JSONResponse({"status": "shutdown_requested"}, status_code=202)


# Put the private lifecycle route ahead of any SDK catch-all routes.
app.routes.insert(0, Route(
    "/internal/desktop/shutdown",
    endpoint=_request_graceful_shutdown,
    methods=["POST"],
))

__all__ = ["app"]


async def _gateway_status(request: Request) -> JSONResponse:
    client_host = request.client.host if request.client else ""
    if client_host not in {"127.0.0.1", "::1", "localhost"}:
        return JSONResponse({"error": "loopback access required"}, status_code=403)
    profile = None
    if _CLIENT_PROFILE:
        from modules.mcp_profile_policy import get_profile
        profile = get_profile(_CLIENT_PROFILE)
    shared_profiles = [item.strip() for item in
                       (os.environ.get("NIBLIT_MCP_CLIENT_PROFILES") or "").split(",")
                       if item.strip()]
    tool_count = profile.get("expected_tool_count") if profile else None
    expected_principals = list(profile.get("expected_principal_ids", [])) if profile else []
    if len(shared_profiles) > 1:
        from modules.mcp_profile_policy import load_profiles
        profiles = load_profiles()
        union: set[str] = set()
        expected_principals = []
        for profile_id in shared_profiles:
            entry = profiles.get(profile_id)
            if not isinstance(entry, dict):
                continue
            union.update(entry.get("tool_allowlist") or [])
            expected_principals.extend(entry.get("expected_principal_ids") or [])
        tool_count = len(union)
    return JSONResponse({
        "status": "ok",
        "transport": "streamable-http",
        "stateless_http": True,
        "client_profile_id": _CLIENT_PROFILE,
        "client_profile_ids": shared_profiles or ([_CLIENT_PROFILE] if _CLIENT_PROFILE else []),
        "configured_tool_count": tool_count,
        "expected_principal_ids": expected_principals,
        "resources": [
            "niblit://governance/client-profiles",
            "niblit://governance/workspace-policy",
            "niblit://governance/memory-ownership",
        ],
        "prompts": [
            "governed_multi_agent_handoff",
            "bountyforge_evidence_to_package",
        ],
        "connected_sessions": "not_tracked",
    })


app.routes.insert(0, Route(
    "/internal/status",
    endpoint=_gateway_status,
    methods=["GET"],
))
