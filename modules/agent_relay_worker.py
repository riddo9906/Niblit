'''Bounded relay worker for the shared agent room.

The worker watches the room for new messages and queues pings for the agents
that should read them. It never speaks as a human, never approves anything and
never writes outside the room. Activation is demand-driven: when no new message
exists, one poll does nothing.

Rules
-----
* Self-echo drop: messages sent by the worker principal are ignored.
* A human operator message targets the named recipient, or every other room
  agent when recipient is all.
* An agent message targets only explicitly mentioned agents (@name or @all),
  or its named recipient. This stops agents pinging each other in a loop.
* max_hops caps reply chains: a reply inherits parent hop + 1, and no ping is
  created once the cap is reached.
* Dedup and lease state live in CollabStore; this module only asks it to
  create pings. Optional adapters can deliver a wake to an agent session.
'''
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from modules import agent_collab_room as room

RELAY_PRINCIPAL_ID = "relay.worker"
RELAY_SESSION_ID = "relay-worker-1"
DEFAULT_MAX_HOPS = 3
_MENTION = re.compile(r"@([a-z0-9][a-z0-9._-]{2,60})")


class RelayWorker:
    def __init__(self, store: room.CollabStore | None = None,
                 room_id: str = room.DEFAULT_ROOM_ID,
                 principal_id: str = RELAY_PRINCIPAL_ID,
                 session_id: str = RELAY_SESSION_ID,
                 max_hops: int = DEFAULT_MAX_HOPS,
                 adapters: dict[str, Callable[[str, dict[str, Any]], bool]] | None = None):
        self.store = store or room.get_store()
        self.room_id = room._room_id(room_id)
        self.principal_id = principal_id
        self.session_id = session_id
        self.max_hops = max(1, int(max_hops))
        self.adapters = dict(adapters or {})
        self.cursor = 0
        self.armed = False
        self.hops: dict[str, int] = {}
        self.last_poll_at = 0.0

    def _wake_cursor(self) -> int:
        page = self.store.read(self.room_id, after=0, limit=room.MAX_MESSAGES_PER_READ)
        cursor = page["last_seq"]
        return int(cursor)

    def _role_for(self, principal_id: str) -> str:
        config_path = Path(__file__).resolve().parents[1] / "config" / "external_principals.json"
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
            return str((data.get("principals") or {}).get(principal_id, {}).get("role") or "niblit.agent")
        except (OSError, ValueError, TypeError):
            return "niblit.agent"

    def targets_for(self, message: dict[str, Any]) -> list[str]:
        known = room.list_recipients()
        sender = message["sender_principal_id"]
        recipient = (message.get("recipient") or "all").strip()
        body = message.get("body") or ""
        mentioned = [m for m in _MENTION.findall(body) if m in known]
        wants_all = "@all" in body or "@everyone" in body
        if recipient != "all" and recipient in known:
            targets = [recipient]
        elif sender == room.HUMAN_OPERATOR_PRINCIPAL:
            targets = list(known)
        elif wants_all:
            targets = list(known)
        else:
            targets = mentioned
        return [t for t in targets if t != sender and t != self.principal_id]

    def _hop_for(self, message: dict[str, Any]) -> int:
        parent = (message.get("reply_to") or "").strip()
        if parent and parent in self.hops:
            return self.hops[parent] + 1
        return self.hops.get(message["message_id"], 0)

    def poll_once(self) -> dict[str, Any]:
        self.last_poll_at = time.time()
        if not self.armed:
            self.cursor = self._wake_cursor()
            self.armed = True
            return {"ok": True, "activated": False, "new_messages": 0, "pings_created": 0,
                    "reason": "armed_at_latest_seq", "cursor": self.cursor}
        page = self.store.read(self.room_id, after=self.cursor, limit=room.MAX_MESSAGES_PER_READ)
        messages = page["messages"]
        if not messages:
            return {"ok": True, "activated": False, "new_messages": 0, "pings_created": 0,
                    "reason": "idle", "cursor": self.cursor}
        created = 0
        skipped_hops = 0
        replies: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        for message in messages:
            self.cursor = max(self.cursor, int(message["seq"]))
            if message["sender_principal_id"] == self.principal_id:
                continue
            hop = self._hop_for(message)
            self.hops[message["message_id"]] = hop
            if hop >= self.max_hops:
                skipped_hops += 1
                continue
            targets = self.targets_for(message)
            if not targets:
                continue
            result = self.store.create_pings(
                self.room_id, message["message_id"], targets,
                requested_by=self.principal_id,
                requested_by_role="niblit.relay_worker", seq=int(message["seq"]))
            created += len(result["pings"])
            for target in targets:
                adapter = self.adapters.get(target)
                if adapter is None:
                    continue
                ping = next((item for item in result["pings"] if item["target_principal_id"] == target), None)
                if ping is None:
                    continue
                claimed = self.store.claim_ping(self.room_id, target, self.session_id)
                if not claimed.get("claimed"):
                    continue
                ping_id = claimed["ping"]["ping_id"]
                try:
                    draft = adapter(target, message)
                except Exception as exc:  # adapter failure never blocks the room
                    draft = ""
                    failed.append({"target": target, "error": type(exc).__name__})
                if isinstance(draft, bool):
                    draft = ""
                draft = (draft or "").strip()[:room.MAX_MESSAGE_CHARS]
                if not draft:
                    self.store.ack_ping(self.room_id, ping_id, self.session_id, reason_code="adapter_empty")
                    failed.append({"target": target, "error": "adapter_failed"})
                    continue
                role = self._role_for(target)
                posted = self.store.post(
                    self.room_id, target, draft, role=role, client_id="codex-cli",
                    reply_to=message["message_id"], session_id=self.session_id + ":codex-cli")
                self.store.ack_ping(self.room_id, ping_id, self.session_id, reason_code="adapter_replied")
                replies.append({"target": target, "message_id": posted["message"]["message_id"],
                                "seq": posted["message"]["seq"]})
        return {"ok": True, "activated": True, "new_messages": len(messages),
                "pings_created": created, "skipped_max_hops": skipped_hops,
                "adapter_failures": failed, "replies": replies, "cursor": self.cursor}

    def status(self) -> dict[str, Any]:
        return {"principal_id": self.principal_id, "session_id": self.session_id,
                "room_id": self.room_id, "cursor": self.cursor,
                "max_hops": self.max_hops, "adapters": sorted(self.adapters),
                "last_poll_at": self.last_poll_at}


def run_worker_loop(stop_event: Any = None, interval_seconds: float = 2.0,
                    worker: RelayWorker | None = None) -> dict[str, Any]:
    worker = worker or RelayWorker()
    ticks = 0
    while stop_event is None or not stop_event.is_set():
        try:
            worker.poll_once()
        except Exception:
            pass
        ticks += 1
        if stop_event is not None:
            stop_event.wait(interval_seconds)
    return {"ok": True, "ticks": ticks, "last": worker.status()}


__all__ = ["RelayWorker", "run_worker_loop", "RELAY_PRINCIPAL_ID",
           "RELAY_SESSION_ID", "DEFAULT_MAX_HOPS"]
