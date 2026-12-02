"""Deterministic model-selection tests for ``modules.model_orchestrator``.

These tests pin the routing cascade that decides which native model handles a
task, and the degraded-mode behaviour when a provider is disabled, missing or
unhealthy. They are pure unit tests: the resource manager is stubbed, so no
psutil snapshot, no inference process and no on-disk model artifact is touched.
"""

from __future__ import annotations

import modules.model_orchestrator as mo


class _Rec:
    """Stand-in for ``ResourceRecommendation``."""

    def __init__(self, prefer_qwen: bool = False, reason: str = "test-rec") -> None:
        self.prefer_qwen = prefer_qwen
        self.reason = reason


class _BrokenRec:
    """A recommendation object that violates the contract."""

    reason = "broken"


def _orchestrator(
    monkeypatch,
    *,
    enabled: bool = True,
    llama: bool = True,
    gpt: bool = False,
    cloud: bool = False,
    prefer_qwen: bool = False,
):
    """Build an orchestrator with deterministic module flags and no I/O."""
    monkeypatch.setattr(mo, "_ENABLED", enabled)
    monkeypatch.setattr(mo, "_LLAMA_ENABLED", llama)
    monkeypatch.setattr(mo, "_GPT_AVAILABLE", gpt)
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434" if cloud else "")
    monkeypatch.setattr(mo, "_NATIVE_ENABLED", True)
    # These tests pin the cascade itself; health probing has its own suite and
    # must never make this one depend on the local machine's daemons.
    orch = mo.ModelOrchestrator(health_probe=mo.HealthProbe(enabled=False))
    monkeypatch.setattr(orch, "_get_resource_rec", lambda: _Rec(prefer_qwen))
    return orch


# ── Cascade order ─────────────────────────────────────────────────────────────


def test_forecast_requirement_wins_over_everything(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.99, "requires_forecast": True})
    assert selection.model_id == "tft"
    assert selection.fallback == "qwen"
    assert selection.max_tokens == 0


def test_trading_intent_routes_to_forecast_adapter(monkeypatch):
    orch = _orchestrator(monkeypatch, cloud=True)
    assert orch.select({"intent": "trading", "complexity": 0.1}).model_id == "tft"
    assert orch.select({"intent": "forecasting", "complexity": 0.1}).model_id == "tft"


def test_llama_priority_intent_beats_low_complexity(monkeypatch):
    orch = _orchestrator(monkeypatch)
    selection = orch.select({"intent": "reasoning", "complexity": 0.01})
    assert selection.model_id == "llama3"
    assert "llama-priority intent" in selection.reason
    assert selection.is_local is True
    assert selection.fallback == "qwen"


def test_llama_priority_intent_degrades_when_llama_disabled(monkeypatch):
    orch = _orchestrator(monkeypatch, llama=False)
    selection = orch.select({"intent": "summarization", "complexity": 0.01})
    assert selection.model_id == "qwen"
    assert selection.reason == "low complexity"


def test_low_complexity_stays_on_small_local_model(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.2})
    assert selection.model_id == "qwen"
    assert selection.reason == "low complexity"
    assert selection.is_local is True
    assert selection.max_tokens == 2048


def test_default_task_is_conversational_low_complexity(monkeypatch):
    orch = _orchestrator(monkeypatch)
    assert orch.select().model_id == "qwen"
    assert orch.select(None).model_id == "qwen"


def test_medium_complexity_prefers_llama(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.6})
    assert selection.model_id == "llama3"
    assert selection.reason == "medium complexity (0.60)"
    assert selection.fallback == "qwen"


def test_high_complexity_escalates_to_cloud_before_gpt(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.9})
    assert selection.model_id == "cloud"
    assert selection.is_local is False
    assert selection.fallback == "llama3"


def test_cloud_fallback_is_qwen_when_llama_disabled(monkeypatch):
    orch = _orchestrator(monkeypatch, llama=False, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.9})
    assert selection.model_id == "cloud"
    assert selection.fallback == "qwen"


def test_high_complexity_uses_gpt_when_no_cloud_endpoint(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=False)
    selection = orch.select({"complexity": 0.9})
    assert selection.model_id == "gpt"
    assert selection.is_local is False
    assert selection.fallback == "qwen"


def test_high_complexity_without_remote_providers_falls_back_local(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=False, cloud=False)
    selection = orch.select({"complexity": 0.99})
    assert selection.model_id == "qwen"
    assert selection.reason == "fallback to local (complexity=0.99)"


# ── Safety and resource gates ─────────────────────────────────────────────────


def test_high_safety_blocks_remote_escalation(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.95, "safety_level": "high"})
    assert selection.model_id == "qwen"
    assert selection.is_local is True


def test_resource_pressure_prefers_qwen_regardless_of_complexity(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=True, cloud=True, prefer_qwen=True)
    selection = orch.select({"complexity": 0.95, "intent": "conversational"})
    assert selection.model_id == "qwen"
    assert selection.reason == "test-rec"


def test_missing_provider_flags_never_claim_remote_availability(monkeypatch):
    orch = _orchestrator(monkeypatch, gpt=False, cloud=False, llama=False)
    status = orch.status()
    assert status["available_models"] == {
        "qwen": True,
        "llama3": False,
        "gpt": False,
        "cloud": False,
        "tft": True,
        "native": True,
    }


# ── Fail-safe and determinism ─────────────────────────────────────────────────


def test_disabled_orchestrator_returns_qwen_with_reason(monkeypatch):
    orch = _orchestrator(monkeypatch, enabled=False, gpt=True, cloud=True)
    selection = orch.select({"complexity": 0.99})
    assert selection.model_id == "qwen"
    assert selection.reason == "orchestrator disabled"


def test_selection_errors_fail_closed_to_local_model(monkeypatch):
    orch = _orchestrator(monkeypatch)
    monkeypatch.setattr(orch, "_get_resource_rec", lambda: _BrokenRec())
    selection = orch.select({"complexity": 0.9})
    assert selection.model_id == "qwen"
    assert selection.reason.startswith("error: ")
    assert selection.fallback == "qwen"


def test_selection_is_deterministic_for_identical_tasks(monkeypatch):
    tasks = [
        {"complexity": 0.2},
        {"complexity": 0.6},
        {"complexity": 0.9},
        {"intent": "reasoning"},
        {"requires_forecast": True},
    ]
    first = _orchestrator(monkeypatch)
    second = _orchestrator(monkeypatch)
    for task in tasks:
        assert first.select(dict(task)) == second.select(dict(task))
        assert first.select(dict(task)).model_id == first.select(dict(task)).model_id


def test_selection_counters_track_per_model_usage(monkeypatch):
    orch = _orchestrator(monkeypatch)
    orch.select({"complexity": 0.2})
    orch.select({"complexity": 0.2})
    orch.select({"complexity": 0.6})
    status = orch.status()
    assert status["selection_count"] == 3
    assert status["model_usage"] == {"qwen": 2, "llama3": 1}


def test_selection_serialises_to_documented_shape(monkeypatch):
    orch = _orchestrator(monkeypatch)
    payload = orch.select({"complexity": 0.6}).to_dict()
    assert set(payload) == {
        "model_id",
        "display_name",
        "reason",
        "fallback",
        "is_local",
        "max_tokens",
    }
    assert payload["model_id"] == "llama3"
    assert payload["display_name"] == "Llama 3.2 1B"


def test_singleton_returns_same_instance():
    assert mo.get_model_orchestrator() is mo.get_model_orchestrator()
