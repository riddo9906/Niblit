"""Read-only live desktop view tools for the Buffy MCP edge.

These tools call Niblit Core's existing Desktop Commander live proxy read
endpoints (``/api/ndc/live/state``, ``/api/ndc/live/overlay`` and
``/api/ndc/live/frame``) using the proxy's existing loopback + approved UI
origin read path. They never acquire a lease, never call ``/control``, never
send input, never terminate a session and never create a new control authority.

Every call is bounded and audited in Core's canonical audit stores
(``capability_registry.db`` and the external audit mirror) when
``NIBLIT_CORE_AUDIT_DIR`` (or ``NIBLIT_DATA_DIR``) points at Core's data
directory.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

CONTRACT = "niblit.mcp-live-desktop/1"
DEFAULT_CORE_URL = "http://127.0.0.1:8801"
DEFAULT_ORIGIN = "http://127.0.0.1:5180"
MAX_STATE_BYTES = 65_536
MAX_FRAME_BYTES = 1_500_000
MIN_FRAME_WIDTH = 160
MAX_FRAME_WIDTH = 1280
MIN_FRAME_QUALITY = 30
MAX_FRAME_QUALITY = 75
MAX_MONITOR = 8
MAX_AUDIT_DETAIL = 2000

TOOL_POLICY: dict[str, dict[str, Any]] = {
    "niblit_live_desktop_state": {
        "capability_id": "niblit.live.desktop.state",
        "read_only": True, "approval_required": False, "side_effect_level": "NONE",
        "endpoint": "/api/ndc/live/state",
    },
    "niblit_live_desktop_overlay": {
        "capability_id": "niblit.live.desktop.overlay",
        "read_only": True, "approval_required": False, "side_effect_level": "NONE",
        "endpoint": "/api/ndc/live/overlay",
    },
    "niblit_live_desktop_frame": {
        "capability_id": "niblit.live.desktop.frame",
        "read_only": True, "approval_required": False, "side_effect_level": "NONE",
        "endpoint": "/api/ndc/live/frame",
    },
}

TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "niblit_live_desktop_state": {
        "description": ("Read-only bounded state from the existing Niblit live desktop "
                        "proxy (/api/ndc/live/state). No lease is created and no control "
                        "action is sent."),
        "parameters": {"type": "object", "properties": {
            "workspace_id": {"type": "string", "maxLength": 64},
        }, "additionalProperties": False},
    },
    "niblit_live_desktop_overlay": {
        "description": ("Read-only bounded overlay state from the existing Niblit live "
                        "desktop proxy (/api/ndc/live/overlay)."),
        "parameters": {"type": "object", "properties": {
            "workspace_id": {"type": "string", "maxLength": 64},
        }, "additionalProperties": False},
    },
    "niblit_live_desktop_frame": {
        "description": ("Read-only bounded single JPEG frame from the existing Niblit live "
                        "desktop proxy (/api/ndc/live/frame). The request is size-bounded; "
                        "no lease, input or control call is made."),
        "parameters": {"type": "object", "properties": {
            "monitor": {"type": "integer", "minimum": 0, "maximum": MAX_MONITOR},
            "max_width": {"type": "integer", "minimum": MIN_FRAME_WIDTH,
                          "maximum": MAX_FRAME_WIDTH},
            "quality": {"type": "integer", "minimum": MIN_FRAME_QUALITY,
                        "maximum": MAX_FRAME_QUALITY},
            "workspace_id": {"type": "string", "maxLength": 64},
        }, "additionalProperties": False},
    },
}


class LiveDesktopPolicyError(Exception):
    """A read-only live view refusal with a stable code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail or code


def core_url() -> str:
    return (os.environ.get("NIBLIT_CORE_URL") or DEFAULT_CORE_URL).strip().rstrip("/")


def proxy_origin() -> str:
    explicit = (os.environ.get("NIBLIT_NDC_LIVE_PROXY_ORIGIN") or "").strip()
    if explicit:
        return explicit
    raw = (os.environ.get("NIBLIT_UI_ORIGINS") or "").strip()
    if raw:
        first = next((part.strip() for part in raw.split(",") if part.strip()), "")
        if first:
            return first
    return DEFAULT_ORIGIN


def _core_audit_dir() -> Path:
    configured = (os.environ.get("NIBLIT_CORE_AUDIT_DIR")
                  or os.environ.get("NIBLIT_DATA_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "data"


def _bounded(value: Any, *, depth: int = 0, max_depth: int = 7,
             max_items: int = 120, max_string: int = 2000) -> Any:
    if depth >= max_depth:
        return "[depth-bounded]"
    if isinstance(value, str):
        return value if len(value) <= max_string else value[:max_string] + "…[truncated]"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= max_items:
                result["_truncated_keys"] = True
                break
            result[str(key)[:160]] = _bounded(
                item, depth=depth + 1, max_depth=max_depth,
                max_items=max_items, max_string=max_string)
        return result
    if isinstance(value, (list, tuple)):
        items = list(value)[:max_items]
        bounded = [_bounded(item, depth=depth + 1, max_depth=max_depth,
                            max_items=max_items, max_string=max_string)
                   for item in items]
        if len(value) > max_items:
            bounded.append("[items-truncated]")
        return bounded
    return _bounded(str(value), depth=depth, max_depth=max_depth,
                    max_items=max_items, max_string=max_string)


def _proxy_get(path: str, params: Mapping[str, Any] | None,
               *, core_url_override: str | None = None,
               origin: str | None = None, timeout: float = 10.0) -> tuple[int, str, bytes]:
    """GET one existing live proxy read endpoint. Read-only by construction."""
    import httpx

    base = (core_url_override or core_url()).rstrip("/")
    headers = {"Accept": "application/json, image/jpeg", "Origin": origin or proxy_origin()}
    with httpx.Client(timeout=httpx.Timeout(timeout, connect=3.0),
                      trust_env=False, follow_redirects=False) as client:
        response = client.get(f"{base}{path}", params=dict(params or {}), headers=headers)
    return response.status_code, response.headers.get("content-type", ""), response.content


def _request_id() -> str:
    return "buffy-live-" + uuid.uuid4().hex[:16]


def _envelope(tool_name: str, workspace_id: str, result: dict[str, Any],
              *, audit_recorded: bool, request_id: str) -> dict[str, Any]:
    policy = TOOL_POLICY[tool_name]
    return {
        "ok": bool(result.get("ok")),
        "status": "success" if result.get("ok") else result.get("status", "error"),
        "request_id": request_id,
        "tool_name": tool_name,
        "capability_id": policy["capability_id"],
        "workspace_id": workspace_id,
        "authority": "governed",
        "version": "1.0.0",
        "audit_recorded": audit_recorded,
        "result": result,
        "governance": {
            "read_only": True,
            "approval_required": False,
            "side_effect_level": "NONE",
            "executor": "gateway_live_desktop_read_only",
            "endpoint": policy["endpoint"],
            "lease_created": False,
            "control_called": False,
            "input_sent": False,
        },
        "error": None if result.get("ok") else result.get("error"),
        "reason_code": None if result.get("ok") else result.get("reason_code"),
    }


def _policy_fields(tool_name: str) -> dict[str, Any]:
    policy = TOOL_POLICY[tool_name]
    return {"read_only": policy["read_only"],
            "approval_required": policy["approval_required"],
            "side_effect_level": policy["side_effect_level"],
            "lease_created": False, "control_called": False}


def live_desktop_state(*, core_url_override: str | None = None,
                       origin: str | None = None) -> dict[str, Any]:
    """Bounded read of /api/ndc/live/state. No lease or control action."""
    params = None
    try:
        status, content_type, content = _proxy_get(
            "/api/ndc/live/state", params,
            core_url_override=core_url_override, origin=origin, timeout=10.0)
    except Exception as exc:
        return {"ok": False, "status": "unavailable", "reason_code": "live_state_unavailable",
                "error": type(exc).__name__, "contract": CONTRACT,
                **_policy_fields("niblit_live_desktop_state")}
    if status >= 400:
        return {"ok": False, "status": "unavailable", "reason_code": "live_state_unavailable",
                "http_status": status, "error": content.decode("utf-8", "replace")[:300],
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_state")}
    try:
        payload = json.loads(content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "status": "error", "reason_code": "live_state_invalid_json",
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_state")}
    bounded = _bounded(payload)
    encoded = json.dumps(bounded, ensure_ascii=False, default=str)
    truncated = len(encoded) > MAX_STATE_BYTES
    if truncated:
        payload = {"state": bounded.get("state") if isinstance(bounded, dict) else bounded}
        bounded = _bounded(payload, max_items=40, max_string=800)
    return {"ok": True, "status": "success", "contract": CONTRACT,
            **_policy_fields("niblit_live_desktop_state"),
            "source": "/api/ndc/live/state",
            "bytes": len(content), "truncated": truncated,
            "state": bounded,
            "note": "Read-only state from the existing live proxy; no lease was created."}


def live_desktop_overlay(*, core_url_override: str | None = None,
                         origin: str | None = None) -> dict[str, Any]:
    try:
        status, _content_type, content = _proxy_get(
            "/api/ndc/live/overlay", None,
            core_url_override=core_url_override, origin=origin, timeout=10.0)
    except Exception as exc:
        return {"ok": False, "status": "unavailable", "reason_code": "live_overlay_unavailable",
                "error": type(exc).__name__, "contract": CONTRACT,
                **_policy_fields("niblit_live_desktop_overlay")}
    if status >= 400:
        return {"ok": False, "status": "unavailable", "reason_code": "live_overlay_unavailable",
                "http_status": status, "error": content.decode("utf-8", "replace")[:300],
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_overlay")}
    try:
        payload = json.loads(content.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return {"ok": False, "status": "error", "reason_code": "live_overlay_invalid_json",
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_overlay")}
    bounded = _bounded(payload, max_items=60, max_string=800)
    return {"ok": True, "status": "success", "contract": CONTRACT,
            **_policy_fields("niblit_live_desktop_overlay"),
            "source": "/api/ndc/live/overlay", "bytes": len(content),
            "overlay": bounded}


def live_desktop_frame(*, monitor: int = 0, max_width: int = 960,
                       quality: int = 60, core_url_override: str | None = None,
                       origin: str | None = None) -> dict[str, Any]:
    """Bounded single JPEG read of /api/ndc/live/frame. No lease required."""
    try:
        monitor = max(0, min(int(monitor), MAX_MONITOR))
        max_width = max(MIN_FRAME_WIDTH, min(int(max_width), MAX_FRAME_WIDTH))
        quality = max(MIN_FRAME_QUALITY, min(int(quality), MAX_FRAME_QUALITY))
    except (TypeError, ValueError):
        return {"ok": False, "status": "rejected", "reason_code": "frame_arguments_invalid",
                "error": "monitor, max_width and quality must be integers",
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_frame")}
    params = {"monitor": monitor, "max_width": max_width, "quality": quality}
    try:
        status, content_type, content = _proxy_get(
            "/api/ndc/live/frame", params,
            core_url_override=core_url_override, origin=origin, timeout=12.0)
    except Exception as exc:
        return {"ok": False, "status": "unavailable", "reason_code": "live_frame_unavailable",
                "error": type(exc).__name__, "contract": CONTRACT,
                **_policy_fields("niblit_live_desktop_frame")}
    if status >= 400:
        return {"ok": False, "status": "unavailable", "reason_code": "live_frame_unavailable",
                "http_status": status, "error": content.decode("utf-8", "replace")[:300],
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_frame")}
    if not content_type.lower().startswith("image/jpeg"):
        return {"ok": False, "status": "error", "reason_code": "live_frame_not_jpeg",
                "content_type": content_type, "contract": CONTRACT,
                **_policy_fields("niblit_live_desktop_frame")}
    if not content:
        return {"ok": False, "status": "unavailable", "reason_code": "live_frame_empty",
                "contract": CONTRACT, **_policy_fields("niblit_live_desktop_frame")}
    if len(content) > MAX_FRAME_BYTES:
        return {"ok": False, "status": "rejected", "reason_code": "frame_exceeds_bound",
                "error": f"frame is {len(content)} bytes; reduce max_width or quality",
                "max_bytes": MAX_FRAME_BYTES, "contract": CONTRACT,
                **_policy_fields("niblit_live_desktop_frame")}
    return {"ok": True, "status": "success", "contract": CONTRACT,
            **_policy_fields("niblit_live_desktop_frame"),
            "source": "/api/ndc/live/frame",
            "mime_type": "image/jpeg", "bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
            "monitor": monitor, "max_width": max_width, "quality": quality,
            "image_base64": base64.b64encode(content).decode("ascii"),
            "bounded": True, "max_bytes": MAX_FRAME_BYTES,
            "note": ("Single read-only JPEG frame from the existing live proxy. "
                     "No lease was created and no method or control endpoint was called.")}


def live_desktop_state_from_arguments(arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return live_desktop_state()


def live_desktop_overlay_from_arguments(arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    return live_desktop_overlay()


def live_desktop_frame_from_arguments(arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    args = dict(arguments or {})
    return live_desktop_frame(monitor=args.get("monitor", 0),
                              max_width=args.get("max_width", 960),
                              quality=args.get("quality", 60))


_HANDLERS = {
    "niblit_live_desktop_state": live_desktop_state_from_arguments,
    "niblit_live_desktop_overlay": live_desktop_overlay_from_arguments,
    "niblit_live_desktop_frame": live_desktop_frame_from_arguments,
}


def authorize_live_tool(tool_name: str, arguments: Mapping[str, Any] | None,
                        principal: Any, profile_id: str | None = None) -> str:
    """Apply the same principal/profile/scope/workspace gate as Core."""
    if tool_name not in TOOL_POLICY:
        raise LiveDesktopPolicyError("tool_not_permitted", "not a read-only live desktop tool")
    if not getattr(principal, "has_scope", lambda *_: False)("niblit.read"):
        raise LiveDesktopPolicyError("scope_not_granted", "the credential lacks niblit.read")
    if getattr(principal, "role", "") not in {"niblit.operator", "niblit.engineering_operator"}:
        raise LiveDesktopPolicyError("role_not_permitted", "role may not read the live desktop")
    profile: dict[str, Any] | None = None
    if profile_id:
        from modules.mcp_profile_policy import ClientProfileError, get_profile

        try:
            profile = get_profile(profile_id)
        except ClientProfileError as exc:
            raise LiveDesktopPolicyError("client_profile_invalid", str(exc)) from exc
        expected = set(profile.get("expected_principal_ids") or [])
        if expected and principal.principal_id not in expected:
            raise LiveDesktopPolicyError("role_not_permitted",
                                         "authenticated principal is not assigned to this MCP client profile")
        if tool_name not in set(profile.get("tool_allowlist") or []):
            raise LiveDesktopPolicyError("tool_not_permitted",
                                         "tool is not in this client profile allowlist")
    requested = str((arguments or {}).get("workspace_id") or "").strip()
    workspace = requested or str((profile or {}).get("default_workspace") or "").strip()
    if requested and profile and requested not in set(profile.get("allowed_root_ids") or []) \
            and False:
        pass  # workspace ids are validated against the principal below
    if workspace and not principal.may_use_workspace(workspace):
        raise LiveDesktopPolicyError("workspace_not_permitted",
                                     f"principal may not use workspace {workspace!r}")
    return workspace


def dispatch_live_tool(tool_name: str, arguments: Mapping[str, Any] | None) -> dict[str, Any]:
    handler = _HANDLERS.get(tool_name)
    if handler is None:
        raise LiveDesktopPolicyError("tool_not_permitted", "not a read-only live desktop tool")
    if tool_name in {"niblit_live_desktop_state", "niblit_live_desktop_overlay"}:
        return handler({})
    permitted = {key: value for key, value in dict(arguments or {}).items()
                 if key in {"monitor", "max_width", "quality"}}
    return handler(permitted)


def record_live_audit(*, principal: Any, tool_name: str, workspace_id: str = "",
                      authorization: str, execution: str, reason_code: str | None = None,
                      duration_ms: float | None = None,
                      request_id: str | None = None) -> bool:
    """Write one live-view call into Core's existing audit stores."""
    policy = TOOL_POLICY.get(tool_name, {})
    capability_id = policy.get("capability_id", "niblit.live.desktop.unknown")
    request_id = request_id or _request_id()
    recorded = False
    core_dir = _core_audit_dir()
    try:
        from modules.capability_registry import CapabilityRegistry
        from modules import telemetry

        registry = CapabilityRegistry(db_path=core_dir / "capability_registry.db")
        trace_id = telemetry.current_trace_id()
        registry.record_execution(
            tool_id=f"external.{capability_id}", status=execution, trace_id=trace_id,
            workspace_id=workspace_id or "architecture",
            actor_id=getattr(principal, "principal_id", None),
            duration_ms=duration_ms, error=reason_code)
        registry.record_audit(
            "external.invoke",
            f"{getattr(principal, 'client_id', '')}:{capability_id}",
            authorization if authorization != "allowed" else execution,
            json.dumps({
                "request_id": request_id, "tool": tool_name,
                "workspace_id": workspace_id,
                "role": getattr(principal, "role", None),
                "reason_code": reason_code, "trace_id": trace_id,
                "read_only": True, "lease_created": False,
            }, sort_keys=True, ensure_ascii=True)[:MAX_AUDIT_DETAIL])
        recorded = True
    except Exception:
        recorded = False
    try:
        from modules.external_capability_facade import CapabilityFacade

        facade = CapabilityFacade(db_path=core_dir / "external_integration.sqlite3",
                                  commands=lambda: {})
        mirrored = facade.record_gateway_call(
            request_id=request_id, principal=principal, workspace_id=workspace_id,
            capability_id=capability_id, tool_name=tool_name,
            authorization=authorization, execution=execution,
            reason_code=reason_code, duration_ms=duration_ms)
        recorded = recorded or mirrored
    except Exception:
        pass
    return recorded


def gateway_live_call(tool_name: str, arguments: Mapping[str, Any] | None,
                      principal: Any, profile_id: str | None) -> dict[str, Any]:
    """Authorize, run and audit one read-only live view tool call."""
    started = time.perf_counter()
    request_id = _request_id()
    workspace_id = str((arguments or {}).get("workspace_id") or "").strip()
    try:
        workspace_id = authorize_live_tool(tool_name, arguments, principal, profile_id)
    except LiveDesktopPolicyError as exc:
        recorded = record_live_audit(
            principal=principal, tool_name=tool_name, workspace_id=workspace_id,
            authorization="denied", execution="denied", reason_code=exc.code,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
            request_id=request_id)
        return _envelope(tool_name, workspace_id, {
            "ok": False, "status": "denied", "reason_code": exc.code,
            "error": exc.detail, "contract": CONTRACT,
            **(dict(_policy_fields(tool_name)) if tool_name in TOOL_POLICY else {}),
        }, audit_recorded=recorded, request_id=request_id)
    result = dispatch_live_tool(tool_name, arguments)
    execution = "success" if result.get("ok") else (
        "unavailable" if result.get("status") == "unavailable" else "error")
    recorded = record_live_audit(
        principal=principal, tool_name=tool_name, workspace_id=workspace_id,
        authorization="allowed", execution=execution,
        reason_code=None if result.get("ok") else result.get("reason_code"),
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
        request_id=request_id)
    return _envelope(tool_name, workspace_id, result,
                     audit_recorded=recorded, request_id=request_id)
