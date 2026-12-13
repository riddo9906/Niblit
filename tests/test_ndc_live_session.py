"""Phase 6: a live session ends in exactly three ways, and never holds a key.

The lease is the only thing that lets input reach the desktop. Every ending goes
through one place, and that place lets go of held input before the lease stops
existing.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException

from modules import ndc_live_proxy as proxy


@pytest.fixture()
def sessions(monkeypatch):
    log = proxy.LiveSessionLog()
    monkeypatch.setattr(proxy, "LIVE_SESSIONS", log)
    return log


@pytest.fixture()
def released(monkeypatch):
    calls: list[str] = []

    def fake_release():
        calls.append("release")
        return {"released": ["key:a"], "still_held": {"keys": [], "buttons": []}, "ok": True}, None

    monkeypatch.setattr(proxy, "_release_held_input", fake_release)
    # These tests exercise the lease, not the machine. Without these two the
    # suite would move the real desktop app's permission level.
    monkeypatch.setattr(proxy, "_ndc_permission_level", lambda: 0)
    monkeypatch.setattr(proxy, "_ndc_set_level", lambda level, reason: True)
    return calls


def test_a_second_holder_is_refused(sessions, released):
    lease = proxy.ControlLeaseState()

    first = lease.acquire("ui-a", "label-a", now=1000.0)

    with pytest.raises(HTTPException) as refused:
        lease.acquire("ui-b", "label-b", now=1000.5)

    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "lease_conflict"
    # The first holder still owns it.
    assert lease.snapshot(now=1001.0)["lease_id"] == first["lease_id"]


def test_expiry_releases_held_keys_before_the_lease_ends(sessions, released):
    lease = proxy.ControlLeaseState()
    lease.acquire("ui-a", "label-a", now=1000.0)

    assert lease.snapshot(now=1005.0) is not None      # 5 s is the limit, not past it
    assert released == []

    assert lease.snapshot(now=1005.1) is None          # silence past 5 s ends it
    assert released == ["release"]

    row = sessions.rows(1)[0]
    assert row["ended_reason"] == "lease_expiry"
    assert row["released_input"]["released"] == ["key:a"]
    assert row["ended_at"] == 1005.1


def test_a_released_lease_refuses_the_next_input(sessions, released):
    lease = proxy.ControlLeaseState()
    held = lease.acquire("ui-a", "label-a", now=1000.0)

    result = lease.release(held["lease_id"], reason="disconnect", now=1001.0)
    assert result["released"] is True
    assert released == ["release"]

    with pytest.raises(HTTPException) as refused:
        lease.require_holder_for_action("input.click", held["lease_id"], "ui-a", "label-a")

    assert refused.value.status_code == 423
    assert refused.value.detail["code"] == "lease_required"
    assert sessions.rows(1)[0]["ended_reason"] == "disconnect"


def test_a_session_row_records_the_three_end_reasons(sessions, released):
    lease = proxy.ControlLeaseState()

    expired = lease.acquire("ui-a", "label-a", now=1000.0)
    lease.snapshot(now=1006.0)

    dropped = lease.acquire("ui-b", "label-b", now=2000.0)
    lease.release(dropped["lease_id"], reason="disconnect", now=2001.0)

    governed = lease.acquire("ui-c", "label-c", now=3000.0)
    lease.terminate(note="operator ended the session", now=3001.0)

    rows = sessions.rows(10)
    assert [row["lease_id"] for row in rows] == [
        expired["lease_id"], dropped["lease_id"], governed["lease_id"],
    ]
    assert [row["ended_reason"] for row in rows] == [
        "lease_expiry", "disconnect", "governed_termination",
    ]
    assert all(row["ended_at"] is not None for row in rows)
    assert rows[2]["ended_note"] == "operator ended the session"
    assert set(proxy.END_REASONS) == {"lease_expiry", "disconnect", "governed_termination"}


def test_an_unknown_end_reason_is_refused(sessions, released):
    lease = proxy.ControlLeaseState()
    held = lease.acquire("ui-a", "label-a", now=1000.0)

    with pytest.raises(HTTPException) as refused:
        lease.release(held["lease_id"], reason="emergency_stop", now=1001.0)

    assert refused.value.status_code == 400
    assert refused.value.detail["code"] == "unknown_end_reason"
    assert lease.snapshot(now=1001.0) is not None


def test_reading_the_view_needs_no_lease(sessions, released):
    lease = proxy.ControlLeaseState()

    # No lease is held, and a read is still not something to refuse.
    assert lease.require_holder_for_action("overlay.state", None, None, None) is None
    assert lease.require_holder_for_action("display.capture", None, None, None) is None


def test_a_429_and_its_retry_hint_are_passed_through_untouched():
    upstream = httpx.Response(
        429,
        headers={"Retry-After": "15"},
        json={"error": {"code": "too_many_requests",
                        "message": "A live stream is already running.",
                        "detail": {"retry_after_seconds": 15}},
              "request_id": "req-9"},
    )

    passed = proxy._passthrough_refusal(upstream, upstream.read())
    body = passed.body.decode("utf-8").replace(" ", "")

    assert passed.status_code == 429
    assert passed.headers["Retry-After"] == "15"
    assert '"code":"too_many_requests"' in body
    assert '"ok":false' in body
    assert '"request_id":"req-9"' in body
