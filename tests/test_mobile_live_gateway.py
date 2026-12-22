"""Phase 7: the mobile gateway carries the phone to Core, not to the app.

The old path called the desktop app directly with the operator token. Every live
route now goes to Core with the phone client's own token, and Core's status and
Retry-After are kept.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from modules import mobile_runtime_service as mobile

PHONE_TOKEN = "phone-token-for-tests-only-0123456789"


def _gateway(monkeypatch, tmp_path, request_handler):
    token_file = tmp_path / "dc-phone.token"
    token_file.write_text(PHONE_TOKEN, encoding="utf-8")
    monkeypatch.setattr(mobile, "PHONE_TOKEN_FILE", token_file)
    monkeypatch.setattr(mobile, "authorized", lambda *args, **kwargs: {
        "name": "owner", "role": "owner",
    })
    monkeypatch.setenv("NIBLIT_API_PORT", "8801")

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def request(self, method, url, **kwargs):
            return request_handler(method, url, kwargs)

        def get(self, url, params=None, headers=None):
            return request_handler("GET", url, {"params": params, "headers": headers})

        def build_request(self, *args, **kwargs):
            return {"args": args, "kwargs": kwargs}

        async def send(self, request, stream=True):
            return request_handler("GET", request["args"][1], request["kwargs"])

        def close(self):
            return None

        async def aclose(self):
            return None

    monkeypatch.setattr(mobile.httpx, "Client", FakeClient)
    monkeypatch.setattr(mobile.httpx, "AsyncClient", FakeClient)
    return TestClient(mobile.app, client=("127.0.0.1", 51000))


class _JsonResponse:
    def __init__(self, status_code: int, payload: bytes, retry_after: str | None = None):
        self.status_code = status_code
        self.content = payload
        self.headers = {"content-type": "application/json"}
        if retry_after:
            self.headers["retry-after"] = retry_after

    def json(self):
        import json

        return json.loads(self.content)

    def read(self):
        return self.content

    async def aread(self):
        return self.content

    def close(self):
        return None

    async def aclose(self):
        return None


def test_desktop_control_is_forwarded_to_core_with_the_phone_token(monkeypatch, tmp_path):
    seen: dict = {}

    def handler(method, url, kwargs):
        seen.update(method=method, url=url, body=kwargs.get("json"), headers=kwargs.get("headers"))
        return _JsonResponse(200, b'{"ok": true, "verified": true}')

    client = _gateway(monkeypatch, tmp_path, handler)
    response = client.post("/mobile/desktop/control", json={
        "action": "input.click", "params": {"x": 10, "y": 20},
        "lease_id": "lease_abc123", "holder_id": "phone-a", "session_label": "phone",
    })

    assert response.status_code == 200
    assert seen["method"] == "POST"
    assert seen["url"].startswith("http://127.0.0.1:8801/api/ndc/live/")
    assert seen["url"].endswith("/control")
    assert seen["headers"]["Authorization"] == f"Bearer {PHONE_TOKEN}"
    assert seen["body"]["lease_id"] == "lease_abc123"
    assert seen["body"]["holder_id"] == "phone-a"


def test_a_busy_view_keeps_its_429_and_retry_after_on_the_phone(monkeypatch, tmp_path):
    def handler(method, url, kwargs):
        return _JsonResponse(
            429,
            b'{"ok": false, "code": "live_view_busy", "detail": {"held_by": "desktop-ui"}}',
            retry_after="15",
        )

    client = _gateway(monkeypatch, tmp_path, handler)
    response = client.get("/mobile/desktop/live/stream?fps=4")

    assert response.status_code == 429
    assert response.headers["retry-after"] == "15"
    assert response.json()["code"] == "live_view_busy"
    assert response.json()["detail"]["held_by"] == "desktop-ui"


def test_phone_live_stream_asks_core_for_sixty_fps_and_steers_with_lease_fields(monkeypatch, tmp_path):
    seen: dict = {}

    def handler(method, url, kwargs):
        seen.update(url=url, params=kwargs.get("params"))
        return _JsonResponse(429, b'{"ok": false, "code": "live_view_busy"}')

    client = _gateway(monkeypatch, tmp_path, handler)
    response = client.get("/mobile/desktop/live/stream?holder_id=phone-a&session_label=phone")
    assert response.status_code == 429
    assert seen["url"].endswith("/api/ndc/live/stream")
    assert seen["params"]["fps"] == 60
    assert seen["params"]["max_width"] == 960
    assert seen["params"]["quality"] == 40
    assert seen["params"]["holder_id"] == "phone-a"
    assert seen["params"]["session_label"] == "phone"

    seen.clear()
    response = client.get("/mobile/desktop/frame")
    assert response.status_code == 429
    assert seen["url"].endswith("/api/ndc/live/frame")
    assert seen["params"]["max_width"] == 960
    assert seen["params"]["quality"] == 40


def test_the_gateway_has_no_direct_desktop_app_door():
    assert not hasattr(mobile, "NDC_URL")
    assert "security.emergency_stop" not in getattr(mobile, "ALLOWED_DESKTOP_ACTIONS", frozenset())
