"""Security contracts for the Core-to-NDC proxy identities and routes."""

from __future__ import annotations

import base64

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from modules import ndc_live_proxy as proxy


def _request(host="127.0.0.1", headers=None):
    raw_headers = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in (headers or {}).items()
    ]
    return Request({
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/ndc/live/control",
        "raw_path": b"/api/ndc/live/control",
        "query_string": b"",
        "headers": raw_headers,
        "client": (host, 51000),
        "server": ("127.0.0.1", 8801),
    })


def test_observation_and_operator_credentials_are_separate(tmp_path, monkeypatch):
    niblit_file = tmp_path / "ndc-niblit.token"
    operator_file = tmp_path / "ndc-loopback.token"
    niblit_file.write_text("ndc_niblit_test_secret", encoding="utf-8")
    operator_file.write_text("ndc_operator_test_secret", encoding="utf-8")
    monkeypatch.setattr(proxy, "NIBLIT_TOKEN_FILE", niblit_file)
    monkeypatch.setattr(proxy, "OPERATOR_TOKEN_FILE", operator_file)

    assert proxy._ndc_headers() == {"Authorization": "Bearer ndc_niblit_test_secret"}
    assert proxy._operator_headers() == {"Authorization": "Bearer ndc_operator_test_secret"}
    assert proxy._ndc_headers() != proxy._operator_headers()


def test_proxy_rejects_non_loopback_clients():
    with pytest.raises(HTTPException) as denied:
        proxy._require_local_request(_request(host="192.0.2.20"))
    assert denied.value.status_code == 403


def test_proxy_rejects_cross_site_and_unapproved_origins():
    with pytest.raises(HTTPException) as cross_site:
        proxy._require_local_request(_request(headers={"sec-fetch-site": "cross-site"}))
    assert cross_site.value.status_code == 403

    with pytest.raises(HTTPException) as bad_origin:
        proxy._require_local_request(_request(headers={"origin": "https://attacker.invalid"}))
    assert bad_origin.value.status_code == 403


def test_operator_control_requires_an_approved_ui_origin():
    with pytest.raises(HTTPException) as missing_origin:
        proxy._require_local_request(_request(), operator=True)
    assert missing_origin.value.status_code == 403

    proxy._require_local_request(
        _request(headers={"origin": "http://127.0.0.1:5173"}), operator=True,
    )


def test_guff_frame_fetch_uses_only_niblit_observation_identity(tmp_path, monkeypatch):
    token_file = tmp_path / "ndc-niblit.token"
    token_file.write_text("ndc_niblit_only", encoding="utf-8")
    monkeypatch.setattr(proxy, "NIBLIT_TOKEN_FILE", token_file)
    observed = {}

    class Response:
        content = b"\\xff\\xd8jpeg"

        def raise_for_status(self):
            return None

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, params, headers):
            observed.update(url=url, params=params, headers=headers)
            return Response()

    monkeypatch.setattr(proxy.httpx, "Client", Client)
    payload = proxy.capture_live_frame_payload(monitor=1)

    assert observed["headers"] == {"Authorization": "Bearer ndc_niblit_only"}
    assert observed["url"].endswith("/api/v1/live/frame")
    assert base64.b64decode(payload["base64"]) == b"\\xff\\xd8jpeg"
    assert payload["source"] == "ndc_live_frame"


def test_operator_control_uses_operator_identity_not_niblit(tmp_path, monkeypatch):
    niblit_file = tmp_path / "ndc-niblit.token"
    operator_file = tmp_path / "ndc-loopback.token"
    niblit_file.write_text("ndc_niblit_only", encoding="utf-8")
    operator_file.write_text("ndc_operator_only", encoding="utf-8")
    monkeypatch.setattr(proxy, "NIBLIT_TOKEN_FILE", niblit_file)
    monkeypatch.setattr(proxy, "OPERATOR_TOKEN_FILE", operator_file)
    lease_state = proxy.ControlLeaseState(silence_timeout_s=5.0)
    monkeypatch.setattr(proxy, "CONTROL_LEASE", lease_state)
    observed = {}

    class Response:
        status_code = 200

        def json(self):
            return {"status": "ok"}

    class _StateResponse:
        status_code = 200

        def json(self):
            return {"status": {"permissions": {"level": 2}}}

    class Client:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url, headers):
            return _StateResponse()

        def post(self, url, json, headers):
            observed.update(url=url, body=json, headers=headers)
            return Response()

    monkeypatch.setattr(proxy.httpx, "Client", Client)
    lease_state = proxy.ControlLeaseState(silence_timeout_s=5.0)
    monkeypatch.setattr(proxy, "CONTROL_LEASE", lease_state)
    lease = lease_state.acquire("operator-ui", "stage-session")
    result = proxy.ndc_live_control(
        proxy.DesktopControlBody(
            action="input.click",
            params={"x": 1, "y": 1},
            lease_id=lease["lease_id"],
            holder_id="operator-ui",
            session_label="stage-session",
        ),
        _request(headers={"origin": "http://127.0.0.1:5173"}),
    )

    assert result["status"] == "ok"
    assert result["lease_id"] == lease["lease_id"]
    assert observed["headers"] == {"Authorization": "Bearer ndc_operator_only"}
    assert observed["headers"] != {"Authorization": "Bearer ndc_niblit_only"}


def test_control_lease_single_holder_silence_expiry_and_session_label():
    lease_state = proxy.ControlLeaseState(silence_timeout_s=5.0)
    lease = lease_state.acquire("holder-a", "live-view-1", now=1000.0)
    assert lease["holder_id"] == "holder-a"
    assert lease["session_label"] == "live-view-1"

    with pytest.raises(HTTPException) as conflict:
        lease_state.acquire("holder-b", "live-view-2", now=1002.0)
    assert conflict.value.status_code == 409

    with pytest.raises(HTTPException) as missing_label:
        lease_state.require_holder_for_action(
            "input.click", lease["lease_id"], "holder-a", "", now=1003.0,
        )
    assert missing_label.value.status_code == 400

    # Silence > 5.0s expires lease and allows a new holder to acquire.
    assert lease_state.snapshot(now=1006.1) is None
    next_lease = lease_state.acquire("holder-b", "live-view-2", now=1006.2)
    assert next_lease["holder_id"] == "holder-b"
    assert any(entry["event"] == "lease_expired" for entry in lease_state.audit_entries())


def test_overlay_state_normalization_and_control_gating(monkeypatch):
    normalized = proxy.normalize_overlay_state({
        "active": True,
        "target_type": "window",
        "bounds": {"left": 10, "top": 20, "width": 640, "height": 480},
        "live_endpoints": ["/api/ndc/live/overlay", ""],
    })
    assert normalized["resolved_bounds"] == {"x": 10, "y": 20, "w": 640, "h": 480}
    assert normalized["live_endpoints"] == ["/api/ndc/live/overlay"]

    lease_state = proxy.ControlLeaseState(silence_timeout_s=5.0)
    monkeypatch.setattr(proxy, "CONTROL_LEASE", lease_state)
    with pytest.raises(HTTPException) as unleased:
        proxy.ndc_live_overlay_set(
            proxy.DesktopControlBody(
                action="overlay.set_border",
                params={"active": True},
                session_label="stage-session",
            ),
            _request(headers={"origin": "http://127.0.0.1:5173"}),
        )
    assert unleased.value.status_code == 423
