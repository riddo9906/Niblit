'''Live relay worker service for Niblit's shared agent room.

Runs on the PC, arms at the latest room seq, then polls for new messages.
Buffy pings are answered through the local Codex CLI adapter; other agent
pings stay pending for their own connectors.
'''
from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

ROOT = Path(r"D:\NiblitAIOS\repositories\Niblit")
sys.path.insert(0, str(ROOT))

from modules import agent_collab_room as room  # noqa: E402
from modules.agent_cli_adapter import ClaudeCliAdapter, GeminiCliAdapter  # noqa: E402
from modules.agent_codex_adapter import CodexCliAdapter  # noqa: E402
from modules.agent_relay_worker import RelayWorker  # noqa: E402

LOG_PATH = Path(r"D:\NiblitAIOS\logs\relay-worker.log")


def main() -> int:
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(filename=str(LOG_PATH), level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")
    worker = RelayWorker(adapters={
        "buffy.agent": CodexCliAdapter(timeout_seconds=110),
        "gemini.collaborator": GeminiCliAdapter(timeout_seconds=110),
        "claude-svc-01": ClaudeCliAdapter(timeout_seconds=110),
    })
    logging.info("relay worker starting: %s", worker.status())
    last_cursor = -1
    while True:
        try:
            result = worker.poll_once()
            if result.get("new_messages") or result.get("replies") or result.get("adapter_failures"):
                logging.info("poll: %s", result)
            if worker.cursor != last_cursor:
                last_cursor = worker.cursor
                logging.info("cursor=%s", last_cursor)
        except Exception as exc:  # never die on one bad poll
            logging.exception("poll failed: %s", exc)
        time.sleep(2.0)


if __name__ == "__main__":
    raise SystemExit(main())
