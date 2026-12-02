"""Bounded multi-step adaptation: step ceiling, trajectory and checkpoint audit.

Every test runs on a tiny configuration or under ``tmp_path``. Nothing here
touches ``niblit_memory.json``, ``memory_intel``, broker state or a model
directory; the only mutation is on one in-memory :class:`NativeParameterSet`.
"""

from __future__ import annotations

import json

import numpy as np
import pytest

from modules.native_llm.model import (
    NativeLLMConfig,
    NativeParameterSet,
    build_parameter_specs,
    build_parameters,
)
from modules.native_llm.parameters import BIAS, NORM_BIAS, NORM_SCALE
from modules.native_llm.weights import WeightIntegrityError
from modules.native_llm.training import (
    MAX_STEPS_PER_CALL,
    TRAINING_CONTRACT,
    StepGradients,
    TrainingConfig,
    default_training_config,
    frozen_parameter_names,
    run_adaptation_steps,
)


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


def gradient_for(parameters: NativeParameterSet, name: str, value: float):
    return np.full(parameters.weights.get(name).shape, value, dtype="float64")


# ── Configuration ─────────────────────────────────────────────────────────────


def test_default_config_has_a_bounded_step_ceiling():
    config = TrainingConfig()

    assert config.steps_per_call == 1
    assert config.max_steps_per_call == MAX_STEPS_PER_CALL
    assert MAX_STEPS_PER_CALL > 1


def test_shipped_config_declares_the_same_ceiling():
    assert default_training_config().max_steps_per_call == MAX_STEPS_PER_CALL


@pytest.mark.parametrize("value", [0, -1, True, 1.5])
def test_max_steps_per_call_must_be_a_positive_integer(value):
    with pytest.raises(ValueError):
        TrainingConfig(max_steps_per_call=value)


def test_steps_per_call_cannot_exceed_the_ceiling():
    with pytest.raises(ValueError, match="must not exceed"):
        TrainingConfig(steps_per_call=5, max_steps_per_call=4)


def test_config_round_trips_the_ceiling():
    config = TrainingConfig(steps_per_call=3, max_steps_per_call=8)

    assert TrainingConfig.from_dict(config.to_dict()) == config
    assert config.to_dict()["max_steps_per_call"] == 8


def test_config_reads_the_ceiling_from_the_training_block(tmp_path):
    path = tmp_path / "arch.json"
    path.write_text(json.dumps({"training": {"max_steps_per_call": 4}}), encoding="utf-8")

    assert default_training_config(path).max_steps_per_call == 4


# ── Step bounds ───────────────────────────────────────────────────────────────


def test_default_runs_the_configured_steps_per_call():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    config = TrainingConfig(steps_per_call=3)

    report = run_adaptation_steps(
        parameters,
        lambda i: (0.5 - i * 0.1, {name: gradient_for(parameters, name, 0.1)}),
        config=config,
    )

    assert report.requested_steps == 3
    assert report.completed_steps == 3
    assert len(report.loss_trajectory) == 3
    assert report.loss_trajectory[0] == pytest.approx(0.5)


@pytest.mark.parametrize("steps", [0, -2, True, "2", 1.0])
def test_steps_must_be_a_positive_integer(steps):
    parameters = small_parameters()

    with pytest.raises(ValueError, match="positive integer"):
        run_adaptation_steps(parameters, lambda i: None, steps=steps)


def test_steps_above_the_hard_ceiling_are_refused():
    parameters = small_parameters()

    with pytest.raises(ValueError, match="bounded maximum"):
        run_adaptation_steps(parameters, lambda i: None, steps=MAX_STEPS_PER_CALL + 1)


def test_configured_ceiling_cannot_raise_the_hard_sixteen_step_limit():
    parameters = small_parameters()
    config = TrainingConfig(max_steps_per_call=32)

    with pytest.raises(ValueError, match="bounded maximum \\(16\\)"):
        run_adaptation_steps(parameters, lambda i: None, steps=17, config=config)


def test_steps_above_the_configured_ceiling_are_refused():
    parameters = small_parameters()
    config = TrainingConfig(max_steps_per_call=4)

    with pytest.raises(ValueError, match="bounded maximum \\(4\\)"):
        run_adaptation_steps(parameters, lambda i: None, steps=5, config=config)


# ── Applied updates ───────────────────────────────────────────────────────────


def test_a_step_changes_weights_and_records_the_trajectory():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    before = parameters.weights.get(name).copy()

    report = run_adaptation_steps(
        parameters,
        lambda i: (0.25, {name: gradient_for(parameters, name, 0.5)}),
        steps=1,
    )

    assert report.changed is True
    assert report.initial_fingerprint != report.final_fingerprint
    assert report.history[0].applied == (name,)
    assert report.history[0].changed is True
    assert not np.array_equal(parameters.weights.get(name), before)


def test_summary_helpers_describe_the_trajectory():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    losses = [1.0, 0.5, 0.25]

    report = run_adaptation_steps(
        parameters,
        lambda i: (losses[i], {name: gradient_for(parameters, name, 0.1)}),
        steps=3,
    )

    assert report.initial_loss == pytest.approx(1.0)
    assert report.final_loss == pytest.approx(0.25)
    assert report.mean_loss == pytest.approx((1.0 + 0.5 + 0.25) / 3)
    assert report.to_dict()["completed_steps"] == 3


def test_the_configured_norm_clip_applies_to_every_step():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    config = TrainingConfig(max_gradient_norm=0.5)
    huge = gradient_for(parameters, name, 1000.0)

    report = run_adaptation_steps(
        parameters, lambda i: (0.1, {name: huge}), steps=2, config=config
    )

    for step in report.history:
        assert step.grad_norm_after <= 0.5 + 1e-9
        assert step.grad_norm_before > step.grad_norm_after


def test_frozen_roles_are_never_applied():
    parameters = small_parameters()
    frozen = [
        name for name in frozen_parameter_names(parameters, ("embedding",))
        if name in parameters.trainable_names
    ]
    assert frozen, "the test configuration must expose a frozen embedding weight"
    target = frozen[0]
    before = parameters.weights.get(target).copy()
    config = TrainingConfig(frozen_roles=("embedding",))

    report = run_adaptation_steps(
        parameters,
        lambda i: (0.1, {target: gradient_for(parameters, target, 1.0)}),
        steps=1,
        config=config,
    )

    assert target not in report.history[0].applied
    assert np.array_equal(parameters.weights.get(target), before)
    assert report.changed is False


def test_explicit_frozen_names_are_honoured():
    parameters = small_parameters()
    target = parameters.trainable_names[0]
    before = parameters.weights.get(target).copy()

    report = run_adaptation_steps(
        parameters,
        lambda i: (0.1, {target: gradient_for(parameters, target, 1.0)}),
        steps=1,
        frozen=(target,),
    )

    assert target not in report.history[0].applied
    assert np.array_equal(parameters.weights.get(target), before)


def test_bias_and_norm_parameters_are_never_applied():
    # Bias and norm blocks are separate calibration state, not weight tensors, so
    # a gradient aimed at one is skipped rather than mismatched against a weight
    # shape. The digest check proves no tensor moved at all.
    parameters = small_parameters()
    store_names = set(parameters.weights.records())
    specs = build_parameter_specs(parameters.config)
    non_weight = [
        spec.name for spec in specs
        if spec.kind in (BIAS, NORM_BIAS, NORM_SCALE) and spec.name not in store_names
    ]
    assert non_weight, "the test configuration must declare non-weight parameters"
    target = non_weight[0]
    digest_before = parameters.weights.digest()
    fingerprint_before = parameters.fingerprint()

    report = run_adaptation_steps(
        parameters, lambda i: (0.1, {target: np.ones(4, dtype="float64")}), steps=1
    )

    assert report.history[0].applied == ()
    assert report.changed is False
    assert parameters.fingerprint() == fingerprint_before
    assert parameters.weights.digest() == digest_before


# ── Step input shapes and refusals ────────────────────────────────────────────


def test_step_may_return_a_step_gradients_object():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    supplied = StepGradients(loss=0.2, gradients={name: gradient_for(parameters, name, 0.1)})

    report = run_adaptation_steps(parameters, lambda i: supplied, steps=1)

    assert report.history[0].loss == pytest.approx(0.2)
    assert report.history[0].applied == (name,)


def test_step_may_return_a_mapping():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    supplied = {"loss": 0.3, "gradients": {name: gradient_for(parameters, name, 0.1)}}

    report = run_adaptation_steps(parameters, lambda i: supplied, steps=1)

    assert report.completed_steps == 1


def test_an_unrecognised_step_result_is_a_type_error():
    parameters = small_parameters()

    with pytest.raises(TypeError, match="step_fn"):
        run_adaptation_steps(parameters, lambda i: 0.5, steps=1)


def test_a_non_finite_loss_aborts_before_that_step_is_applied():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    before = parameters.fingerprint()

    with pytest.raises(FloatingPointError, match="non-finite loss"):
        run_adaptation_steps(
            parameters,
            lambda i: (float("nan"), {name: gradient_for(parameters, name, 1.0)}),
            steps=1,
        )

    assert parameters.fingerprint() == before


def test_later_step_failure_rolls_back_the_entire_adaptation_call():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    before = parameters.fingerprint()
    weights_before = {key: parameters.weights.get(key).copy() for key in parameters.weights.names}

    def step(index):
        loss = 0.1 if index == 0 else float("inf")
        return loss, {name: gradient_for(parameters, name, 0.5)}

    with pytest.raises(FloatingPointError):
        run_adaptation_steps(parameters, step, steps=2)

    assert parameters.fingerprint() == before
    assert all(
        np.array_equal(parameters.weights.get(key), value)
        for key, value in weights_before.items()
    )
    assert all(parameters.weights.verify().values())


def test_step_callback_cannot_mutate_weights_outside_apply_update():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    before = parameters.fingerprint()

    def step(_index):
        parameters.weights.get(name)[0, 0] += 1.0
        return 0.1, {name: gradient_for(parameters, name, 0.1)}

    with pytest.raises(WeightIntegrityError, match="tensor mutated"):
        run_adaptation_steps(parameters, step, steps=1)

    assert parameters.fingerprint() == before
    assert all(parameters.weights.verify().values())


def test_report_contains_parameter_partition_snapshots_and_rollback_policy():
    parameters = small_parameters()
    name = parameters.trainable_names[0]
    report = run_adaptation_steps(
        parameters,
        lambda _index: (0.1, {name: gradient_for(parameters, name, 0.1)}),
        steps=1,
    )

    payload = report.to_dict()
    assert payload["parameter_partition"]["contract"]
    assert payload["parameter_partition"]["before"]["total_params"] == parameters.config.parameter_count
    assert payload["parameter_partition"]["after"] == payload["parameter_partition"]["before"]
    assert payload["rollback"]["policy"] == "restore_initial_parameters_on_error"
    assert payload["rollback"]["applied"] is False


def test_empty_gradients_are_refused():
    parameters = small_parameters()

    with pytest.raises(ValueError, match="must not be empty"):
        run_adaptation_steps(parameters, lambda i: (0.1, {}), steps=1)


def test_gradients_must_be_a_mapping():
    parameters = small_parameters()

    with pytest.raises(TypeError, match="must be a mapping"):
        run_adaptation_steps(parameters, lambda i: (0.1, [0.1, 0.2]), steps=1)


def test_non_finite_gradients_are_refused():
    parameters = small_parameters()
    name = parameters.trainable_names[0]

    with pytest.raises(ValueError, match="non-finite"):
        run_adaptation_steps(
            parameters,
            lambda i: (0.1, {name: gradient_for(parameters, name, float("nan"))}),
            steps=1,
        )


# ── Checkpoint audit ──────────────────────────────────────────────────────────


def test_checkpoint_audit_is_attached_when_requested(tmp_path):
    parameters = small_parameters()
    parameters.save(tmp_path)
    name = parameters.trainable_names[0]
    initial = parameters.fingerprint()

    report = run_adaptation_steps(
        parameters,
        lambda i: (0.1, {name: gradient_for(parameters, name, 0.5)}),
        steps=1,
        checkpoint_dir=tmp_path,
    )

    assert report.checkpoint is not None
    assert report.checkpoint["intact"] is True
    assert report.checkpoint["fingerprint"] == initial
    assert report.checkpoint["contract"] == TRAINING_CONTRACT
    assert report.to_dict()["checkpoint"]["intact"] is True


def test_no_checkpoint_audit_without_a_directory():
    parameters = small_parameters()
    name = parameters.trainable_names[0]

    report = run_adaptation_steps(
        parameters, lambda i: (0.1, {name: gradient_for(parameters, name, 0.5)}), steps=1
    )

    assert report.checkpoint is None


def test_report_serialises_to_json():
    parameters = small_parameters()
    name = parameters.trainable_names[0]

    report = run_adaptation_steps(
        parameters, lambda i: (0.1, {name: gradient_for(parameters, name, 0.5)}), steps=1
    )

    payload = json.loads(json.dumps(report.to_dict()))

    assert payload["contract"] == TRAINING_CONTRACT
    assert payload["steps"][0]["step"] == 0
