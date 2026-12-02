"""Weight-trainable versus calibration counts must never be conflated.

``apply_update`` writes weight tensors only; bias and norm blocks are immutable
calibration state. ``summarize_parameter_counts`` reports the *declared*
``trainable`` flag, which also covers bias and norm blocks, so the two numbers
differ by exactly the calibration elements. These tests pin that relation on a
tiny layout and on the shipped 6,855,168-parameter profile, and pin the
partition that a caller should quote when it means "what a step can change".
"""

from __future__ import annotations

import numpy as np
import pytest

from modules.native_llm.model import (
    NativeLLMConfig,
    build_parameter_specs,
    build_parameters,
    default_config_path,
)
from modules.native_llm.parameters import (
    BIAS,
    CALIBRATION_KINDS,
    NORM_BIAS,
    NORM_SCALE,
    PARTITION_CONTRACT,
    WEIGHT,
    partition_parameter_counts,
    summarize_parameter_counts,
)
from modules.native_llm.training import apply_update

BASELINE_PARAMETERS = 6_855_168
BASELINE_WEIGHT_PARAMETERS = 6_833_152
BASELINE_CALIBRATION_PARAMETERS = 22_016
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


class _Spec:
    """Minimal spec-shaped object, as an externally loaded layout would provide."""

    def __init__(self, numel: int, kind: str, trainable: bool = True) -> None:
        self.numel = numel
        self.kind = kind
        self.trainable = trainable


def _numel(group, kinds) -> int:
    return sum(spec.numel for spec in group if spec.kind in kinds)


# ── Partition arithmetic ──────────────────────────────────────────────────────


def test_partition_separates_mutable_weights_from_calibration():
    group = build_parameter_specs(small_config())

    partition = partition_parameter_counts(group)

    assert partition["total_params"] == group.total_numel
    assert partition["weight_params"] + partition["non_weight_params"] == partition["total_params"]
    assert (
        partition["weight_trainable_params"] + partition["frozen_weight_params"]
        == partition["weight_params"]
    )
    assert partition["weight_trainable_params"] == partition["apply_update_eligible_params"]
    assert partition["bias_params"] + partition["norm_params"] == partition["non_weight_params"]
    assert partition["calibration_params"] == partition["non_weight_params"]
    assert partition["weight_params"] == _numel(group, {WEIGHT})
    assert partition["calibration_params"] == _numel(group, CALIBRATION_KINDS)
    assert partition["bias_params"] == _numel(group, {BIAS})
    assert partition["norm_params"] == _numel(group, {NORM_SCALE, NORM_BIAS})


def test_summary_reports_both_counts_without_conflating_them():
    group = build_parameter_specs(small_config())

    summary = summarize_parameter_counts(group)

    assert summary["partition_contract"] == PARTITION_CONTRACT
    # Every parameter is declared trainable in this layout, but a step can only
    # move the weight tensors; the gap is exactly the calibration state.
    assert summary["trainable_params"] == summary["total_params"]
    assert summary["apply_update_eligible_params"] == summary["weight_trainable_params"]
    assert (
        summary["trainable_params"] - summary["apply_update_eligible_params"]
        == summary["calibration_params"]
    )
    assert summary["calibration_params"] > 0
    assert sum(summary["by_kind"].values()) == summary["total_params"]


def test_group_summary_and_partition_agree():
    group = build_parameter_specs(small_config())

    summary = group.summary()
    partition = group.partition()

    for key, value in partition.items():
        assert summary[key] == value


def test_the_shipped_layout_partitions_the_documented_baseline():
    config = NativeLLMConfig.load(default_config_path())
    group = build_parameter_specs(config)

    partition = partition_parameter_counts(group)

    assert partition["total_params"] == BASELINE_PARAMETERS
    assert len(group) == BASELINE_SPECS
    assert partition["apply_update_eligible_params"] == BASELINE_WEIGHT_PARAMETERS
    assert partition["calibration_params"] == BASELINE_CALIBRATION_PARAMETERS
    assert partition["weight_trainable_params"] + partition["calibration_params"] == (
        BASELINE_PARAMETERS
    )
    assert partition["unknown_kind_params"] == 0
    # The weight store holds exactly the mutable set: calibration never enters it.
    parameters = build_parameters(config, seed=42)
    assert parameters.parameter_count == partition["apply_update_eligible_params"]


def test_unknown_kinds_are_never_folded_into_a_known_bucket():
    specs = [_Spec(10, WEIGHT), _Spec(4, BIAS), _Spec(3, "mystery_lut")]

    partition = partition_parameter_counts(specs)

    assert partition["total_params"] == 17
    assert partition["weight_params"] == 10
    assert partition["non_weight_params"] == 7
    assert partition["bias_params"] == 4
    assert partition["norm_params"] == 0
    assert partition["calibration_params"] == 4
    assert partition["unknown_kind_params"] == 3


def test_frozen_weights_are_reported_separately_from_frozen_calibration():
    specs = [_Spec(10, WEIGHT, trainable=False), _Spec(5, WEIGHT), _Spec(2, NORM_SCALE)]

    partition = partition_parameter_counts(specs)

    assert partition["frozen_weight_params"] == 10
    assert partition["weight_trainable_params"] == 5
    assert partition["apply_update_eligible_params"] == 5
    assert partition["calibration_params"] == 2


def test_a_negative_element_count_is_refused():
    with pytest.raises(ValueError, match="non-negative"):
        partition_parameter_counts([_Spec(-1, WEIGHT)])


# ── Agreement with what a step actually moves ────────────────────────────────


def test_the_eligible_set_is_exactly_what_apply_update_changes():
    group = build_parameter_specs(small_config())
    parameters = build_parameters(small_config(), seed=1)
    weight_names = sorted(spec.name for spec in group if spec.kind == WEIGHT)
    non_weight = sorted(spec.name for spec in group if spec.kind != WEIGHT)
    gradients = {spec.name: np.zeros(spec.shape, dtype="float64") for spec in group}

    report = apply_update(parameters, gradients, learning_rate=0.1, max_norm=10.0)

    assert list(report.applied) == weight_names
    assert list(report.skipped_non_weight) == non_weight
    eligible = sum(spec.numel for spec in group if spec.name in set(report.applied))
    assert eligible == partition_parameter_counts(group)["apply_update_eligible_params"]
    assert all(parameters.weights.verify().values())


def test_calibration_blocks_are_untouched_by_a_full_eligibility_sweep():
    group = build_parameter_specs(small_config())
    parameters = build_parameters(small_config(), seed=1)
    fingerprint_before = parameters.fingerprint()
    gradients = {spec.name: np.zeros(spec.shape, dtype="float64") for spec in group}

    apply_update(parameters, gradients, learning_rate=0.1, max_norm=10.0)

    # Zero gradients mean no weight moved either, so the whole fingerprint must
    # be stable: the sweep proves shapes and eligibility, not motion.
    assert parameters.fingerprint() == fingerprint_before
