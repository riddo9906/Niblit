"""Phase 7: the phone is its own client of Core, on the same terms as the UI.

It reads at observe level. It needs the one control lease for input. It shares
the one live view slot. Its sessions are named as phone sessions.
"""

from __future__ import annotations

import types

import pytest
from fastapi import HTTPException

from modules import ndc_live_proxy as proxy

PHONE_TOKEN = "phone-token-for-tests-only-0123456789"


@pytest.fixture()
def phone_token(monkeypatch, tmp_path):
    token_file = tmp_path / "dc-phone.token"
    token_file.write_text(PHONE_TOKEN, encoding="utf-8")
    monkeypatch.setattr(proxy, "PHONE_TOKEN_FILE", token_file)
    return token_file


@pytest.fixture()
def quiet_app(monkeypatch):
    """Keep the lease bookkeeping off the real desktop app."""
    calls: list[tuple[str, object]] = []

    def fake_level() -> int:
        return 0

    def fake_set_level(level: int, reason: str) -> bool:
        calls.append(("set_level", level))
        return True

    def fake_release():
        calls.append(("release", None))
        return {"released": [], "still_held": {"keys": [], "buttons": []}, "ok": True}, None

    monkeypatch.setattr(proxy, "_ndc_permission_level", fake_level)
    monkeypatch.setattr(proxy, "_ndc_set_level", fake_set_level)
    monkeypatch.setattr(proxy, "_release_held_input", fake_release)
    return calls


def _request(headers: dict | None = None, host: str = "127.0.0.1"):
    return types.SimpleNamespace(
        headers=headers or {},
        client=types.SimpleNamespace(host=host),
    )


def test_the_phone_is_its_own_client_with_its_own_token(phone_token):
    identity = proxy._require_local_request(
        _request({"authorization": f"Bearer {PHONE_TOKEN}"})
    )
    assert identity == proxy.PHONE_CLIENT_ID
    assert proxy.PHONE_CLIENT_ID != proxy.DESKTOP_CLIENT_ID


def test_a_wrong_phone_token_is_refused(phone_token):
    with pytest.raises(HTTPException) as refused:
        proxy._require_local_request(_request({"authorization": "Bearer not-the-token"}))

    assert refused.value.status_code == 401
    assert refused.value.detail["code"] == "client_token_invalid"


def test_the_phone_allowlist_carries_no_authority_change_and_no_stop(phone_token):
    assert "security.set_level" not in proxy.PHONE_ALLOWED_DESKTOP_ACTIONS
    assert "security.emergency_stop" not in proxy.PHONE_ALLOWED_DESKTOP_ACTIONS
    assert "security.clear_emergency" not in proxy.PHONE_ALLOWED_DESKTOP_ACTIONS
    assert "input.click" in proxy.PHONE_ALLOWED_DESKTOP_ACTIONS


def test_a_second_viewer_is_told_who_holds_the_view():
    slots = proxy.LiveViewSlots()
    first = slots.claim(proxy.DESKTOP_CLIENT_ID, "ui-a", "label-a")

    assert first is not None
    assert slots.claim(proxy.PHONE_CLIENT_ID, "phone-a", "phone-label") is None
    owner = slots.snapshot()
    assert owner["client"] == proxy.DESKTOP_CLIENT_ID
    assert owner["holder_id"] == "ui-a"

    slots.release(first["view_id"])
    assert slots.claim(proxy.PHONE_CLIENT_ID, "phone-a", "phone-label") is not None


def test_same_viewer_reconnect_replaces_its_view_without_opening_a_second_slot():
    slots = proxy.LiveViewSlots()
    first = slots.claim(proxy.DESKTOP_CLIENT_ID, "ui-a", "label-a")
    # Changing monitor or FPS reconnects as the same holder: it replaces its
    # own view, and the old stream ending must not free the new view.
    second = slots.claim(proxy.DESKTOP_CLIENT_ID, "ui-a", "label-a")
    assert second is not None
    assert second["view_id"] != first["view_id"]

    slots.release(first["view_id"])
    assert slots.snapshot()["view_id"] == second["view_id"]
    # A different viewer is still refused while the replacement holds it.
    assert slots.claim(proxy.PHONE_CLIENT_ID, "phone-a", "phone-label") is None

    slots.release(second["view_id"])
    assert slots.snapshot() is None
    assert slots.claim(proxy.PHONE_CLIENT_ID, "phone-a", "phone-label") is not None


def test_a_phone_session_row_names_the_phone_and_restores_the_level(monkeypatch, quiet_app):
    log = proxy.LiveSessionLog()
    monkeypatch.setattr(proxy, "LIVE_SESSIONS", log)
    lease = proxy.ControlLeaseState()

    held = lease.acquire("phone-a", "phone-label", client=proxy.PHONE_CLIENT_ID, now=1000.0)
    assert held["client"] == proxy.PHONE_CLIENT_ID
    assert held["ndc_level_before"] == 0
    assert held["ndc_level_raised"] is True
    assert ("set_level", 2) in quiet_app

    ended = lease.release(held["lease_id"], reason="disconnect", now=1001.0)

    assert ended["ndc_level_restored"] is True
    assert quiet_app[-1] == ("set_level", 0)
    row = log.rows(1)[0]
    assert row["client"] == proxy.PHONE_CLIENT_ID
    assert row["holder_id"] == "phone-a"
    assert row["ended_reason"] == "disconnect"


def test_input_needs_the_lease_for_the_phone_too(monkeypatch, quiet_app):
    monkeypatch.setattr(proxy, "LIVE_SESSIONS", proxy.LiveSessionLog())
    lease = proxy.ControlLeaseState()
    held = lease.acquire("phone-a", "phone-label", client=proxy.PHONE_CLIENT_ID, now=1000.0)
    lease.release(held["lease_id"], reason="disconnect", now=1001.0)

    with pytest.raises(HTTPException) as refused:
        lease.require_holder_for_action("input.click", held["lease_id"], "phone-a", "phone-label")

    assert refused.value.status_code == 423
    assert refused.value.detail["code"] == "lease_required"


def test_reading_needs_no_lease_for_the_phone(monkeypatch, quiet_app):
    lease = proxy.ControlLeaseState()
    assert lease.require_holder_for_action("overlay.state", None, None, None) is None
    assert lease.require_holder_for_action("display.capture", None, None, None) is None
