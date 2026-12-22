"""Shared loopback-only client guard for local Niblit services.

The services that must answer only on this machine still bind to 127.0.0.1,
but a reverse proxy or accidental non-loopback bind can forward a remote
caller.  This middleware checks the real client address at the ASGI boundary
and refuses anything that is not loopback.  Tailscale serve forwards from
127.0.0.1, so that path remains available.
"""

from __future__ import annotations

import ipaddress
import json

LOCAL_NAMES = frozenset({"localhost", "testclient", "testserver"})


def is_loopback_host(host: str | None) -> bool:
    """Return True only for a client address that is this machine."""
    value = str(host or "").strip().lower()
    if not value:
        return False
    if value in LOCAL_NAMES:
        return True
    if value.startswith("[") and value.endswith("]"):
        value = value[1:-1]
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return False
    if address.is_loopback:
        return True
    mapped = getattr(address, "ipv4_mapped", None)
    return bool(mapped is not None and mapped.is_loopback)


class LoopbackOnlyMiddleware:
    """ASGI middleware that refuses non-loopback HTTP clients with 403."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        client = scope.get("client") or ("", 0)
        host = client[0] if isinstance(client, (tuple, list)) and client else ""
        if not is_loopback_host(host):
            body = json.dumps({
                "error": "loopback_required",
                "detail": "This service accepts loopback callers only.",
            }).encode("utf-8")
            await send({
                "type": "http.response.start",
                "status": 403,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            })
            await send({"type": "http.response.body", "body": body})
            return
        return await self.app(scope, receive, send)
