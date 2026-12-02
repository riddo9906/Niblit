"""Opt-in bounded adaptation batching on :class:`NativeLLMPipeline`.

Adaptation is off unless the architecture profile enables it: a pipeline that was
only constructed can tokenise, score and propose, but cannot move a weight. When
it is enabled, the budget is bounded by ``MAX_STEPS_PER_CALL``, the report is the
same :class:`AdaptationReport` the training layer produces, and the
6,855,168-parameter / 63-tensor shipped baseline survives every step.

Every test runs on a tiny configuration or under ``tmp_path``; nothing here
touches ``niblit_memory.json``, ``memory_intel``, broker state or a model
directory.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from modules.native_llm.model import NativeLLMConfig, NativeParameterSet, build_parameters
from modules.native_llm.pipeline import (
    MAX_ADAPTATION_HISTORY,
    PIPELINE_ADAPTATION_CONTRACT,
    AdaptationDisabled,
    NativeLLMPipeline,
    PipelineAdaptation,
    RecordingMemoryPort,
    default_pipeline_adaptation,
)
from modules.native_llm.training import MAX_STEPS_PER_CALL, TrainingConfig

TARGET = "lm_head.weight"
# Declared layout: weights plus immutable bias/norm calibration. The weight
# store holds fewer elements, because calibration never enters it.
BASELINE_PARAMETERS = 6_855_168
BASELINE_WEIGHT_PARAMETERS = 6_833_152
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


def small_parameters() -> NativeParameterSet:
    return build_parameters(small_config(), seed=1)


def enabled_pipeline(**policy) -> NativeLLMPipeline:
    options = {"enabled": True}
    options.update(policy)
    return NativeLLMPipeline(
        small_config(),
        parameters=small_parameters(),
        memory_port=RecordingMemoryPort(),
        adaptation=PipelineAdaptation(**options),
    )


def samples(parameters: NativeParameterSet, count: int, *, name: str = TARGET,
            gradient: float = 0.25, loss: float = 0.5):
    shape = parameters.weights.get(name).shape
    return [
        (loss - index * 0.01, {name: np.full(shape, gradient, dtype="float64")})
        for index in range(count)
    ]


# ── Policy ────────────────────────────────────────────────────────────────────


def test_adaptation_is_disabled_by_default():
    pipeline = NativeLLMPipeline(
        small_config(), parameters=small_parameters(), memory_port=RecordingMemoryPort()
    )
    fingerprint = pipeline.parameters.fingerprint()

    assert pipeline.adaptation.enabled is False
    assert pipeline.adaptation.to_dict()["ceiling"] == MAX_STEPS_PER_CALL
    with pytest.raises(AdaptationDisabled, match="disabled"):
        pipeline.adapt(samples(pipeline.parameters, 1))
    assert pipeline.parameters.fingerprint() == fingerprint
    assert pipeline.adaptation_summary()["runs"] == 0


def test_shipped_profile_declares_a_disabled_bounded_policy():
    policy = default_pipeline_adaptation()

    assert policy.enabled is False
    assert policy.default_steps == 4
    assert policy.max_steps_per_call == MAX_STEPS_PER_CALL
    assert policy.record_history is True
    assert policy.to_dict()["contract"] == PIPELINE_ADAPTATION_CONTRACT


def test_policy_falls_back_to_the_safe_default_for_bad_input(tmp_path):
    assert default_pipeline_adaptation(tmp_path / "absent.json") == PipelineAdaptation()

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert default_pipeline_adaptation(broken) == PipelineAdaptation()

    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps({"pipeline_adaptation": {"default_steps": 0}}), encoding="utf-8")
    assert default_pipeline_adaptation(invalid).enabled is False


def test_policy_reads_the_pipeline_adaptation_block(tmp_path):
    path = tmp_path / "arch.json"
    path.write_text(
        json.dumps(
            {
                "pipeline_adaptation": {
                    "enabled": True,
                    "default_steps": 2,
                    "max_steps_per_call": 8,
                    "record_history": False,
                }
            }
        ),
        encoding="utf-8",
    )

    policy = default_pipeline_adaptation(path)

    assert policy.enabled is True
    assert policy.default_steps == 2
    assert policy.max_steps_per_call == 8
    assert policy.record_history is False


@pytest.mark.parametrize(
    "overrides",
    [
        {"default_steps": 0},
        {"default_steps": -1},
        {"default_steps": True},
        {"default_steps": 1.5},
        {"max_steps_per_call": 0},
        {"max_steps_per_call": MAX_STEPS_PER_CALL + 1},
        {"default_steps": 5, "max_steps_per_call": 4},
    ],
)
def test_policy_rejects_out_of_range_budgets(overrides):
    with pytest.raises(ValueError):
        PipelineAdaptation(**overrides)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (True, True),
        (False, False),
        ("true", True),
        ("false", False),
        ("1", True),
        ("0", False),
        (1, True),
        (0, False),
        (None, False),
    ],
)
def test_the_opt_in_flag_is_parsed_strictly(raw, expected):
    # ``bool("false")`` is True; an opt-in switch must not fail open.
    policy = PipelineAdaptation.from_dict({"pipeline_adaptation": {"enabled": raw}})

    assert policy.enabled is expected


# ── Bounded batches ───────────────────────────────────────────────────────────


def test_enabled_adaptation_runs_the_configured_default_budget():
    pipeline = enabled_pipeline(default_steps=3)

    report = pipeline.adapt(samples(pipeline.parameters, 3))

    assert report.requested_steps == 3
    assert report.completed_steps == 3
    assert report.changed is True
    assert report.loss_trajectory[0] == pytest.approx(0.5)


def test_a_caller_cannot_exceed_the_profile_ceiling():
    pipeline = enabled_pipeline(default_steps=2, max_steps_per_call=4)
    fingerprint = pipeline.parameters.fingerprint()

    with pytest.raises(ValueError, match="bounded maximum \\(4\\)"):
        pipeline.adapt(samples(pipeline.parameters, 8), steps=5)

    assert pipeline.parameters.fingerprint() == fingerprint


def test_a_short_sample_sequence_is_refused_before_any_mutation():
    pipeline = enabled_pipeline(default_steps=2)
    fingerprint = pipeline.parameters.fingerprint()

    with pytest.raises(ValueError, match="supplied adaptation samples"):
        pipeline.adapt(samples(pipeline.parameters, 1))

    assert pipeline.parameters.fingerprint() == fingerprint


@pytest.mark.parametrize("steps", [0, -1, True, "2"])
def test_a_requested_step_budget_must_be_a_positive_integer(steps):
    pipeline = enabled_pipeline()

    with pytest.raises(ValueError, match="positive integer"):
        pipeline.adapt(lambda index: None, steps=steps)


def test_a_callable_step_source_is_supported():
    pipeline = enabled_pipeline()
    shape = pipeline.parameters.weights.get(TARGET).shape

    report = pipeline.adapt(
        lambda index: (0.4, {TARGET: np.full(shape, 0.1, dtype="float64")}),
        steps=2,
    )

    assert report.completed_steps == 2


def test_training_config_is_narrowed_to_the_profile_ceiling():
    pipeline = enabled_pipeline(default_steps=2, max_steps_per_call=8)

    config = pipeline.training_config()

    assert config.max_steps_per_call == 8
    assert config.steps_per_call == 2
    assert config.learning_rate == pytest.approx(0.01)
    assert config.max_gradient_norm == pytest.approx(5.0)


def test_an_explicit_training_config_overrides_the_profile_budget():
    pipeline = enabled_pipeline(default_steps=2)
    shape = pipeline.parameters.weights.get(TARGET).shape
    config = TrainingConfig(learning_rate=0.5, max_gradient_norm=1000.0, max_steps_per_call=4)

    report = pipeline.adapt(
        lambda index: (0.1, {TARGET: np.full(shape, 1.0, dtype="float64")}),
        steps=1,
        config=config,
    )

    assert report.history[0].loss == pytest.approx(0.1)
    assert report.changed is True


# ── Boundaries ────────────────────────────────────────────────────────────────


def test_bias_and_norm_blocks_survive_adaptation():
    pipeline = enabled_pipeline()
    parameters = pipeline.parameters
    digest_before = parameters.weights.digest()
    bias_fingerprint = parameters.fingerprint()

    report = pipeline.adapt(
        lambda index: (0.2, {"layers.0.norm1.scale": np.ones(32, dtype="float64")}),
        steps=1,
    )

    assert report.history[0].applied == ()
    assert report.changed is False
    assert parameters.weights.digest() == digest_before
    assert parameters.fingerprint() == bias_fingerprint


def test_frozen_roles_from_the_profile_are_honoured():
    pipeline = enabled_pipeline()
    parameters = pipeline.parameters
    target = "embedding.weight"
    before = parameters.weights.get(target).copy()

    report = pipeline.adapt(lambda index: (0.2, {target: np.ones(before.shape)}), steps=1)

    assert target not in report.history[0].applied
    assert np.array_equal(parameters.weights.get(target), before)
    assert report.changed is False


def test_the_norm_clip_applies_to_every_batch_step():
    pipeline = enabled_pipeline()
    shape = pipeline.parameters.weights.get(TARGET).shape
    config = TrainingConfig(max_gradient_norm=0.5, max_steps_per_call=4)

    report = pipeline.adapt(
        lambda index: (0.1, {TARGET: np.full(shape, 1000.0, dtype="float64")}),
        steps=2,
        config=config,
    )

    for step in report.history:
        assert step.grad_norm_after <= 0.5 + 1e-9
        assert step.grad_norm_before > step.grad_norm_after


def test_adaptation_never_writes_to_the_memory_port():
    pipeline = enabled_pipeline()

    pipeline.adapt(samples(pipeline.parameters, 1))

    assert len(pipeline.memory_port) == 0


def test_the_shipped_baseline_layout_survives_adaptation():
    pipeline = NativeLLMPipeline(
        adaptation=PipelineAdaptation(enabled=True, default_steps=1),
    )
    shape = pipeline.parameters.weights.get(TARGET).shape

    report = pipeline.adapt(
        lambda index: (0.1, {TARGET: np.full(shape, 0.05, dtype="float64")}), steps=1
    )

    summary = pipeline.parameters.summary()
    assert report.changed is True
    assert summary["parameters"]["total_params"] == BASELINE_PARAMETERS
    assert summary["parameters"]["parameter_count"] == BASELINE_SPECS
    assert summary["parameters"]["apply_update_eligible_params"] == BASELINE_WEIGHT_PARAMETERS
    assert pipeline.parameters.parameter_count == BASELINE_WEIGHT_PARAMETERS
    assert summary["weights"]["tensors"] == summary["weights"]["declared_tensors"]


# ── Returned summary ──────────────────────────────────────────────────────────


def test_history_records_each_completed_batch():
    pipeline = enabled_pipeline(default_steps=2)

    pipeline.adapt(samples(pipeline.parameters, 2))

    summary = pipeline.adaptation_summary()

    assert summary["contract"] == PIPELINE_ADAPTATION_CONTRACT
    assert summary["runs"] == 1
    assert summary["policy"]["enabled"] is True
    entry = summary["history"][0]
    assert entry["completed_steps"] == 2
    assert entry["changed"] is True
    assert len(entry["loss_trajectory"]) == 2
    assert entry["model_id"] == "niblit-native-llm-v1"
    assert entry["parameter_partition_before"]["total_params"] == pipeline.parameters.config.parameter_count
    assert entry["parameter_partition_after"] == entry["parameter_partition_before"]
    assert entry["rollback_policy"] == "restore_initial_parameters_on_error"
    assert entry["rollback_applied"] is False
    assert summary["telemetry"]["parameter_partition_after"] == entry["parameter_partition_after"]


def test_history_is_bounded_to_the_newest_runs():
    pipeline = enabled_pipeline()

    for _ in range(MAX_ADAPTATION_HISTORY + 3):
        pipeline.adapt(samples(pipeline.parameters, 1))

    summary = pipeline.adaptation_summary()

    assert summary["runs"] == MAX_ADAPTATION_HISTORY
    assert summary["max_history"] == MAX_ADAPTATION_HISTORY
    assert len(summary["history"]) == MAX_ADAPTATION_HISTORY


def test_history_is_optional():
    pipeline = enabled_pipeline(record_history=False)

    pipeline.adapt(samples(pipeline.parameters, 1))

    assert pipeline.adaptation_summary()["runs"] == 0


def test_the_report_serialises_to_json():
    pipeline = enabled_pipeline()

    report = pipeline.adapt(samples(pipeline.parameters, 1))
    payload = json.loads(json.dumps(report.to_dict()))

    assert payload["completed_steps"] == 1
    assert payload["steps"][0]["step"] == 0
    assert payload["parameter_partition"]["before"]["total_params"] == pipeline.parameters.config.parameter_count
    assert payload["rollback"]["policy"] == "restore_initial_parameters_on_error"
    assert payload["rollback"]["applied"] is False
    assert json.loads(json.dumps(pipeline.adaptation_summary()))["runs"] == 1
