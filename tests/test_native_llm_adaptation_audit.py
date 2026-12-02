"""Persisted, auditable adaptation snapshots for :class:`NativeLLMPipeline`.

Adaptation itself is already opt-in and bounded. This layer makes the *record* of
it inspectable: a snapshot carries the policy, an aggregate and at most
``max_history_entries`` runs, and it can be written to a caller-supplied path and
read back without touching ``niblit_memory.json`` or ``memory_intel``.

Every test runs on a tiny configuration or under ``tmp_path``; nothing here
touches broker state, a model directory or the live memory authority.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from modules.native_llm import pipeline as pipeline_module
from modules.native_llm.model import NativeLLMConfig, NativeParameterSet, build_parameters
from modules.native_llm.pipeline import (
    ADAPTATION_AUDIT_CONTRACT,
    MAX_ADAPTATION_AUDIT_BYTES,
    MAX_ADAPTATION_HISTORY,
    NativeLLMPipeline,
    PipelineAdaptation,
    RecordingMemoryPort,
    default_pipeline_adaptation,
)

TARGET = "lm_head.weight"
BASELINE_PARAMETERS = 6_855_168
BASELINE_SPECS = 63


def small_config(**overrides) -> NativeLLMConfig:
    base = dict(
        hidden_dim=32,
        num_layers=2,
        num_heads=2,
        ffn_dim=64,
        vocab_size=512,
        max_seq_len=16,
        routing_domains=("general", "trading"),
    )
    base.update(overrides)
    return NativeLLMConfig(**base)


def pipeline_with(**policy) -> NativeLLMPipeline:
    options = {"enabled": True}
    options.update(policy)
    return NativeLLMPipeline(
        small_config(),
        parameters=build_parameters(small_config(), seed=1),
        memory_port=RecordingMemoryPort(),
        adaptation=PipelineAdaptation(**options),
    )


def step(pipeline: NativeLLMPipeline, *, loss: float = 0.5, gradient: float = 0.25):
    shape = pipeline.parameters.weights.get(TARGET).shape
    return (loss, {TARGET: np.full(shape, gradient, dtype="float64")})


def run(pipeline: NativeLLMPipeline, count: int = 1) -> None:
    for index in range(count):
        pipeline.adapt([step(pipeline, loss=0.5 - index * 0.01)])


# ── Policy: the history ceiling can only narrow ──────────────────────────────


def test_the_shipped_profile_bounds_history_to_the_hard_ceiling():
    policy = default_pipeline_adaptation()

    assert policy.max_history_entries == MAX_ADAPTATION_HISTORY
    assert policy.to_dict()["max_history_entries"] == MAX_ADAPTATION_HISTORY


def test_the_profile_can_narrow_the_history_ring(tmp_path):
    path = tmp_path / "arch.json"
    path.write_text(
        json.dumps({"pipeline_adaptation": {"max_history_entries": 3}}),
        encoding="utf-8",
    )

    policy = default_pipeline_adaptation(path)

    assert policy.max_history_entries == 3
    assert policy.enabled is False


@pytest.mark.parametrize("value", [0, -1, True, 1.5, MAX_ADAPTATION_HISTORY + 1])
def test_the_history_ceiling_is_validated(value):
    with pytest.raises(ValueError):
        PipelineAdaptation(max_history_entries=value)


def test_a_narrowed_ring_keeps_only_the_newest_runs():
    pipeline = pipeline_with(default_steps=1, max_history_entries=2)

    run(pipeline, 4)

    summary = pipeline.adaptation_summary()
    assert summary["max_history"] == 2
    assert summary["runs"] == 2
    assert [entry["completed_steps"] for entry in summary["history"]] == [1, 1]


# ── Telemetry is derived, never invented ────────────────────────────────────


def test_telemetry_aggregates_only_the_runs_that_were_kept():
    pipeline = pipeline_with(default_steps=2)

    pipeline.adapt([step(pipeline, loss=0.5), step(pipeline, loss=0.4)])
    telemetry = pipeline.adaptation_telemetry()

    assert telemetry["runs"] == 1
    assert telemetry["completed_steps"] == 2
    assert telemetry["changed_runs"] == 1
    assert telemetry["change_detected"] is True
    assert telemetry["first_loss"] == pytest.approx(0.5)
    assert telemetry["last_loss"] == pytest.approx(0.4)


def test_telemetry_reports_no_change_when_history_is_not_recorded():
    pipeline = pipeline_with(record_history=False)

    pipeline.adapt([step(pipeline)])
    telemetry = pipeline.adaptation_telemetry()

    assert telemetry["runs"] == 0
    assert telemetry["completed_steps"] == 0
    assert telemetry["change_detected"] is False
    assert telemetry["first_loss"] is None
    assert telemetry["last_loss"] is None


def test_telemetry_binds_the_snapshot_to_the_current_parameters():
    pipeline = pipeline_with()

    before = pipeline.adaptation_telemetry()["parameter_fingerprint"]
    pipeline.adapt([step(pipeline)])
    after = pipeline.adaptation_telemetry()["parameter_fingerprint"]

    assert before != after
    assert after == pipeline.parameters.fingerprint()


# ── Snapshot round trip ─────────────────────────────────────────────────────


def test_an_audit_snapshot_round_trips_through_a_caller_supplied_path(tmp_path):
    pipeline = pipeline_with(default_steps=2)
    pipeline.adapt([step(pipeline, loss=0.5), step(pipeline, loss=0.3)])
    target = tmp_path / "audit" / "adaptation.json"

    written = pipeline.write_adaptation_audit(target)
    loaded = NativeLLMPipeline.load_adaptation_audit(written)

    assert written == target
    assert json.loads(target.read_text(encoding="utf-8"))["contract"] == ADAPTATION_AUDIT_CONTRACT
    assert loaded["contract"] == ADAPTATION_AUDIT_CONTRACT
    assert loaded["model_id"] == pipeline.config.model_id
    assert loaded["policy"]["enabled"] is True
    assert len(loaded["history"]) == 1
    assert loaded["history"][0]["completed_steps"] == 2
    assert loaded["telemetry"]["change_detected"] is True


def test_the_snapshot_carries_no_text_or_vectors(tmp_path):
    pipeline = pipeline_with()
    pipeline.propose("a memory the model scored but must not leak")
    pipeline.adapt([step(pipeline)])

    payload = json.dumps(pipeline.adaptation_audit())

    assert "a memory the model scored" not in payload
    assert "vector" not in payload
    assert "embedding" not in payload


def test_writing_is_atomic_and_leaves_no_temporary_file(tmp_path):
    pipeline = pipeline_with()
    run(pipeline)
    target = tmp_path / "adaptation.json"

    pipeline.write_adaptation_audit(target)

    assert [path.name for path in tmp_path.iterdir()] == ["adaptation.json"]


def test_a_second_snapshot_replaces_the_first(tmp_path):
    pipeline = pipeline_with()
    run(pipeline, 1)
    target = tmp_path / "adaptation.json"
    pipeline.write_adaptation_audit(target)

    run(pipeline, 1)
    pipeline.write_adaptation_audit(target)

    assert len(NativeLLMPipeline.load_adaptation_audit(target)["history"]) == 2


# ── Fail-closed reads and writes ────────────────────────────────────────────


@pytest.mark.parametrize(
    "name", ["niblit_memory.json", "memory_intel", "memory_intel/audit.json"]
)
def test_the_memory_authority_is_never_an_audit_destination(tmp_path, name):
    pipeline = pipeline_with()

    with pytest.raises(ValueError, match="memory authority"):
        pipeline.write_adaptation_audit(tmp_path / name)


def test_an_oversized_snapshot_is_refused_before_writing(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_module, "MAX_ADAPTATION_AUDIT_BYTES", 64)
    pipeline = pipeline_with()
    target = tmp_path / "adaptation.json"

    with pytest.raises(ValueError, match="exceeds"):
        pipeline.write_adaptation_audit(target)

    assert not target.exists()


def test_an_oversized_file_is_refused_before_parsing(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline_module, "MAX_ADAPTATION_AUDIT_BYTES", 64)
    target = tmp_path / "big.json"
    target.write_text("x" * 128, encoding="utf-8")

    with pytest.raises(ValueError, match="exceeds"):
        NativeLLMPipeline.load_adaptation_audit(target)


def test_a_missing_snapshot_raises_a_clear_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        NativeLLMPipeline.load_adaptation_audit(tmp_path / "absent.json")


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "valid JSON"),
        ("[1, 2, 3]", "JSON object"),
        (json.dumps({"contract": "other/1", "history": []}), "unsupported"),
        (json.dumps({"contract": ADAPTATION_AUDIT_CONTRACT, "history": {}}), "list of objects"),
        (json.dumps({"contract": ADAPTATION_AUDIT_CONTRACT, "history": [1]}), "list of objects"),
    ],
)
def test_a_malformed_snapshot_is_refused(tmp_path, content, message):
    target = tmp_path / "malformed.json"
    target.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=message):
        NativeLLMPipeline.load_adaptation_audit(target)


# ── Restoring history ───────────────────────────────────────────────────────


def test_restoring_a_snapshot_adopts_its_newest_bounded_entries(tmp_path):
    source = pipeline_with(default_steps=1)
    run(source, 5)
    target = source.write_adaptation_audit(tmp_path / "audit.json")

    restored = pipeline_with(default_steps=1, max_history_entries=2)
    adopted = restored.restore_adaptation_history(
        NativeLLMPipeline.load_adaptation_audit(target)
    )

    assert adopted == 2
    summary = restored.adaptation_summary()
    assert summary["runs"] == 2
    # The retained entries are the newest, not the oldest.
    assert [entry["completed_steps"] for entry in summary["history"]] == [1, 1]
    assert summary["history"] == source.adaptation_summary()["history"][-2:]


def test_restoring_replaces_rather_than_duplicates():
    pipeline = pipeline_with(default_steps=1)
    run(pipeline, 3)
    snapshot = pipeline.adaptation_audit()

    adopted = pipeline.restore_adaptation_history(snapshot)

    assert adopted == 3
    assert pipeline.adaptation_summary()["runs"] == 3


def test_a_snapshot_for_another_model_is_refused():
    pipeline = pipeline_with()
    snapshot = pipeline.adaptation_audit()
    snapshot["model_id"] = "some-other-model"

    with pytest.raises(ValueError, match="some-other-model"):
        pipeline.restore_adaptation_history(snapshot)


@pytest.mark.parametrize("payload", [{}, {"contract": "other/1"}, None, []])
def test_restoring_a_foreign_document_is_refused(payload):
    with pytest.raises(ValueError):
        pipeline_with().restore_adaptation_history(payload)


# ── Baseline preservation ───────────────────────────────────────────────────


def test_persisting_telemetry_never_changes_the_parameter_layout(tmp_path):
    pipeline = NativeLLMPipeline(
        memory_port=RecordingMemoryPort(),
        adaptation=PipelineAdaptation(enabled=True, default_steps=1),
    )
    shape = pipeline.parameters.weights.get(TARGET).shape
    pipeline.adapt(lambda index: (0.1, {TARGET: np.full(shape, 0.05, dtype="float64")}))

    pipeline.write_adaptation_audit(tmp_path / "audit.json")

    summary = pipeline.parameters.summary()
    assert summary["parameters"]["total_params"] == BASELINE_PARAMETERS
    assert summary["parameters"]["parameter_count"] == BASELINE_SPECS
    assert len(pipeline.memory_port) == 0
