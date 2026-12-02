"""Frozen entrypoint for Niblit's loopback-only Streamable HTTP MCP gateway."""
from __future__ import annotations

import os

import uvicorn

from modules.mcp_gateway_app import app


def main() -> int:
    host = (os.environ.get("NIBLIT_MCP_HOST") or "127.0.0.1").strip()
    if host not in {"127.0.0.1", "::1", "localhost"}:
        raise SystemExit("refusing to bind the MCP gateway to a non-loopback address")

    port = int(os.environ.get("NIBLIT_MCP_PORT", "8794"))
    log_level = (os.environ.get("NIBLIT_MCP_LOG_LEVEL") or "info").lower()
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level=log_level,
        access_log=False,
    )
    server = uvicorn.Server(config)
    app.state.uvicorn_server = server
    server.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
