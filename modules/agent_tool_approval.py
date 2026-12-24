"""Small, testable helpers for one-time human approval of agent tool calls."""
from __future__ import annotations

import ipaddress
import time
import uuid
from urllib.parse import urlsplit
from typing import Any


def operator_origin_allowed(request: Any) -> bool:
    """Accept only local UI or a peer inside the user's Tailscale CGNAT range."""
    def trusted_host(value):
        if not value:
            return False
        host = str(value).strip().lower()
        if host in {"localhost", "127.0.0.1", "::1", "tauri.localhost"}:
            return True
        try:
            return ipaddress.ip_address(host) in ipaddress.ip_network("100.64.0.0/10")
        except ValueError:
            return False

    origin = request.headers.get("origin", "")
    host_header = request.headers.get("host", "")
    try:
        parsed_origin = urlsplit(origin)
        host = urlsplit("//" + host_header).hostname
        origin_host = parsed_origin.hostname
        # A trusted peer and two independently trusted hostnames are not
        # sufficient: require same-origin host binding to reject a trusted
        # Tailscale Origin paired with a different local Host (or vice versa).
        valid_origin_scheme = parsed_origin.scheme in {"http", "https", "tauri"}
        loopback_aliases = {"localhost", "127.0.0.1", "::1", "tauri.localhost"}
        host_key = "loopback" if host and host.casefold() in loopback_aliases else (host or "").casefold()
        origin_key = "loopback" if origin_host and origin_host.casefold() in loopback_aliases else (origin_host or "").casefold()
        same_origin_host = bool(host_key and origin_key and host_key == origin_key)
    except (TypeError, ValueError):
        return False
    peer = request.client.host if request.client else None
    return bool(
        origin and valid_origin_scheme and same_origin_host
        and trusted_host(host) and trusted_host(origin_host) and trusted_host(peer)
    )


def consume_pending_approval(
    approval_id: str,
    pending: dict[str, dict],
    lock: Any,
    *,
    now: float | None = None,
    ready: Any = None,
) -> tuple[dict | None, str]:
    """Atomically consume a valid approval once; never return it twice.

    The ready callback is checked under the same lock after expiry validation.
    A not-ready Core leaves a valid approval pending, matching the API contract.
    """
    current = time.time() if now is None else float(now)
    with lock:
        item = pending.get(approval_id)
        if item is None:
            return None, "unavailable"
        if item.get("expires_at", 0) <= current:
            pending.pop(approval_id, None)
            return None, "expired"
        if ready is not None and not ready():
            return dict(item), "not_ready"
        consumed = dict(item)
        pending.pop(approval_id, None)
        return consumed, "consumed"


def register_pending_approvals(
    request_id: str,
    trace: list[dict],
    pending: dict[str, dict],
    lock: Any,
    metadata: dict,
    permission_actions: dict,
    ttl_seconds: int = 600,
    max_pending: int = 128,
    *,
    principal_context: dict | None = None,
    default_workspace_id: str = "chat",
) -> None:
    """Create Core-owned, argument-bound approvals for PDP approval denials.

    The process-local map stores only the UI replay payload/correlation. The
    approval state, human decision and one-time consumption live in Core's
    approval authority.
    """
    if not isinstance(principal_context, dict) or not principal_context.get("principal_id"):
        return
    from pathlib import Path
    from modules.approval_authority import approval_record, issue_approval
    from modules.core_tool_runtime import layer8_workspace_for_tool
    from modules.workspace_selection import (
        load_workspace_settings, resolve_workspace_selection,
    )

    now = time.time()
    settings = load_workspace_settings()
    with lock:
        for key in list(pending):
            if pending[key].get("expires_at", 0) <= now:
                pending.pop(key, None)
        for item in trace:
            if item.get("status") != "authorization_required":
                continue
            handler_approval_id = (
                str(item.get("approval_id") or "").strip()
                if item.get("approval_source") == "handler" else ""
            )
            error = str(item.get("error") or item.get("message") or "")
            if not handler_approval_id and "approval_required" not in error:
                continue
            tool = str(item.get("tool") or "").strip()
            tool_metadata = metadata.get(tool, {})
            side_effect = str(
                tool_metadata.get("side_effect_level")
                or tool_metadata.get("phase5g_side_effect_level")
                or "unknown"
            ).lower()
            if not tool or (
                not tool_metadata.get("requires_authorization")
                and side_effect in {"read_only", "none", "low", "unknown"}
            ):
                continue
            args = dict(item.get("arguments") or {})
            if handler_approval_id:
                # A handler-owned mutation already minted a Core approval bound
                # to its exact action. Reuse that pending approval and replay
                # the same call with its approval id after the human decision.
                record = approval_record(handler_approval_id)
                record_action = record.get("action") if isinstance(record, dict) else None
                if (not isinstance(record, dict)
                        or record.get("status") != "pending"
                        or float(record.get("expires_at") or 0) <= now
                        or str(record.get("principal_id") or "")
                        != str(principal_context["principal_id"])
                        or not isinstance(record_action, dict)):
                    continue
                approval_tool = str(record.get("tool_name") or "").strip()
                workspace_root = str(record.get("workspace_root") or "").strip()
                if not approval_tool or not workspace_root:
                    continue
                binding = dict(record_action)
                args["approval_id"] = handler_approval_id
                target = str(binding.get("target_path") or item.get("approval_target") or workspace_root)
                pending[handler_approval_id] = {
                    "request_id": request_id,
                    "tool": tool,
                    "approval_tool_name": approval_tool,
                    "arguments": args,
                    "action_binding": binding,
                    "principal_id": str(record.get("principal_id") or ""),
                    "principal_context": dict(principal_context),
                    "workspace_id": str(item.get("workspace_id") or default_workspace_id),
                    "workspace_root": workspace_root,
                    "core_approval_id": handler_approval_id,
                    "expires_at": float(record.get("expires_at") or 0),
                }
                item["approval_id"] = handler_approval_id
                item["approval_target"] = target
                item["approval_expires_at"] = float(record.get("expires_at") or 0)
                continue
            requested_workspace = str(item.get("workspace_id") or default_workspace_id)
            workspace_id = layer8_workspace_for_tool(tool, requested_workspace)
            selection = resolve_workspace_selection(
                settings, explicit_workspace_id=workspace_id,
            )
            workspace_root = str(Path(selection["root_path"]).resolve())
            approval_tool = {
                "mcp_desktop_write_file": "desktop_write_file",
                "mcp_desktop_run_bounded_command": "desktop_run_bounded_command",
            }.get(tool, tool)
            raw_path = (
                args.get("target_path") or args.get("path")
                or args.get("file_path") or args.get("directory")
            )
            target = Path(str(raw_path)).expanduser() if raw_path else Path(workspace_root)
            if not target.is_absolute():
                target = Path(workspace_root) / target
            binding = dict(args)
            binding["target_path"] = str(target)
            issued = issue_approval(
                principal_id=str(principal_context["principal_id"]),
                tool_name=approval_tool,
                workspace_root=workspace_root,
                action=binding,
                ttl_seconds=ttl_seconds,
            )
            approval_id = str(issued["approval_id"])
            pending[approval_id] = {
                "request_id": request_id,
                "tool": tool,
                "approval_tool_name": approval_tool,
                "arguments": args,
                "action_binding": binding,
                "principal_id": str(principal_context["principal_id"]),
                "principal_context": dict(principal_context),
                "workspace_id": selection["workspace_id"],
                "workspace_root": workspace_root,
                "core_approval_id": approval_id,
                "expires_at": float(issued["expires_at"]),
            }
            item["approval_id"] = approval_id
            item["approval_target"] = str(target)
            item["approval_expires_at"] = float(issued["expires_at"])
        while len(pending) > max_pending:
            oldest = min(pending, key=lambda key: pending[key]["expires_at"])
            pending.pop(oldest, None)
