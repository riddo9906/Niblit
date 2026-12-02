"""Supervisor entrypoint for the private Niblit Android/Client Portal gateway.

The runtime supervisor owns this process. The gateway itself binds only to
127.0.0.1; Tailscale Serve is the authenticated tailnet ingress.
"""
from __future__ import annotations

import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

log = logging.getLogger("niblit.mobile_gateway.supervisor")


def main() -> int:
    if os.environ.get("NIBLIT_MOBILE_GATEWAY_AUTOSTART") != "1":
        raise RuntimeError("NIBLIT_MOBILE_GATEWAY_AUTOSTART=1 is required")
    if os.environ.get("NIBLIT_API_PORT") != "8801":
        raise RuntimeError("Mobile gateway must target the declared Core API on port 8801")
    portal_db = Path(os.environ.get("NIBLIT_PORTAL_DB_PATH", ""))
    if not portal_db.is_file():
        raise RuntimeError("The approved Client Portal database is unavailable")

    from modules.mobile_runtime_service import start_mobile_gateway

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    gateway = start_mobile_gateway(emit=log.info, port=8214)
    if gateway is None:
        raise RuntimeError("The native mobile gateway declined to start")
    server, thread = gateway
    portal = getattr(server, "_niblit_portal_server", None)
    portal_thread = getattr(server, "_niblit_portal_thread", None)
    stopping = threading.Event()

    def request_stop(_signum, _frame):
        stopping.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, request_stop)
        except (ValueError, OSError):
            pass

    log.info("Mobile gateway supervisor active; loopback ports 8214 and 8768")
    try:
        while not stopping.wait(1.0):
            if not thread.is_alive():
                raise RuntimeError("Mobile gateway server thread exited unexpectedly")
            if portal_thread is not None and not portal_thread.is_alive():
                raise RuntimeError("Client Portal server thread exited unexpectedly")
    finally:
        server.should_exit = True
        if portal is not None:
            portal.should_exit = True
        thread.join(timeout=10)
        if portal_thread is not None:
            portal_thread.join(timeout=10)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        log.exception("Mobile gateway supervisor failed")
        raise
