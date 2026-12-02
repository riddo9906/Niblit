"""R27: per-principal rate limits and daily quotas on the external surface.

Core's router is the counter of record for tool traffic (both transports reach
it), so these tests exercise the limiter directly and through the REST boundary,
and check the gateway's own authorization-endpoint window separately.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from modules import external_limits
from modules import external_identity as identity
from modules.external_capability_facade import load_exposure

MOMENT = 1_800_000_000.0  # a fixed instant for deterministic window tests


@pytest.fixture(autouse=True)
def clean_windows():
    external_limits.reset()
    yield
    external_limits.reset()


@pytest.fixture(autouse=True)
def signing(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "r27-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))


# ── the counter ───────────────────────────────────────────────────────────────
def test_minute_limit_is_per_principal():
    limits = external_limits.Limits(2, 0)
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT).allowed
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT).allowed
    refused = external_limits.check("freebuff.agent", limits=limits, now=MOMENT)
    assert refused.allowed is False
    assert refused.reason == "rate_limited"
    assert refused.window == "minute"
    assert refused.used == 2
    assert 1 <= refused.retry_after <= 60
    # A different principal has its own window.
    assert external_limits.check("chatgpt.user", limits=limits, now=MOMENT).allowed


def test_minute_window_slides_after_sixty_seconds():
    limits = external_limits.Limits(1, 0)
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT).allowed
    assert not external_limits.check("freebuff.agent", limits=limits, now=MOMENT + 30).allowed
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT + 61).allowed


def test_daily_quota_stops_at_the_limit_and_resets_next_day():
    limits = external_limits.Limits(0, 2)
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT).allowed
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT).allowed
    refused = external_limits.check("freebuff.agent", limits=limits, now=MOMENT)
    assert refused.allowed is False
    assert refused.reason == "quota_exceeded"
    assert refused.window == "day"
    assert 1 <= refused.retry_after <= 86400
    assert external_limits.check("freebuff.agent", limits=limits,
                                 now=MOMENT + 86400).allowed


def test_zero_disables_a_dimension_and_does_not_count():
    unlimited = external_limits.Limits(0, 0)
    for _ in range(5):
        assert external_limits.check("freebuff.agent", limits=unlimited, now=MOMENT).allowed
    usage = external_limits.peek("freebuff.agent", limits=unlimited, now=MOMENT)
    assert usage["used_minute"] == 0
    assert usage["used_day"] == 0


def test_cost_weights_consume_the_quota_faster_than_requests():
    limits = external_limits.Limits(0, 100)
    assert external_limits.check("freebuff.agent", cost=20, limits=limits,
                                 now=MOMENT).allowed
    assert external_limits.check("freebuff.agent", cost=20, limits=limits,
                                 now=MOMENT).allowed
    usage = external_limits.peek("freebuff.agent", limits=limits, now=MOMENT)
    assert usage["used_day"] == 40
    assert usage["remaining_day"] == 60
    assert usage["used_minute"] == 2  # two requests, regardless of cost


def test_weighted_call_is_refused_when_it_does_not_fit():
    limits = external_limits.Limits(0, 25)
    assert external_limits.check("freebuff.agent", cost=20, limits=limits,
                                 now=MOMENT).allowed
    refused = external_limits.check("freebuff.agent", cost=20, limits=limits,
                                    now=MOMENT)
    assert refused.allowed is False
    assert refused.reason == "quota_exceeded"
    assert refused.window == "day"
    assert refused.limit == 25
    assert external_limits.peek("freebuff.agent", limits=limits,
                                now=MOMENT)["used_day"] == 20


def test_release_gives_back_units_for_a_call_that_never_ran():
    limits = external_limits.Limits(0, 100)
    external_limits.check("freebuff.agent", cost=20, limits=limits, now=MOMENT)
    external_limits.release("freebuff.agent", 20)
    usage = external_limits.peek("freebuff.agent", limits=limits, now=MOMENT)
    assert usage["used_day"] == 0
    assert usage["used_minute"] == 1
    external_limits.release("freebuff.agent", 5)  # never goes negative
    assert external_limits.peek("freebuff.agent", limits=limits,
                                now=MOMENT)["used_day"] == 0


def test_quota_only_charge_leaves_the_minute_window_alone():
    limits = external_limits.Limits(3, 1000)
    for _ in range(3):
        assert external_limits.check("freebuff.agent", cost=50, count_request=False,
                                     limits=limits, now=MOMENT).allowed
    usage = external_limits.peek("freebuff.agent", limits=limits, now=MOMENT)
    assert usage["used_minute"] == 0
    assert usage["used_day"] == 150
    # A normal request still consumes a minute slot and one unit.
    assert external_limits.check("freebuff.agent", limits=limits, now=MOMENT).allowed
    usage = external_limits.peek("freebuff.agent", limits=limits, now=MOMENT)
    assert usage["used_minute"] == 1
    assert usage["used_day"] == 151


def test_cost_does_not_change_the_minute_limit():
    limits = external_limits.Limits(2, 1000)
    assert external_limits.check("freebuff.agent", cost=40, limits=limits,
                                 now=MOMENT).allowed
    assert external_limits.check("freebuff.agent", cost=40, limits=limits,
                                 now=MOMENT).allowed
    refused = external_limits.check("freebuff.agent", cost=40, limits=limits,
                                    now=MOMENT)
    assert refused.reason == "rate_limited"
    assert refused.window == "minute"


def test_exposed_tools_declare_sane_quota_weights():
    tools = {tool["tool_name"]: tool for tool in load_exposure()}
    assert all(tool["quota_weight"] >= 1 for tool in tools.values())
    assert tools["niblit_system_status"]["quota_weight"] == 1
    assert tools["niblit_inspect_repository"]["quota_weight"] > 1
    assert tools["niblit_analyse_market"]["quota_weight"] > 1
    assert (tools["niblit_search_research"]["quota_weight"]
            > tools["niblit_analyse_market"]["quota_weight"])


def test_principal_policy_overrides_environment_defaults(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_RATE_LIMIT_PER_MINUTE", "7")
    monkeypatch.setenv("NIBLIT_EXTERNAL_DAILY_QUOTA", "11")
    assert external_limits.limits_for("chatgpt.user") == external_limits.Limits(60, 2000)
    assert external_limits.limits_for("unlisted.principal") == external_limits.Limits(7, 11)


def test_peek_reports_usage_without_counting():
    limits = external_limits.Limits(5, 10)
    external_limits.check("freebuff.agent", limits=limits, now=MOMENT)
    usage = external_limits.peek("freebuff.agent", limits=limits, now=MOMENT)
    assert usage["used_minute"] == 1
    assert usage["remaining_minute"] == 4
    assert usage["remaining_day"] == 9


# ── the REST boundary ─────────────────────────────────────────────────────────
class _StubFacade:
    def reconciled(self) -> list[dict[str, Any]]:
        return []

    def core_bound(self) -> bool:
        return True

    def warmup_state(self) -> dict[str, Any]:
        return {"state": "ready"}


@pytest.fixture()
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    monkeypatch.setattr(external_api, "_facade", lambda: _StubFacade())
    app = FastAPI()
    app.include_router(external_api.router)
    return TestClient(app)


def _authorization() -> dict[str, str]:
    return {"Authorization": f"Bearer {identity.issue_token('freebuff.agent', ttl_seconds=300)}"}


def test_rest_refuses_over_the_rate_limit_with_retry_after(client, monkeypatch):
    monkeypatch.setattr(external_limits, "limits_for",
                        lambda _principal_id: external_limits.Limits(1, 0))
    first = client.get("/v1/external/health", headers=_authorization())
    assert first.status_code == 200
    second = client.get("/v1/external/health", headers=_authorization())
    assert second.status_code == 429
    body = second.json()
    assert body["code"] == "rate_limited"
    assert body["window"] == "minute"
    assert body["limit"] == 1
    assert 1 <= int(second.headers["Retry-After"]) <= 60


def test_rest_refuses_over_the_daily_quota(client, monkeypatch):
    monkeypatch.setattr(external_limits, "limits_for",
                        lambda _principal_id: external_limits.Limits(0, 1))
    assert client.get("/v1/external/health", headers=_authorization()).status_code == 200
    refused = client.get("/v1/external/health", headers=_authorization())
    assert refused.status_code == 429
    body = refused.json()
    assert body["code"] == "quota_exceeded"
    assert body["window"] == "day"
    assert 1 <= int(refused.headers["Retry-After"]) <= 86400


class _WeightedFacade(_StubFacade):
    """A facade whose only tool costs five quota units."""

    def tool(self, name: str) -> dict[str, Any]:
        return {"tool_name": name, "capability_id": "niblit.market.analyse",
                "quota_weight": 5, "timeout_seconds": 5,
                "side_effect_level": "read_only"}

    def invoke(self, principal, **_kwargs) -> dict[str, Any]:
        return {"ok": True, "status": "success", "request_id": "req",
                "principal_id": principal.principal_id}


@pytest.fixture()
def weighted_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    monkeypatch.setattr(external_api, "_facade", lambda: _WeightedFacade())
    app = FastAPI()
    app.include_router(external_api.router)
    return TestClient(app)


class _DenyingFacade(_WeightedFacade):
    def invoke(self, _principal, **_kwargs):
        # The facade reports a pre-dispatch refusal as a denied envelope.
        return {"ok": False, "status": "denied", "reason_code": "role_not_permitted",
                "error": "role may not call this tool"}


@pytest.fixture()
def denying_client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    monkeypatch.setattr(external_api, "_facade", lambda: _DenyingFacade())
    app = FastAPI()
    app.include_router(external_api.router)
    return TestClient(app)


def test_rest_refunds_the_weight_of_a_call_refused_before_dispatch(
        denying_client, monkeypatch):
    monkeypatch.setattr(external_limits, "limits_for",
                        lambda _principal_id: external_limits.Limits(0, 12))
    body = {"tool": "niblit_analyse_market", "arguments": {}}
    refused = denying_client.post("/v1/external/invoke", json=body,
                                  headers=_authorization())
    assert refused.status_code == 403
    assert external_limits.peek("freebuff.agent")["used_day"] == 0


def test_rest_charges_the_tools_weight_against_the_quota(weighted_client, monkeypatch):
    monkeypatch.setattr(external_limits, "limits_for",
                        lambda _principal_id: external_limits.Limits(0, 12))
    body = {"tool": "niblit_analyse_market", "arguments": {}}
    first = weighted_client.post("/v1/external/invoke", json=body, headers=_authorization())
    second = weighted_client.post("/v1/external/invoke", json=body, headers=_authorization())
    third = weighted_client.post("/v1/external/invoke", json=body, headers=_authorization())
    assert first.status_code == 200
    assert second.status_code == 200
    assert third.status_code == 429
    refused = third.json()
    assert refused["code"] == "quota_exceeded"
    assert refused["used"] == 10
    assert refused["limit"] == 12
    assert external_limits.peek("freebuff.agent")["used_day"] == 10


def test_health_reports_the_callers_allowance(client, monkeypatch):
    monkeypatch.setattr(external_limits, "limits_for",
                        lambda _principal_id: external_limits.Limits(10, 100))
    response = client.get("/v1/external/health", headers=_authorization())
    assert response.status_code == 200
    limits = response.json()["limits"]
    assert limits["requests_per_minute"] == 10
    assert limits["requests_per_day"] == 100
    assert limits["used_minute"] == 1


# ── the gateway's own endpoints ───────────────────────────────────────────────
def test_gateway_authorization_endpoints_are_rate_limited(monkeypatch):
    from modules.mcp_servers.niblit_gateway_server import _GatewayRateLimitMiddleware

    monkeypatch.setattr(external_limits, "gateway_limits",
                        lambda: external_limits.Limits(1, 0))
    reached: list[str] = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = _GatewayRateLimitMiddleware(inner)
    scope = {"type": "http", "path": "/token", "method": "POST",
             "headers": [], "client": ("127.0.0.1", 51234)}
    messages: list[dict[str, Any]] = []

    async def send(message):
        messages.append(message)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(middleware(scope, receive, send))
    assert reached == ["/token"]

    messages.clear()
    asyncio.run(middleware(scope, receive, send))
    assert reached == ["/token"], "the second request must not reach the app"
    assert messages[0]["status"] == 429
    headers = {key.decode(): value.decode() for key, value in messages[0]["headers"]}
    assert 1 <= int(headers["retry-after"]) <= 60
    body = json.loads(messages[1]["body"])
    assert body["reason_code"] == "rate_limited"


def test_gateway_tool_paths_are_not_double_counted(monkeypatch):
    """Tool traffic is counted in Core; the gateway must not add its own window."""
    from modules.mcp_servers.niblit_gateway_server import _GatewayRateLimitMiddleware

    monkeypatch.setattr(external_limits, "gateway_limits",
                        lambda: external_limits.Limits(1, 0))
    reached: list[str] = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    middleware = _GatewayRateLimitMiddleware(inner)
    scope = {"type": "http", "path": "/mcp", "method": "POST",
             "headers": [], "client": ("127.0.0.1", 51234)}

    async def send(_message):
        return None

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    for _ in range(3):
        asyncio.run(middleware(scope, receive, send))
    assert reached == ["/mcp", "/mcp", "/mcp"]
