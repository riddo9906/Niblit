"""R27: the Prometheus metrics surface for the external boundary.

The endpoint is loopback-only and unauthenticated, so these tests check the peer
gate first, then that each series an operator would query is actually maintained:
dispatch counts and latency, governance refusals, rate-limit hits and retention
passes. Label bounding is tested because tool names and reason codes are the two
places where an exporter can be made to allocate series without bound.
"""

from __future__ import annotations

import time
from typing import Any

import pytest

from modules import external_limits
from modules import external_identity as identity
from modules import external_metrics as metrics

MOMENT = 1_800_000_000.0


@pytest.fixture(autouse=True)
def clean_series():
    metrics.reset()
    external_limits.reset()
    yield
    metrics.reset()
    external_limits.reset()


@pytest.fixture(autouse=True)
def signing(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "r27-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    monkeypatch.setenv("NIBLIT_EXTERNAL_VACUUM", "0")


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))


class _Facade:
    """A facade whose one tool succeeds or refuses on demand."""

    def __init__(self) -> None:
        self.refuse = False

    def tool(self, name: str) -> dict[str, Any] | None:
        if name != "niblit_system_status":
            return None  # unknown tools have no record, so no label series
        return {"tool_name": name, "capability_id": "niblit.system.status",
                "quota_weight": 1, "timeout_seconds": 5,
                "side_effect_level": "read_only"}

    def reconciled(self) -> list[dict[str, Any]]:
        return []

    def core_bound(self) -> bool:
        return True

    def warmup_state(self) -> dict[str, Any]:
        return {"state": "ready"}

    def invoke(self, principal, **_kwargs) -> dict[str, Any]:
        if self.refuse or _kwargs.get("tool_name") not in {"niblit_system_status", ""}:
            return {"ok": False, "status": "denied",
                    "reason_code": "role_not_permitted",
                    "error": "role may not call this tool",
                    "tool_name": "niblit_system_status",
                    "principal_id": principal.principal_id}
        return {"ok": True, "status": "success",
                "tool_name": "niblit_system_status",
                "principal_id": principal.principal_id}


@pytest.fixture()
def facade():
    return _Facade()


@pytest.fixture()
def loopback(monkeypatch, facade):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    monkeypatch.setattr(external_api, "_facade", lambda: facade)
    app = FastAPI()
    app.include_router(external_api.router)
    return TestClient(app, client=("127.0.0.1", 41234))


def _authorization() -> dict[str, str]:
    return {"Authorization": f"Bearer {identity.issue_token('freebuff.agent', ttl_seconds=300)}"}


# ── the loopback gate ─────────────────────────────────────────────────────────
def test_metrics_are_available_to_loopback_without_a_token(loopback):
    response = loopback.get("/v1/external/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["cache-control"] == "no-store"
    assert "# TYPE niblit_external_retention_runs_total counter" in response.text


def test_metrics_refuse_a_non_loopback_peer(monkeypatch, facade):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    monkeypatch.setattr(external_api, "_facade", lambda: facade)
    app = FastAPI()
    app.include_router(external_api.router)
    remote = TestClient(app, client=("203.0.113.9", 41234))
    refused = remote.get("/v1/external/metrics")
    assert refused.status_code == 403
    assert refused.json()["code"] == "loopback_only"


def test_metrics_are_not_part_of_the_governed_openapi(loopback):
    schema = loopback.get("/openapi.json").json()
    assert "/v1/external/metrics" not in schema["paths"]
    assert "/v1/external/health" in schema["paths"]


# ── call counts, latency and refusals ─────────────────────────────────────────
def test_a_successful_call_is_counted_with_its_latency(loopback):
    response = loopback.post("/v1/external/invoke", headers=_authorization(),
                             json={"tool": "niblit_system_status", "arguments": {}})
    assert response.status_code == 200
    text = loopback.get("/v1/external/metrics").text
    assert ('niblit_external_calls_total{surface="rest",tool="niblit_system_status",'
            'status="ok"} 1') in text
    assert ('niblit_external_call_duration_seconds_count{surface="rest",'
            'tool="niblit_system_status",status="ok"} 1') in text
    assert "niblit_external_call_duration_seconds_bucket{surface=\"rest\"," \
           "tool=\"niblit_system_status\",status=\"ok\",le=\"+Inf\"} 1" in text


def test_gateway_forwards_are_labelled_mcp(loopback):
    headers = {**_authorization(), "X-Niblit-Client": "mcp:chatgpt"}
    assert loopback.post("/v1/external/invoke", headers=headers,
                         json={"tool": "niblit_system_status",
                               "arguments": {}}).status_code == 200
    text = loopback.get("/v1/external/metrics").text
    assert ('niblit_external_calls_total{surface="mcp",tool="niblit_system_status",'
            'status="ok"} 1') in text
    assert 'surface="rest",tool="niblit_system_status"' not in text


def test_a_refusal_is_counted_with_its_reason_code(loopback, facade):
    facade.refuse = True
    refused = loopback.post("/v1/external/invoke", headers=_authorization(),
                            json={"tool": "niblit_system_status", "arguments": {}})
    assert refused.status_code == 403
    text = loopback.get("/v1/external/metrics").text
    assert ('niblit_external_calls_total{surface="rest",tool="niblit_system_status",'
            'status="refused"} 1') in text
    assert ('niblit_external_refusals_total{tool="niblit_system_status",'
            'code="role_not_permitted"} 1') in text


def test_an_unknown_tool_never_creates_a_series_named_after_it(loopback):
    loopback.post("/v1/external/invoke", headers=_authorization(),
                  json={"tool": "../../etc/passwd", "arguments": {}})
    text = loopback.get("/v1/external/metrics").text
    assert "etc/passwd" not in text
    assert 'tool="unknown"' in text


# ── rate-limit hits ───────────────────────────────────────────────────────────
def test_rate_limit_hits_are_counted_by_window_and_principal(loopback, monkeypatch):
    monkeypatch.setattr(external_limits, "limits_for",
                        lambda _principal_id: external_limits.Limits(0, 1))
    assert loopback.get("/v1/external/health", headers=_authorization()).status_code == 200
    refused = loopback.get("/v1/external/health", headers=_authorization())
    assert refused.status_code == 429
    text = loopback.get("/v1/external/metrics").text
    assert ('niblit_external_rate_limit_hits_total{window="day",'
            'principal="freebuff.agent"} 1') in text


# ── retention ─────────────────────────────────────────────────────────────────
def test_retention_pass_is_recorded(monkeypatch, tmp_path):
    from modules import external_retention

    store = tmp_path / "facade.sqlite3"
    store.write_bytes(b"")
    oauth = tmp_path / "oauth.sqlite3"
    oauth.write_bytes(b"")

    class _Store:
        def prune(self, now):  # noqa: ARG002 - the signature is the contract
            return {"external_audit": 3, "external_idempotency": 0}

        @property
        def database_path(self):
            return store

    monkeypatch.setattr("modules.external_capability_facade.get_facade", lambda: _Store())
    monkeypatch.setattr("modules.external_oauth.prune", lambda now: {"oauth_codes": 2})
    monkeypatch.setattr("modules.external_oauth.data_file", lambda: oauth)

    result = external_retention.prune_now()
    assert result["counts"]["facade"]["external_audit"] == 3
    text = metrics.render()
    assert "niblit_external_retention_runs_total 1" in text
    assert ('niblit_external_retention_rows_deleted_total{store="facade",'
            'table="external_audit"} 3') in text
    assert ('niblit_external_retention_rows_deleted_total{store="oauth",'
            'table="oauth_codes"} 2') in text
    assert "niblit_external_retention_last_run_timestamp_seconds 0" not in text


def test_retention_errors_counters_are_exposed():
    metrics.record_retention({"at": MOMENT, "counts": {}, "errors": {"oauth": "OperationalError"},
                              "vacuum": {}}, 0.25)
    text = metrics.render()
    assert "niblit_external_retention_runs_total 1" in text
    assert "niblit_external_retention_errors_total 1" in text
    assert f"niblit_external_retention_last_run_timestamp_seconds {int(MOMENT)}" in text
    assert "niblit_external_retention_last_duration_seconds 0.25" in text
    # A timestamp must be plain digits: an exponent would lose the tens of
    # seconds a staleness alert is measured in.
    timestamp = [line for line in text.splitlines()
                 if line.startswith("niblit_external_retention_last_run_timestamp_seconds")][0]
    assert "e+" not in timestamp


def test_vacuum_outcomes_are_counted():
    metrics.record_retention(
        {"at": MOMENT, "counts": {}, "errors": {},
         "vacuum": {"facade": {"vacuumed": True, "reclaimed_bytes": 4096},
                    "oauth": {"vacuumed": False, "reason": "below_threshold"}}}, 0.1)
    text = metrics.render()
    assert ('niblit_external_retention_vacuum_reclaimed_bytes_total{store="facade"}'
            " 4096") in text
    assert ('niblit_external_retention_vacuum_skipped_total{store="oauth",'
            'reason="below_threshold"} 1') in text


# ── exposition details ────────────────────────────────────────────────────────
def test_histogram_buckets_are_cumulative():
    metrics.record_call("rest", "niblit_system_status", "ok", 0.3)
    text = metrics.render()

    def bucket(le: str) -> float:
        line = [item for item in text.splitlines()
                if item.startswith("niblit_external_call_duration_seconds_bucket")
                and f'le="{le}"' in item][0]
        return float(line.rsplit(" ", 1)[1])

    assert bucket("0.25") == 0.0
    assert bucket("0.5") == 1.0
    assert bucket("+Inf") == 1.0
    assert "niblit_external_call_duration_seconds_sum" in text


def test_label_values_are_escaped_and_bounded():
    metrics.record_call("rest", 'tool"with\\escapes', "ok", 0.01)
    assert 'tool="tool\\"with\\\\escapes"' in metrics.render()
    for index in range(metrics.MAX_LABEL_VALUES + 10):
        metrics.record_refusal("niblit_system_status", f"code_{index}")
    text = metrics.render()
    assert 'code="other"' in text
    assert f'code="code_{metrics.MAX_LABEL_VALUES + 9}"' not in text
    assert text.count("niblit_external_refusals_total{") <= metrics.MAX_LABEL_VALUES + 1


def test_render_is_sorted_and_newline_terminated():
    metrics.record_call("rest", "b", "ok", 0.01)
    metrics.record_call("rest", "a", "ok", 0.01)
    text = metrics.render()
    assert text.endswith("\n")
    calls = [line for line in text.splitlines()
             if line.startswith("niblit_external_calls_total{")]
    assert calls == sorted(calls)
