"""Core telemetry tests.

Two states matter and both are exercised: tracing disabled (the default, and the
state every other test runs in) and tracing configured with an OTLP endpoint.
The second proves the provider is real and that outbound requests carry W3C
trace context; it does not require a collector to be running.
"""

from __future__ import annotations

import re

import pytest

from modules import telemetry

TRACEPARENT = re.compile(r"^00-[0-9a-f]{32}-[0-9a-f]{16}-[0-9a-f]{2}$")


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    monkeypatch.setattr(telemetry, "_state", "uninitialised")
    monkeypatch.setattr(telemetry, "_provider", None)
    monkeypatch.setattr(telemetry, "_tracer", None)
    monkeypatch.setattr(telemetry, "_detail", "")
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    yield
    telemetry.shutdown()
    monkeypatch.setattr(telemetry, "_provider", None)
    monkeypatch.setattr(telemetry, "_tracer", None)
    monkeypatch.setattr(telemetry, "_state", "uninitialised")


def test_disabled_by_default_is_honest_and_safe():
    assert telemetry.configure() is None
    status = telemetry.telemetry_status()
    assert status["state"] == "disabled"
    assert status["provider_configured"] is False

    headers = {"Accept": "application/json"}
    assert telemetry.inject(headers) == {"Accept": "application/json"}
    assert "traceparent" not in headers

    with telemetry.span("niblit.core.decision", **{"niblit.symbol": "EURUSD"}) as active:
        assert active is not None
        active.set_attribute("niblit.stage", "context")  # must not raise


def test_configured_provider_emits_a_span_and_propagates_context(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    provider = telemetry.configure(service_version="r18-test")
    assert provider is not None

    status = telemetry.telemetry_status()
    assert status["state"] == "ready"
    assert status["provider_configured"] is True
    assert status["propagation"] == "w3c-tracecontext"

    with telemetry.span("niblit.core.decision", **{"niblit.symbol": "EURUSD"}):
        headers: dict[str, str] = {}
        telemetry.inject(headers)
        assert TRACEPARENT.match(headers.get("traceparent", "")), headers

    # Outside a span there is still an SDK context (a valid, unsampled root),
    # so injection must never produce a malformed header.
    outside: dict[str, str] = {}
    telemetry.inject(outside)
    if "traceparent" in outside:
        assert TRACEPARENT.match(outside["traceparent"])


def test_configure_is_idempotent(monkeypatch):
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    first = telemetry.configure()
    second = telemetry.configure()
    assert first is second
