"""Contract tests for the Core-to-NDC live proxy.

The desktop app owns overlay state and pixels. The proxy carries the app's
values unchanged and fills no defaults.
"""

from __future__ import annotations

import httpx

from modules import ndc_live_proxy as proxy


def test_live_endpoints_dict_is_carried_unchanged():
    state = proxy.normalize_overlay_state({
        "active": True,
        "mode": "border_outline",
        "target_type": "monitor",
        "monitor": 0,
        "thickness_px": 4,
        "color_hex": "#22d3ee",
        "live_endpoints": {"frame": "/api/v1/live/frame", "stream": "/api/v1/live/stream"},
    })

    assert state["live_endpoints"] == {
        "frame": "/api/v1/live/frame",
        "stream": "/api/v1/live/stream",
    }
    assert state["mode"] == "border_outline"
    assert state["target_type"] == "monitor"
    assert state["thickness_px"] == 4


def test_missing_fields_stay_none_and_are_never_defaulted():
    state = proxy.normalize_overlay_state({"active": False})

    assert state["active"] is False
    assert state["mode"] is None
    assert state["target_type"] is None
    assert state["thickness_px"] is None
    assert state["color_hex"] is None
    assert state["live_endpoints"] is None
    assert state["resolved_bounds"] is None


def test_unset_rect_is_none_not_a_zero_rect():
    assert proxy._normalize_rect(None) is None
    assert proxy._normalize_rect({}) is None

    state = proxy.normalize_overlay_state({"active": True, "bounds": None})
    assert state["bounds"] is None
    assert state["resolved_bounds"] is None


def test_rect_keys_are_converted_and_bounds_are_kept():
    state = proxy.normalize_overlay_state({
        "active": True,
        "bounds": {"left": 1920, "top": 0, "width": 1280, "height": 720},
        "resolved_bounds": {"left": 1920, "top": 0, "width": 1280, "height": 720},
    })

    assert state["bounds"] == {"x": 1920, "y": 0, "w": 1280, "h": 720}
    assert state["resolved_bounds"] == {"x": 1920, "y": 0, "w": 1280, "h": 720}


def test_ndc_refusal_is_passed_through_with_its_code():
    response = httpx.Response(
        409,
        json={
            "error": {
                "code": "foreground_mismatch",
                "message": "Refused 'input.click': window 153 is not foreground.",
                "detail": {"expect_hwnd": 153, "foreground_hwnd": 4660},
            },
            "request_id": "req-1",
        },
    )

    refusal = proxy._ndc_refusal(response, "input.click")
    body = refusal.body.decode("utf-8")

    assert refusal.status_code == 409
    assert '"code":"foreground_mismatch"' in body.replace(" ", "")
    assert '"ok":false' in body.replace(" ", "")
    assert '"request_id":"req-1"' in body.replace(" ", "")


def test_mobile_gateway_carries_no_stop_action():
    # The mobile gateway no longer keeps its own desktop allowlist. Every live
    # request goes to Core, which holds the phone client's allowlist.
    from modules import mobile_runtime_service as mobile

    assert not hasattr(mobile, "ALLOWED_DESKTOP_ACTIONS")
    assert "security.emergency_stop" not in proxy.PHONE_ALLOWED_DESKTOP_ACTIONS
