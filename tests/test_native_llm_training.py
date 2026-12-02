"""Native parameter introspection, checkpoint integrity and bounded adaptation.

Everything here is pure computation on a tiny configuration or under
``tmp_path``: no live memory file, no broker state and no model directory is
touched. The forward pass is already covered by
``test_native_llm_architecture.py``; this file covers the *audit and adaptation*
layer added on top of it.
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
    default_config_path,
)
from modules.native_llm.parameters import (
    BIAS,
    NORM_SCALE,
    summarize_parameter_counts,
)
from modules.native_llm.pipeline import (
    EMBEDDING_DIM,
    PREPROCESSING_VERSION,
    PROPOSAL_CONTRACT,
    NativeLLMPipeline,
    RecordingMemoryPort,
)
from modules.native_llm.training import (
    TRAINING_CONTRACT,
    TrainingConfig,
    apply_update,
    clip_gradients,
    contrastive_loss,
    cross_entropy_loss,
    default_training_config,
    frozen_parameter_names,
    gradient_norm,
    mse_loss,
    parameter_norm_audit,
    verify_checkpoint,
)
from modules.native_llm.weights import WeightIntegrityError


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


def small_parameters(**overrides) -> NativeParameterSet:
    return build_parameters(small_config(**overrides), seed=1)


# ── Training configuration ────────────────────────────────────────────────────


def test_shipped_training_block_is_a_bounded_configuration():
    config = default_training_config()

    assert config.contract == TRAINING_CONTRACT
    assert config.learning_rate == pytest.approx(0.01)
    assert config.max_gradient_norm == pytest.approx(5.0)
    assert config.steps_per_call == 1
    assert config.frozen_roles == ("embedding",)


def test_training_config_round_trips_through_dict():
    config = TrainingConfig(learning_rate=0.05, max_gradient_norm=2.0, frozen_roles=("lm_head",))

    assert TrainingConfig.from_dict(config.to_dict()) == config


@pytest.mark.parametrize(
    "overrides",
    [
        {"learning_rate": 0.0},
        {"learning_rate": -0.1},
        {"learning_rate": float("nan")},
        {"max_gradient_norm": 0.0},
        {"max_gradient_norm": float("inf")},
        {"steps_per_call": 0},
        {"temperature": 0.0},
    ],
)
def test_training_config_rejects_out_of_range_values(overrides):
    with pytest.raises(ValueError):
        TrainingConfig(**overrides)


def test_training_config_falls_back_for_a_missing_or_malformed_file(tmp_path):
    assert default_training_config(tmp_path / "absent.json") == TrainingConfig()

    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert default_training_config(broken) == TrainingConfig()


def test_training_config_reads_the_training_block(tmp_path):
    payload = {
        "native_model": {"hidden_dim": 32},
        "training": {"learning_rate": 0.02, "max_gradient_norm": 1.5, "frozen_roles": ["mlp_down"]},
    }
    path = tmp_path / "arch.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    config = default_training_config(path)

    assert config.learning_rate == pytest.approx(0.02)
    assert config.max_gradient_norm == pytest.approx(1.5)
    assert config.frozen_roles == ("mlp_down",)


# ── Losses ────────────────────────────────────────────────────────────────────


def test_mse_loss_is_zero_for_identical_vectors():
    report = mse_loss([1.0, 2.0, 3.0], [1.0, 2.0, 3.0])

    assert report.value == 0.0
    assert report.samples == 3
    assert report.to_dict()["kind"] == "mse"


def test_mse_loss_matches_hand_computation():
    assert mse_loss([0.0, 0.0], [1.0, 3.0]).value == pytest.approx(5.0)


def test_mse_loss_rejects_shape_mismatch_and_non_finite_inputs():
    with pytest.raises(ValueError, match="same shape"):
        mse_loss([0.0, 1.0], [0.0])
    with pytest.raises(ValueError, match="non-finite"):
        mse_loss([0.0, 1.0], [0.0, float("nan")])
    with pytest.raises(ValueError, match="must not be empty"):
        mse_loss([], [])


def test_cross_entropy_prefers_the_correct_class():
    logits = [0.1, 4.0, 0.2]

    correct = cross_entropy_loss(logits, 1)
    wrong = cross_entropy_loss(logits, 0)

    assert 0.0 <= correct.value < wrong.value


def test_cross_entropy_is_numerically_stable_for_large_logits():
    report = cross_entropy_loss([1e6, 1e6 + 1.0], 1)

    assert np.isfinite(report.value)
    assert report.value == pytest.approx(np.log1p(np.exp(-1.0)), rel=1e-6)


def test_cross_entropy_rejects_an_out_of_range_target():
    with pytest.raises(ValueError, match="outside the logit range"):
        cross_entropy_loss([0.0, 1.0], 2)


def test_contrastive_loss_rewards_the_aligned_candidate():
    anchor = [1.0, 0.0, 0.0]
    candidates = [[1.0, 0.0, 0.0], [0.0, 1.0, 0.0]]

    aligned = contrastive_loss(anchor, candidates, target_index=0)
    misaligned = contrastive_loss(anchor, candidates, target_index=1)

    assert aligned.value < misaligned.value
    assert aligned.samples == 2


def test_contrastive_loss_rejects_degenerate_inputs():
    anchor = [1.0, 0.0]
    with pytest.raises(ValueError, match="non-zero finite norm"):
        contrastive_loss(anchor, [[0.0, 0.0]])
    with pytest.raises(ValueError, match="share a dimension"):
        contrastive_loss(anchor, [[1.0, 0.0, 0.0]])
    with pytest.raises(ValueError, match="temperature"):
        contrastive_loss(anchor, [[1.0, 0.0]], temperature=0.0)


# ── Gradients ─────────────────────────────────────────────────────────────────


def test_gradient_norm_is_the_global_l2_norm():
    gradients = {"a": np.array([3.0, 0.0]), "b": np.array([[4.0]])}

    assert gradient_norm(gradients) == pytest.approx(5.0)


def test_gradient_norm_rejects_non_finite_entries():
    with pytest.raises(ValueError, match="non-finite"):
        gradient_norm({"a": np.array([float("inf")])})


def test_clip_gradients_scales_down_to_the_cap():
    gradients = {"w": np.array([30.0, 40.0])}

    clipped, report = clip_gradients(gradients, max_norm=5.0)

    assert report.clipped is True
    assert report.original_norm == pytest.approx(50.0)
    assert report.applied_norm == pytest.approx(5.0)
    assert gradient_norm(clipped) == pytest.approx(5.0)


def test_clip_gradients_leaves_small_gradients_untouched():
    original = {"w": np.array([1.0, 1.0])}

    clipped, report = clip_gradients(original, max_norm=5.0)

    assert report.clipped is False
    assert report.scale == 1.0
    assert np.array_equal(clipped["w"], original["w"])


def test_clip_gradients_rejects_an_invalid_cap():
    with pytest.raises(ValueError, match="max_norm"):
        clip_gradients({"w": np.array([1.0])}, max_norm=0.0)


# ── Parameter / weight introspection ─────────────────────────────────────────


def test_parameter_counts_partition_the_layout():
    group = build_parameter_specs(small_config())
    summary = summarize_parameter_counts(group)

    assert summary["total_params"] == group.total_numel
    assert summary["trainable_params"] + summary["frozen_params"] == summary["total_params"]
    assert sum(summary["by_kind"].values()) == summary["total_params"]
    assert sum(summary["by_role"].values()) == summary["total_params"]
    assert summary["by_kind"][BIAS] > 0
    assert summary["by_kind"][NORM_SCALE] > 0
    assert summary["storage_bytes"] > 0


def test_parameter_group_separates_trainable_and_frozen_elements():
    group = build_parameter_specs(small_config())

    assert group.trainable_numel == group.total_numel
    assert group.frozen_numel == 0
    assert group.summary()["parameter_count"] == len(group)


def test_parameter_set_summary_matches_the_specification():
    parameters = small_parameters()
    summary = parameters.summary()

    assert summary["model_id"] == "niblit-native-llm-v1"
    assert summary["fingerprint"] == parameters.fingerprint()
    assert summary["weights"]["tensors"] == summary["weights"]["declared_tensors"]
    assert summary["biases"]["blocks"] == len(parameters.biases)
    assert summary["parameters"]["total_params"] == small_config().parameter_count
    assert summary["routing"]["within_caps"] is True
    assert len(summary["routing"]["domains"]) == 2


def test_trainable_names_cover_the_declared_parameters():
    parameters = small_parameters()

    assert "embedding.weight" in parameters.trainable_names
    assert "layers.0.attn.qkv.bias" in parameters.trainable_names
    assert len(parameters.trainable_names) == len(build_parameter_specs(parameters.config))


def test_weight_digest_is_stable_and_changes_with_the_seed():
    first = small_parameters().weights.digest()

    assert first == small_parameters().weights.digest()
    assert first != build_parameters(small_config(), seed=99).weights.digest()


def test_weight_store_strict_verification_detects_mutation():
    store = small_parameters().weights
    store.verify_strict()

    store.get("embedding.weight")[0, 0] += 1.0
    with pytest.raises(WeightIntegrityError, match="mutated"):
        store.verify_strict()


def test_weight_subset_copies_only_the_requested_tensors():
    store = small_parameters().weights

    subset = store.subset(["lm_head.weight"])

    assert subset.names == ["lm_head.weight"]
    assert np.array_equal(subset.get("lm_head.weight"), store.get("lm_head.weight"))


def test_parameter_norm_audit_reports_roles_and_identity():
    parameters = small_parameters()

    audit = parameter_norm_audit(parameters)

    assert audit["contract"] == TRAINING_CONTRACT
    assert audit["fingerprint"] == parameters.fingerprint()
    assert audit["total_norm"] > 0
    assert "lm_head" in audit["by_role"]
    assert audit["largest_tensor"]["name"]
    assert audit["parameters"]["total_params"] == small_config().parameter_count
    assert audit["routing"]["within_caps"] is True


# ── Bounded adaptation ───────────────────────────────────────────────────────


def test_frozen_parameter_names_resolves_roles():
    parameters = small_parameters()

    assert frozen_parameter_names(parameters, ["embedding"]) == ("embedding.weight",)
    assert frozen_parameter_names(parameters, []) == ()


def test_apply_update_moves_only_eligible_weights():
    parameters = small_parameters()
    before = parameters.weights.get("lm_head.weight").copy()
    gradient = np.ones_like(before)

    report = apply_update(
        parameters,
        {"lm_head.weight": gradient, "embedding.weight": np.zeros_like(before)},
        learning_rate=0.5,
        # Well above the gradient norm, so this test measures the step itself
        # rather than the clip (which has its own coverage below).
        max_norm=1000.0,
        frozen=("embedding.weight",),
    )

    assert report.applied == ("lm_head.weight",)
    assert report.skipped_frozen == ("embedding.weight",)
    assert report.clip.clipped is False
    assert report.changed is True
    np.testing.assert_allclose(
        parameters.weights.get("lm_head.weight"), before - 0.5, atol=1e-5
    )
    assert all(parameters.weights.verify().values())


def test_apply_update_refuses_bias_and_norm_blocks():
    parameters = small_parameters()
    fingerprint = parameters.fingerprint()

    report = apply_update(
        parameters,
        {"layers.0.norm1.scale": np.ones(32)},
        learning_rate=0.1,
        max_norm=10.0,
    )

    assert report.applied == ()
    assert report.skipped_non_weight == ("layers.0.norm1.scale",)
    assert report.changed is False
    assert parameters.fingerprint() == fingerprint


def test_apply_update_reports_unknown_parameter_names():
    report = apply_update(small_parameters(), {"mystery.weight": np.ones(4)})

    assert report.skipped_unknown == ("mystery.weight",)
    assert report.applied == ()


def test_apply_update_clips_the_global_norm_and_stays_finite():
    parameters = small_parameters()
    gradient = np.full_like(parameters.weights.get("lm_head.weight"), 1e6)

    report = apply_update(
        parameters,
        {"lm_head.weight": gradient},
        learning_rate=0.01,
        max_norm=1.0,
    )

    assert report.clip.clipped is True
    assert report.clip.applied_norm == pytest.approx(1.0)
    assert np.all(np.isfinite(parameters.weights.get("lm_head.weight")))
    assert all(parameters.weights.verify().values())


def test_apply_update_rejects_a_shape_mismatch():
    parameters = small_parameters()

    with pytest.raises(ValueError, match="does not match weight"):
        apply_update(parameters, {"lm_head.weight": np.zeros((2, 2))})


def test_apply_update_rejects_a_non_finite_gradient():
    parameters = small_parameters()

    with pytest.raises(ValueError, match="non-finite"):
        apply_update(parameters, {"lm_head.weight": np.array([[float("nan")]] * 512)})


def test_verify_checkpoint_round_trips_and_detects_corruption(tmp_path):
    parameters = small_parameters()
    target = tmp_path / "checkpoint"
    parameters.save(target)

    report = verify_checkpoint(target)

    assert report["intact"] is True
    assert report["fingerprint"] == parameters.fingerprint()
    assert report["tensors"] == len(parameters.weights.records())

    manifest = json.loads((target / "weights" / "manifest.json").read_text(encoding="utf-8"))
    blob = target / "weights" / "blobs" / manifest["tensors"][0]["blob"]
    blob.write_bytes(b"\x00" * 16)
    with pytest.raises(WeightIntegrityError):
        verify_checkpoint(target)


# ── Cloud-facing index payload ───────────────────────────────────────────────


def test_index_payload_carries_provenance_and_the_vector():
    pipeline = NativeLLMPipeline(small_config(), memory_port=RecordingMemoryPort())
    proposal = pipeline.propose_derivative("bounded adaptation note", domain="memory")

    payload = proposal.to_index_payload()

    assert payload["contract"] == PROPOSAL_CONTRACT
    assert payload["authority"] == "niblit-core"
    assert payload["derived"] is True
    assert payload["source_doc_id"] == payload["doc_id"]
    assert payload["doc_id"].startswith("mem-")
    assert len(payload["text_sha256"]) == 64
    assert len(payload["vector"]) == EMBEDDING_DIM
    assert all(isinstance(value, float) for value in payload["vector"])
    assert payload["vector_norm"] == pytest.approx(1.0, abs=1e-9)
    assert payload["embedding"]["dim"] == EMBEDDING_DIM
    assert payload["embedding"]["preprocessing_version"] == PREPROCESSING_VERSION
    assert payload["embedding"]["fallback"] is True


def test_summary_payload_stays_separate_from_the_transfer_payload():
    pipeline = NativeLLMPipeline(small_config(), memory_port=RecordingMemoryPort())
    proposal = pipeline.propose("a short note")

    assert "vector" not in proposal.to_dict()
    assert len(proposal.to_index_payload()["vector"]) == EMBEDDING_DIM


def test_index_payload_vector_matches_the_deterministic_embedder():
    pipeline = NativeLLMPipeline(small_config(), memory_port=RecordingMemoryPort())
    text = "same text, same vector"

    first = pipeline.propose_derivative(text).to_index_payload()["vector"]
    second = pipeline.propose_derivative(text).to_index_payload()["vector"]

    assert first == second
