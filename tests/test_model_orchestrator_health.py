"""Bounded, cached, fail-closed health probing for ``ModelOrchestrator``.

The selection cascade is pinned by ``test_model_orchestrator_selection.py``.
This file covers the *degraded* half of the contract: a candidate that is
explicitly ``unhealthy`` must be skipped (with a machine-readable reason),
while ``degraded``/``unknown`` stay advisory and ``qwen`` remains the terminal
fail-closed fallback. No real socket, daemon or model file is touched.
"""

from __future__ import annotations

import socket
import urllib.error

import pytest

import modules.model_orchestrator as mo

ALL_MODELS = ("qwen", "llama3", "cloud", "gpt", "tft", "native")


class _Rec:
    """Stand-in for ``ResourceRecommendation``."""

    def __init__(self, prefer_qwen: bool = False, reason: str = "test-rec") -> None:
        self.prefer_qwen = prefer_qwen
        self.reason = reason


def _stub_probe(mapping=None, *, ttl_seconds: float = 15.0, clock=None) -> mo.HealthProbe:
    """Probe with per-model verdicts; every model defaults to healthy."""
    verdicts = dict(mapping or {})
    return mo.HealthProbe(
        enabled=True,
        ttl_seconds=ttl_seconds,
        clock=clock,
        probes={
            model_id: (lambda _timeout, mid=model_id: verdicts.get(mid, (mo.HEALTH_HEALTHY, "stub_healthy")))
            for model_id in ALL_MODELS
        },
    )


def _orchestrator(monkeypatch, probe, *, llama=True, gpt=False, cloud=False, prefer_qwen=False):
    monkeypatch.setattr(mo, "_ENABLED", True)
    monkeypatch.setattr(mo, "_LLAMA_ENABLED", llama)
    monkeypatch.setattr(mo, "_GPT_AVAILABLE", gpt)
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434" if cloud else "")
    monkeypatch.setattr(mo, "_NATIVE_ENABLED", True)
    orch = mo.ModelOrchestrator(health_probe=probe)
    monkeypatch.setattr(orch, "_get_resource_rec", lambda: _Rec(prefer_qwen))
    return orch


class _FakeResponse:
    def __init__(self, payload: dict) -> None:
        import json

        self._body = json.dumps(payload).encode("utf-8")

    def read(self, _size: int = -1) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


# ── Probe state machine ───────────────────────────────────────────────────────


def test_disabled_probe_is_unknown_and_advisory():
    report = mo.HealthProbe(enabled=False).check("cloud")
    assert report.state == mo.HEALTH_UNKNOWN
    assert report.reason == mo.HEALTH_REASON_PROBE_DISABLED
    assert report.blocks_selection is False


def test_healthy_verdict_is_cached_for_the_ttl():
    calls = []

    def probe_fn(timeout):
        calls.append(timeout)
        return mo.HEALTH_HEALTHY, "reachable"

    probe = mo.HealthProbe(enabled=True, ttl_seconds=15.0)
    first = probe.check("cloud", probe_fn)
    second = probe.check("cloud", probe_fn)

    assert calls == [probe.timeout_seconds]
    assert first.cached is False
    assert second.cached is True
    assert second.state == mo.HEALTH_HEALTHY


def test_verdict_expires_after_the_ttl():
    now = [100.0]
    calls = []

    def probe_fn(_timeout):
        calls.append(1)
        return mo.HEALTH_HEALTHY, "reachable"

    probe = mo.HealthProbe(enabled=True, ttl_seconds=10.0, clock=lambda: now[0])
    probe.check("cloud", probe_fn)
    now[0] += 10.1
    report = probe.check("cloud", probe_fn)

    assert len(calls) == 2
    assert report.cached is False


def test_invalidate_forces_a_fresh_probe():
    calls = []

    def probe_fn(_timeout):
        calls.append(1)
        return mo.HEALTH_HEALTHY, "reachable"

    probe = mo.HealthProbe(enabled=True, ttl_seconds=60.0)
    probe.check("cloud", probe_fn)
    probe.invalidate("cloud")
    probe.check("cloud", probe_fn)
    assert len(calls) == 2


def test_probe_exception_fails_closed_without_raising():
    def probe_fn(_timeout):
        raise RuntimeError("boom")

    report = mo.HealthProbe(enabled=True).check("cloud", probe_fn)
    assert report.state == mo.HEALTH_UNHEALTHY
    assert report.reason == "health_probe_error:RuntimeError"
    assert report.blocks_selection is True


def test_degraded_is_advisory_not_blocking():
    report = mo.HealthProbe(enabled=True).check(
        "cloud", lambda _t: (mo.HEALTH_DEGRADED, "no_models_served")
    )
    assert report.state == mo.HEALTH_DEGRADED
    assert report.blocks_selection is False


def test_snapshot_exposes_cached_verdicts():
    probe = _stub_probe({"cloud": (mo.HEALTH_UNHEALTHY, "endpoint_unreachable")})
    probe.check("cloud")
    snapshot = probe.snapshot()
    assert snapshot["cloud"]["state"] == mo.HEALTH_UNHEALTHY
    assert snapshot["cloud"]["reason"] == "endpoint_unreachable"


# ── Built-in probes ───────────────────────────────────────────────────────────


def test_cloud_probe_reports_unreachable_endpoint(monkeypatch):
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        mo.urllib.request, "urlopen", lambda *_a, **_k: (_ for _ in ()).throw(urllib.error.URLError("refused"))
    )
    assert mo._probe_cloud_endpoint(0.1) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ENDPOINT_UNREACHABLE,
    )


def test_cloud_probe_distinguishes_timeout(monkeypatch):
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        mo.urllib.request,
        "urlopen",
        lambda *_a, **_k: (_ for _ in ()).throw(urllib.error.URLError(TimeoutError("timed out"))),
    )
    assert mo._probe_cloud_endpoint(0.1) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ENDPOINT_TIMEOUT,
    )


def test_cloud_probe_treats_empty_catalogue_as_degraded(monkeypatch):
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(mo.urllib.request, "urlopen", lambda *_a, **_k: _FakeResponse({"models": []}))
    assert mo._probe_cloud_endpoint(0.1) == (mo.HEALTH_DEGRADED, "no_models_served")


def test_cloud_probe_counts_served_models(monkeypatch):
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434")
    monkeypatch.setattr(
        mo.urllib.request,
        "urlopen",
        lambda *_a, **_k: _FakeResponse({"models": [{"name": "qwen3:8b"}, {"name": "nomic-embed-text"}]}),
    )
    assert mo._probe_cloud_endpoint(0.1) == (mo.HEALTH_HEALTHY, "2_models_served")


def test_cloud_probe_without_url_is_provider_disabled(monkeypatch):
    monkeypatch.setattr(mo, "_CLOUD_URL", "")
    assert mo._probe_cloud_endpoint(0.1) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_PROVIDER_DISABLED,
    )


def test_gpt_probe_is_credential_presence_only(monkeypatch):
    monkeypatch.setattr(mo, "_GPT_AVAILABLE", False)
    assert mo._probe_gpt_provider() == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_PROVIDER_DISABLED,
    )
    monkeypatch.setattr(mo, "_GPT_AVAILABLE", True)
    assert mo._probe_gpt_provider() == (mo.HEALTH_HEALTHY, "provider_configured")


def test_local_artifact_probe_detects_missing_and_present(tmp_path, monkeypatch):
    missing = tmp_path / "absent.gguf"
    monkeypatch.setenv("NIBLIT_GGUF_MODEL_PATH", str(missing))
    assert mo._probe_local_artifact("qwen") == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ARTIFACT_MISSING,
    )

    # A real artifact header, not bare bytes: with GGUF verification on
    # (the default) a six-byte stand-in is correctly reported as truncated.
    present = tmp_path / "qwen2.5-coder-3b.gguf"
    present.write_bytes(b"GGUF" + (3).to_bytes(4, "little") + b"\x00" * 8)
    monkeypatch.setenv("NIBLIT_GGUF_MODEL_PATH", str(present))
    assert mo._probe_local_artifact("qwen") == (mo.HEALTH_HEALTHY, "gguf_v3")


def test_unconfigured_local_artifact_is_unknown_not_unhealthy(monkeypatch):
    for name in (
        "NIBLIT_GGUF_MODEL_PATH",
        "NIBLIT_LOCAL_MODEL",
        "NIBLIT_NATIVE_LOCAL_MODEL",
        "NIBLIT_MODEL_DIRS",
        "NIBLIT_GGUF_DIRS",
    ):
        monkeypatch.delenv(name, raising=False)
    assert mo._probe_local_artifact("qwen") == (
        mo.HEALTH_UNKNOWN,
        mo.HEALTH_REASON_NOT_CONFIGURED,
    )


def test_native_config_probe_uses_env_override(tmp_path, monkeypatch):
    config = tmp_path / "native.json"
    monkeypatch.setenv("NIBLIT_NATIVE_LLM_CONFIG", str(config))
    assert mo._probe_native_config() == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ARTIFACT_MISSING,
    )

    config.write_text("{}", encoding="utf-8")
    assert mo._probe_native_config() == (mo.HEALTH_HEALTHY, "config_present")


# ── Routing under degradation ─────────────────────────────────────────────────


def test_unhealthy_cloud_is_skipped_for_gpt(monkeypatch):
    probe = _stub_probe({"cloud": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ENDPOINT_UNREACHABLE)})
    orch = _orchestrator(monkeypatch, probe, gpt=True, cloud=True)

    selection = orch.select({"complexity": 0.9})

    assert selection.model_id == "gpt"
    assert selection.skipped == ["cloud:endpoint_unreachable"]


def test_unhealthy_llama_degrades_medium_complexity_to_local(monkeypatch):
    probe = _stub_probe({"llama3": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_MISSING)})
    orch = _orchestrator(monkeypatch, probe)

    selection = orch.select({"complexity": 0.6})

    assert selection.model_id == "qwen"
    assert "llama3:artifact_missing" in selection.skipped


def test_all_remote_providers_unhealthy_falls_back_to_local(monkeypatch):
    probe = _stub_probe(
        {
            "llama3": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_MISSING),
            "cloud": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ENDPOINT_UNREACHABLE),
            "gpt": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_PROVIDER_DISABLED),
        }
    )
    orch = _orchestrator(monkeypatch, probe, gpt=True, cloud=True)

    selection = orch.select({"complexity": 0.95})

    assert selection.model_id == "qwen"
    assert selection.is_local is True
    # Above the medium threshold llama3 is not a candidate, only cloud/gpt are.
    assert selection.skipped == [
        "cloud:endpoint_unreachable",
        "gpt:provider_disabled",
    ]


def test_llama_priority_intent_falls_through_when_unhealthy(monkeypatch):
    probe = _stub_probe({"llama3": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_MISSING)})
    orch = _orchestrator(monkeypatch, probe)

    selection = orch.select({"intent": "reasoning", "complexity": 0.1})

    assert selection.model_id == "qwen"
    assert selection.reason == "low complexity"
    assert selection.skipped == ["llama3:artifact_missing"]


def test_degraded_cloud_does_not_block_escalation(monkeypatch):
    probe = _stub_probe({"cloud": (mo.HEALTH_DEGRADED, "no_models_served")})
    orch = _orchestrator(monkeypatch, probe, cloud=True)

    selection = orch.select({"complexity": 0.9})

    assert selection.model_id == "cloud"
    assert selection.skipped == []


def test_native_intent_routes_to_native_parameter_architecture(monkeypatch):
    orch = _orchestrator(monkeypatch, _stub_probe())

    selection = orch.select({"intent": "parameter_introspection", "complexity": 0.9})

    assert selection.model_id == "native"
    assert selection.is_local is True
    assert selection.display_name == "Niblit Native LLM"
    assert selection.reason == "native parameter intent (parameter_introspection)"
    assert selection.health["state"] == mo.HEALTH_HEALTHY


def test_native_intent_degrades_when_config_is_missing(monkeypatch):
    probe = _stub_probe({"native": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_MISSING)})
    orch = _orchestrator(monkeypatch, probe)

    selection = orch.select({"intent": "native_reasoning", "complexity": 0.1})

    assert selection.model_id == "qwen"
    assert selection.skipped == ["native:artifact_missing"]


# ── Diagnostics ───────────────────────────────────────────────────────────────


def test_selection_diagnostics_expose_health_but_not_the_wire_shape(monkeypatch):
    orch = _orchestrator(monkeypatch, _stub_probe())
    selection = orch.select({"complexity": 0.6})

    diagnostics = selection.diagnostics()
    assert diagnostics["health"]["model_id"] == "llama3"
    assert diagnostics["health"]["state"] == mo.HEALTH_HEALTHY
    assert diagnostics["skipped"] == []
    assert "health" not in selection.to_dict()


def test_status_reports_native_and_health(monkeypatch):
    orch = _orchestrator(monkeypatch, _stub_probe())
    orch.select({"complexity": 0.6})

    status = orch.status()
    assert set(status["available_models"]) == {"qwen", "llama3", "gpt", "cloud", "tft", "native"}
    assert status["health"]["llama3"]["state"] == mo.HEALTH_HEALTHY


def test_repeated_selection_is_deterministic_under_probes(monkeypatch):
    tasks = [
        {"complexity": 0.2},
        {"complexity": 0.6},
        {"complexity": 0.9},
        {"intent": "native_reasoning"},
        {"requires_forecast": True},
    ]
    first = _orchestrator(monkeypatch, _stub_probe())
    second = _orchestrator(monkeypatch, _stub_probe())

    for task in tasks:
        assert first.select(dict(task)) == second.select(dict(task))


@pytest.mark.parametrize("state", [mo.HEALTH_HEALTHY, mo.HEALTH_DEGRADED, mo.HEALTH_UNKNOWN])
def test_only_unhealthy_blocks_selection(state):
    report = mo.HealthReport(model_id="cloud", state=state)
    assert report.blocks_selection is (state == mo.HEALTH_UNHEALTHY)


def test_health_report_serialises_decision_fields():
    report = mo.HealthReport(
        model_id="cloud",
        state=mo.HEALTH_UNHEALTHY,
        reason="endpoint_unreachable",
        checked_at=12.3456789,
        latency_ms=1.23456,
    )
    payload = report.to_dict()
    assert payload["blocks_selection"] is True
    assert payload["checked_at"] == 12.345679
    assert payload["latency_ms"] == 1.235


def test_socket_timeout_constant_is_available():
    # The probe distinguishes a timeout from a refusal using socket constants.
    assert socket.timeout is not None
