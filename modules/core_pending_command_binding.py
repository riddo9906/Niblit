"""Core-owned pending command registry for one-shot remote human approval.

Android responses carry assertions only. Authoritative command data remains in
this Core process and is never reconstructed from a phone-supplied payload.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Mapping

PROTECTED_POSITION_ID = "622748453"
FORBIDDEN_SCOPES = frozenset({
    "niblit.approve", "trading.demo.dispatch", "trading.live.dispatch",
})


def canonical_action_digest(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _contains_protected(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(PROTECTED_POSITION_ID in str(key) or _contains_protected(item)
                   for key, item in value.items())
    if isinstance(value, (list, tuple, set)):
        return any(_contains_protected(item) for item in value)
    if isinstance(value, (str, int)):
        return PROTECTED_POSITION_ID in str(value)
    return False


class CorePendingCommandRegistry:
    """In-process Core authority; a pending item is immutable after registration."""

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 ttl_seconds: int = 120, max_pending: int = 128) -> None:
        self._clock = clock
        self._ttl = max(15, min(int(ttl_seconds), 300))
        self._max_pending = max(1, min(int(max_pending), 1024))
        self._lock = threading.RLock()
        self._records: dict[str, dict[str, Any]] = {}

    def register_pending_command(
        self, *, command: str, invocation: str, action_payload: Mapping[str, Any],
        scope: str, workspace_root: str, operator_identity: str,
        operator_node_id: str,
    ) -> dict[str, Any]:
        if not isinstance(action_payload, Mapping):
            return self._refused("action_payload_invalid")
        if _contains_protected(action_payload) or PROTECTED_POSITION_ID in str(invocation):
            return self._refused("protected_position_excluded")
        normalized_scope = str(scope or "").strip().casefold()
        if normalized_scope in FORBIDDEN_SCOPES:
            return self._refused("scope_not_eligible_for_remote_operator_approval")
        if not all(str(x or "").strip() for x in (command, invocation, workspace_root, operator_identity, operator_node_id)):
            return self._refused("pending_command_binding_incomplete")
        now = int(self._clock())
        pending_id = "pcmd-" + uuid.uuid4().hex
        action_binding = {
            "command": str(command)[:160],
            "invocation": str(invocation),
            "action_payload": copy.deepcopy(dict(action_payload)),
        }
        record = {
            "pending_id": pending_id,
            "command": action_binding["command"],
            "invocation": action_binding["invocation"],
            "action_payload": copy.deepcopy(action_binding["action_payload"]),
            "action_binding": copy.deepcopy(action_binding),
            "action_digest": canonical_action_digest(action_binding),
            "scope": normalized_scope,
            "workspace_root": str(Path(workspace_root)),
            "operator_identity": str(operator_identity).strip().casefold(),
            "operator_node_id": str(operator_node_id).strip(),
            "created_at": now,
            "expires_at": now + self._ttl,
            "status": "pending",
            "challenge_id": None,
        }
        with self._lock:
            self._expire_locked(now)
            if len(self._records) >= self._max_pending:
                return self._refused("pending_command_capacity_reached")
            self._records[pending_id] = record
        # No raw invocation or action payload is included in this public receipt.
        return {
            "ok": True, "pending_id": pending_id,
            "action_digest": record["action_digest"], "scope": normalized_scope,
            "workspace_root": record["workspace_root"], "expires_at": record["expires_at"],
            "backend_default": "paper", "dispatched": False,
        }

    def bind_challenge(self, *, pending_id: str, challenge_id: str) -> dict[str, Any]:
        """Bind the exact one-shot Android challenge before it is delivered."""
        value = str(challenge_id or "").strip()
        if not value or len(value) > 256 or any(ord(char) < 0x21 for char in value):
            return self._refused("challenge_id_invalid")
        with self._lock:
            record = self._records.get(str(pending_id))
            if record is None or record["status"] != "pending":
                return self._refused("pending_command_not_available")
            if int(self._clock()) >= record["expires_at"]:
                record["status"] = "expired"
                return self._refused("pending_command_expired")
            if record.get("challenge_id") is not None:
                return self._refused("pending_command_challenge_already_bound")
            record["challenge_id"] = value
        return {"ok": True, "pending_id": str(pending_id), "backend_default": "paper", "dispatched": False}
    def get_pending(self, pending_id: str) -> dict[str, Any] | None:
        with self._lock:
            record = self._records.get(str(pending_id))
            return copy.deepcopy(record) if record is not None else None

    def bind_and_consume_verified_assertion(
        self, *, pending_id: str, assertion: Mapping[str, Any],
        durable_consumer: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        executor: Callable[[Mapping[str, Any]], Mapping[str, Any]],
    ) -> dict[str, Any]:
        """Dual-consume first, then execute only Core's stored command payload."""
        if not isinstance(assertion, Mapping):
            return self._refused("verified_assertion_required")
        if assertion.get("operator_confirmed") is not True or assertion.get("single_use") is not True:
            return self._refused("operator_not_confirmed")
        if assertion.get("issuer_channel") != "core_operator_ui":
            return self._refused("untrusted_issuer_channel")
        # Android must not be able to smuggle alternate command data.
        forbidden_fields = {"command", "invocation", "arguments", "action_payload", "payload", "args"}
        if forbidden_fields.intersection(assertion):
            return self._refused("android_command_override_rejected")
        now = int(self._clock())
        with self._lock:
            record = self._records.get(str(pending_id))
            if record is None:
                return self._refused("pending_command_not_found")
            if record["status"] != "pending":
                return self._refused("pending_command_already_resolved")
            if now >= record["expires_at"]:
                record["status"] = "expired"
                return self._refused("pending_command_expired")
            bound_challenge = record.get("challenge_id")
            if not isinstance(bound_challenge, str) or not bound_challenge.strip():
                return self._refused("challenge_not_bound")
            checks = (
                (str(assertion.get("challenge_id") or "") == str(record.get("challenge_id") or ""), "challenge_id_mismatch"),
                (str(assertion.get("action_digest") or "") == record["action_digest"], "action_digest_mismatch"),
                (str(assertion.get("scope") or "").casefold() == record["scope"], "scope_mismatch"),
                (str(assertion.get("workspace_root") or "") == record["workspace_root"], "workspace_mismatch"),
                (str(assertion.get("operator_identity") or "").strip().casefold() == record["operator_identity"], "operator_identity_mismatch"),
                (str(assertion.get("tailscale_node_id") or "").strip() == record["operator_node_id"], "tailscale_node_mismatch"),
            )
            for ok, reason in checks:
                if not ok:
                    return self._refused(reason)
            # Reserve once under the lock. Concurrent responses cannot execute.
            record["status"] = "consuming"
            authoritative = copy.deepcopy(record)

        try:
            durable = durable_consumer({
                "pending_id": authoritative["pending_id"],
                "command": authoritative["command"],
                "invocation": authoritative["invocation"],
                "action_payload": copy.deepcopy(authoritative["action_payload"]),
                "action_digest": authoritative["action_digest"],
                "scope": authoritative["scope"],
                "workspace_root": authoritative["workspace_root"],
                "operator_identity": authoritative["operator_identity"],
                "operator_node_id": authoritative["operator_node_id"],
            })
            if not isinstance(durable, Mapping) or durable.get("ok") is not True:
                raise RuntimeError("durable_consumption_refused")
        except Exception:
            with self._lock:
                current = self._records.get(str(pending_id))
                if current is not None and current["status"] == "consuming":
                    current["status"] = "refused"
            return self._refused("durable_consumption_failed")

        with self._lock:
            current = self._records.get(str(pending_id))
            if current is None or current["status"] != "consuming":
                return self._refused("pending_command_state_changed")
            current["status"] = "consumed"

        try:
            result = executor({
                "pending_id": authoritative["pending_id"],
                "command": authoritative["command"],
                "invocation": authoritative["invocation"],
                "action_payload": copy.deepcopy(authoritative["action_payload"]),
                "action_digest": authoritative["action_digest"],
                "scope": authoritative["scope"],
                "workspace_root": authoritative["workspace_root"],
                "operator_identity": authoritative["operator_identity"],
                "operator_node_id": authoritative["operator_node_id"],
                "backend_default": "paper", "dispatched": False,
            })
            if not isinstance(result, Mapping):
                raise TypeError("core_executor_result_invalid")
        except Exception:
            with self._lock:
                current = self._records.get(str(pending_id))
                if current is not None:
                    current["status"] = "execution_failed"
            return self._refused("core_execution_failed_after_approval")
        return {
            "ok": bool(result.get("ok", True)), "pending_id": pending_id,
            "durable_consumed": True, "command_executed": True,
            "backend_default": "paper", "dispatched": False,
            "result": dict(result),
        }

    def _expire_locked(self, now: int) -> None:
        for record in self._records.values():
            if record["status"] == "pending" and now >= record["expires_at"]:
                record["status"] = "expired"

    @staticmethod
    def _refused(reason: str) -> dict[str, Any]:
        return {"ok": False, "reason": reason, "backend_default": "paper",
                "dispatched": False, "dispatch_authorized": False}


__all__ = ["CorePendingCommandRegistry", "canonical_action_digest"]
