"""Authenticated Android Market Desk proxy integration tests."""
from urllib.parse import urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from modules import control_api, market_api, mobile_runtime_service as mobile
from modules.market_policy import MarketPolicyStore

#: The ticket Core reports as protected. The test reads it, never types it.
PROTECTED_TICKET = sorted(market_api.protected_broker_ticket_ids())[0]


@pytest.fixture
def clients(tmp_path, monkeypatch):
    monkeypatch.delenv("NIBLIT_CONTROL_API_TOKEN", raising=False)
    monkeypatch.delenv("NIBLIT_CONTROL_READ_ONLY", raising=False)
    monkeypatch.setenv("NIBLIT_API_PORT", "8801")
    monkeypatch.setattr(mobile, "portal_session", lambda authorization: (
        {"name": "Owner", "role": "owner", "account_id": "portal-owner"}
        if authorization == "Bearer owner-test" else
        {"name": "Viewer", "role": "viewer", "account_id": "portal-viewer"}
        if authorization == "Bearer viewer-test" else
        (_ for _ in ()).throw(mobile.HTTPException(401, "Sign in required"))
    ))
    monkeypatch.setattr(market_api, "_policy_store",
                        lambda: MarketPolicyStore(tmp_path / "market-policy.sqlite3"))
    monkeypatch.setattr(control_api, "audit", lambda *args, **kwargs: True)

    core_app = FastAPI()
    core_app.include_router(market_api.router)
    core_client = TestClient(core_app)
    mobile_client = TestClient(mobile.app)

    class LoopbackCoreClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def request(self, method, url, *, params=None, json=None, headers=None):
            path = urlsplit(url).path
            return core_client.request(method, path, params=params, json=json,
                                       headers=headers or {})

    monkeypatch.setattr(mobile.httpx, "Client", LoopbackCoreClient)
    return mobile_client, core_client


def test_market_routes_fail_closed_without_portal_auth(clients):
    mobile_client, _ = clients
    response = mobile_client.get("/market/overview")
    assert response.status_code == 401


def test_mobile_apk_default_download_is_the_verified_r52_build(clients, monkeypatch):
    mobile_client, _ = clients
    monkeypatch.delenv("NIBLIT_MOBILE_APK_PATH", raising=False)
    response = mobile_client.get("/mobile/apk")
    assert response.status_code == 200
    assert "NiblitAIOS-Android-v0.5.5-r53-debug.apk" in response.headers["content-disposition"]
    assert len(response.content) > 500_000


def test_owner_market_read_and_policy_control_pass_core_guard(clients):
    mobile_client, _ = clients
    headers = {"Authorization": "Bearer owner-test"}

    read = mobile_client.get("/market/policy", headers=headers)
    assert read.status_code == 200
    assert read.json()["execution_mode"] == "observe"
    assert read.json()["operator"]["role"] == "owner"
    assert read.json()["backend_default"] == "paper"
    assert read.json()["dispatched"] is False

    changed = mobile_client.put("/market/policy", headers=headers,
                                json={"min_confidence": 0.6})
    assert changed.status_code == 200
    assert changed.json()["min_confidence"] == 0.6
    assert changed.json()["operator"]["via"] == "authenticated_mobile_gateway"
    assert changed.json()["dispatched"] is False


def test_viewer_cannot_use_market_control_routes(clients):
    mobile_client, _ = clients
    response = mobile_client.put(
        "/market/policy", headers={"Authorization": "Bearer viewer-test"},
        json={"min_confidence": 0.6},
    )
    assert response.status_code == 403


def test_market_proxy_refuses_unlisted_paths_and_methods(clients):
    mobile_client, _ = clients
    headers = {"Authorization": "Bearer owner-test"}
    assert mobile_client.get("/market/execute", headers=headers).status_code == 404
    assert mobile_client.post("/market/positions/123/close", headers=headers,
                              json={}).status_code == 404


def test_legacy_mobile_dispatch_routes_require_signed_p256_and_never_forward(clients):
    mobile_client, _ = clients
    headers = {"Authorization": "Bearer owner-test"}
    activation = mobile_client.post(
        "/mobile/trading/activate", headers=headers,
        json={"id": "a" * 32, "spec_hash": "b" * 32},
    )
    assert activation.status_code == 403
    assert activation.json()["detail"]["code"] == "signed_p256_demo_approval_required"

    approve = mobile_client.post(
        "/mobile/venues/mt5/intents/ti_123/approve", headers=headers, json={},
    )
    execute = mobile_client.post(
        "/mobile/venues/mt5/intents/ti_123/execute", headers=headers, json={},
    )
    close = mobile_client.post(
        "/mobile/venues/mt5/positions/123/close", headers=headers, json={},
    )
    protected = mobile_client.post(
        f"/mobile/venues/mt5/positions/{PROTECTED_TICKET}/close", headers=headers, json={},
    )
    assert [approve.status_code, execute.status_code, close.status_code] == [403, 403, 403]
    assert protected.status_code == 403
    assert all(response.json()["detail"]["code"] == "signed_p256_demo_approval_required"
               for response in (approve, execute, close))
    assert "Protected broker position" in protected.json()["detail"]


def test_protected_position_is_removed_from_market_payload():
    payload = {
        "positions": [
            {"ticket": "123", "symbol": "EURUSD"},
            {"ticket": PROTECTED_TICKET, "symbol": "BTCUSDm"},
        ],
        "summary": {"protected": f"position {PROTECTED_TICKET} excluded"},
    }
    filtered = mobile._market_filter_protected(payload)
    assert filtered["positions"] == [{"ticket": "123", "symbol": "EURUSD"}]
    assert PROTECTED_TICKET not in str(filtered)


def test_a_position_close_is_refused_when_core_reports_no_protected_ticket(
    clients, monkeypatch
):
    """No fallback list exists: when Core gives nothing, the action is refused."""
    mobile_client, _ = clients
    monkeypatch.setattr(market_api, "protected_broker_ticket_ids", lambda: frozenset())
    response = mobile_client.post(
        "/mobile/venues/mt5/positions/123/close",
        headers={"Authorization": "Bearer owner-test"}, json={},
    )
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "protected_position_unknown"
    assert response.json()["detail"]["dispatched"] is False
