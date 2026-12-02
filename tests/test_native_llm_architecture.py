"""Native parameter / weight / bias architecture tests.

Everything here is pure computation in memory or under ``tmp_path``: no live
memory file, no model directory and no network is touched. The forward-pass
tests use a deliberately tiny configuration so the suite stays fast.
"""

from __future__ import annotations

import json
import math

import numpy as np
import pytest

from modules.native_llm.biases import BiasInvariantError, BiasVector, RoutingBiasTable
from modules.native_llm.model import (
    NativeLLMConfig,
    NativeParameterSet,
    NonFiniteActivationError,
    build_parameter_specs,
    build_parameters,
    default_config_path,
)
from modules.native_llm.parameters import (
    BIAS,
    NORM_BIAS,
    NORM_SCALE,
    WEIGHT,
    ParameterGroup,
    ParameterSpec,
    parameter_bytes,
)
from modules.native_llm.pipeline import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL,
    PASSAGE_PREFIX,
    QUERY_PREFIX,
    MemoryProposal,
    NativeLLMPipeline,
    RecordingMemoryPort,
    embed_384,
    memory_doc_id,
    text_sha256,
)
from modules.native_llm.weights import (
    WeightIntegrityError,
    WeightStore,
    initialize_weights,
    tensor_sha256,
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


def small_parameters(**overrides) -> NativeParameterSet:
    return build_parameters(small_config(**overrides), seed=1)


# ── Config contract ───────────────────────────────────────────────────────────


def test_shipped_config_matches_the_blueprint():
    config = NativeLLMConfig.load(default_config_path())
    assert config.model_id == "niblit-native-llm-v1"
    assert (config.hidden_dim, config.num_layers, config.num_heads, config.ffn_dim) == (256, 4, 4, 512)
    assert config.vocab_size == 8192
    assert config.head_dim == 64
    assert config.verify_sha256 is True
    assert config.separate_biases is True
    assert config.projection_biases is True
    assert config.norm_biases is True
    assert config.routing_bias_cap == 0.25
    assert config.routing_domains == ("general", "trading", "memory", "forensics")


def test_config_rejects_indivisible_head_count():
    with pytest.raises(ValueError, match="divisible"):
        NativeLLMConfig(hidden_dim=30, num_heads=4)


def test_config_rejects_unknown_dtype_and_bad_cap():
    with pytest.raises(ValueError, match="dtype"):
        NativeLLMConfig(dtype="int4")
    with pytest.raises(ValueError, match="routing_bias_cap"):
        NativeLLMConfig(routing_bias_cap=-0.1)


def test_config_round_trips_through_dict():
    config = small_config()
    assert NativeLLMConfig.from_dict(config.to_dict()) == config


# ── Parameter registry ────────────────────────────────────────────────────────


def test_parameter_spec_counts_elements_and_storage():
    weight = ParameterSpec("w", (4, 8), WEIGHT)
    vector = ParameterSpec("b", (8,), BIAS)
    quantized = ParameterSpec("q", (32, 8), WEIGHT, dtype="q4_k_m")

    assert weight.numel == 32
    assert weight.storage_bytes == 128
    assert vector.numel == 8
    assert vector.storage_bytes == 32
    assert parameter_bytes(32, "q4_k_m") == 18
    assert quantized.storage_bytes == 144


def test_parameter_spec_rejects_invalid_contracts():
    with pytest.raises(ValueError, match="dimension"):
        ParameterSpec("w", (0, 4), WEIGHT)
    with pytest.raises(ValueError, match="vector"):
        ParameterSpec("b", (4, 4), BIAS)
    with pytest.raises(ValueError, match="rank 2"):
        ParameterSpec("w", (4,), WEIGHT)
    with pytest.raises(ValueError, match="kind"):
        ParameterSpec("w", (4, 4), "scalar")
    with pytest.raises(ValueError, match="role"):
        ParameterSpec("w", (4, 4), WEIGHT, "not_a_role")
    with pytest.raises(ValueError, match="dtype"):
        ParameterSpec("w", (4, 4), WEIGHT, dtype="int4")
    with pytest.raises(ValueError, match="init"):
        ParameterSpec("w", (4, 4), WEIGHT, init="magic")


def test_parameter_group_rejects_duplicates_and_indexes_roles():
    group = build_parameter_specs(small_config())

    assert len(group.by_role("attention_qkv")) == 4  # weight + bias per layer
    assert len(group.by_kind(NORM_SCALE)) == 5  # 2 per layer + final norm
    assert len(group.by_kind(BIAS)) == 11  # 5 projection biases x 2 layers + lm_head
    assert "layers.1.mlp.down.weight" in group
    assert group.total_numel == sum(spec.numel for spec in group)

    with pytest.raises(ValueError, match="duplicate"):
        ParameterGroup([ParameterSpec("w", (2, 2)), ParameterSpec("w", (2, 2))])


def test_disabling_bias_blocks_removes_the_specs():
    group = build_parameter_specs(small_config(projection_biases=False, norm_biases=False))
    assert group.by_kind(BIAS) == []
    assert group.by_kind(NORM_BIAS) == []
    assert group.by_kind(NORM_SCALE)  # scale is structural, never optional


# ── Weights ───────────────────────────────────────────────────────────────────


def test_weight_initialisation_is_deterministic_and_seed_sensitive():
    group = build_parameter_specs(small_config())
    first = initialize_weights(group, seed=7)
    second = initialize_weights(group, seed=7)
    other = initialize_weights(group, seed=8)

    for name in first.records():
        assert np.array_equal(first.get(name), second.get(name))
    assert not np.array_equal(
        first.get("embedding.weight"), other.get("embedding.weight")
    )


def test_weight_initialisation_is_finite_and_scaled():
    store = initialize_weights(build_parameter_specs(small_config()), seed=3)
    for name in store.records():
        tensor = store.get(name)
        assert np.all(np.isfinite(tensor))
        assert float(np.max(np.abs(tensor))) < 1.0


def test_weight_store_detects_in_memory_tampering():
    store = WeightStore()
    store.put("w", np.arange(6, dtype="float32").reshape(2, 3))
    assert all(store.verify().values())

    store.get("w")[0, 0] = 99.0
    assert store.verify()["w"] is False


def test_weight_store_rejects_non_finite_tensors():
    store = WeightStore()
    with pytest.raises(FloatingPointError, match="non-finite"):
        store.put("w", np.array([[0.0, np.nan]], dtype="float32"))


def test_weight_store_save_load_round_trip(tmp_path):
    store = initialize_weights(build_parameter_specs(small_config()), seed=5)
    manifest = store.save(tmp_path / "weights")
    assert manifest.is_file()

    loaded = WeightStore.load(tmp_path / "weights")
    assert set(loaded.records()) == set(store.records())
    for name in store.records():
        assert np.array_equal(loaded.get(name), store.get(name))
        assert loaded.records()[name].sha256 == store.records()[name].sha256


def test_weight_store_load_rejects_a_corrupt_blob(tmp_path):
    store = WeightStore()
    store.put("w", np.ones((2, 2), dtype="float32"))
    store.save(tmp_path / "weights")

    manifest = json.loads((tmp_path / "weights" / "manifest.json").read_text(encoding="utf-8"))
    blob = tmp_path / "weights" / "blobs" / manifest["tensors"][0]["blob"]
    blob.write_bytes(b"\x00" * 16)

    with pytest.raises(WeightIntegrityError, match="corrupt"):
        WeightStore.load(tmp_path / "weights")


def test_saving_weights_writes_only_inside_the_target_directory(tmp_path):
    target = tmp_path / "params"
    store = WeightStore()
    store.put("w", np.ones((2, 2), dtype="float32"))
    store.save(target)

    written = sorted(path.name for path in tmp_path.iterdir())
    assert written == ["params"]
    assert tensor_sha256(np.ones((2, 2), dtype="float32")) == store.records()["w"].sha256


# ── Biases ────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("bad", [np.nan, np.inf, -np.inf])
def test_bias_vector_rejects_non_finite_values(bad):
    with pytest.raises(BiasInvariantError, match="NaN or Inf"):
        BiasVector("b", np.array([0.0, bad]))


def test_bias_vector_rejects_wrong_rank_and_zero_size():
    with pytest.raises(BiasInvariantError, match="vector"):
        BiasVector("b", np.zeros((2, 2)))
    with pytest.raises(BiasInvariantError, match="vector"):
        BiasVector("b", np.zeros((0,)))


def test_bias_vector_is_immutable():
    vector = BiasVector.zeros("b", 4)
    with pytest.raises(ValueError):
        vector.values[0] = 1.0


def test_routing_bias_table_clamps_to_the_configured_cap():
    table = RoutingBiasTable(("general", "trading"), 4, cap=0.25)
    vector = table.set("trading", [10.0, -10.0, 0.1, -0.1])

    assert vector.peak == pytest.approx(0.25)
    assert np.all(np.abs(vector.values) <= 0.25 + 1e-12)


def test_unknown_routing_domain_resolves_to_zero_offset():
    table = RoutingBiasTable(("general",), 4, cap=0.25)
    table.set("general", [0.2, 0.2, 0.2, 0.2])

    assert np.array_equal(table.offset_for("nonexistent"), np.zeros(4))
    assert np.array_equal(table.offset_for(None), np.zeros(4))
    assert table.offset_for("general")[0] == pytest.approx(0.2)


def test_routing_bias_rejects_a_mismatched_width():
    table = RoutingBiasTable(("general",), 4, cap=0.25)
    with pytest.raises(BiasInvariantError, match="4 elements"):
        table.set("general", [0.1, 0.2])
    with pytest.raises(KeyError, match="unknown routing domain"):
        table.set("forensics", [0.1, 0.2, 0.3, 0.4])


# ── Forward pass ──────────────────────────────────────────────────────────────


def test_forward_pass_is_deterministic_and_normalised():
    params = small_parameters()
    first = params.forward([1, 2, 3], domain="general")
    second = params.forward([1, 2, 3], domain="general")

    assert np.array_equal(first.logits, second.logits)
    assert first.next_token_id == second.next_token_id
    assert first.logits.shape == (512,)
    assert float(np.sum(first.probabilities)) == pytest.approx(1.0)
    assert math.isfinite(first.attention_entropy)
    assert first.attention_entropy > 0.0
    assert first.hidden_rms > 0.0


def test_routing_bias_changes_logits_but_stays_bounded():
    params = small_parameters()
    general = params.forward([4, 5], domain="general")
    trading = params.forward([4, 5], domain="trading")

    assert not np.array_equal(general.logits, trading.logits)
    delta = np.abs(trading.logits - general.logits)
    assert float(np.max(delta)) <= params.config.routing_bias_cap + 1e-9


@pytest.mark.parametrize("tokens", [[], [512], [-1]])
def test_forward_rejects_invalid_token_ids(tokens):
    params = small_parameters()
    with pytest.raises(ValueError, match="token"):
        params.forward(tokens)


def test_forward_rejects_sequences_longer_than_the_context():
    params = small_parameters(max_seq_len=4)
    with pytest.raises(ValueError, match="max_seq_len"):
        params.forward([0, 1, 2, 3, 4])


def test_strict_finite_check_rejects_poisoned_weights():
    params = small_parameters()
    params.weights.get("embedding.weight")[0, 0] = np.inf
    with pytest.raises(NonFiniteActivationError, match="embedding"):
        params.forward([0])


def test_projection_bias_blocks_are_separate_from_weights():
    params = small_parameters()
    assert "layers.0.attn.qkv.bias" in params.biases
    assert "layers.0.norm1.scale" in params.biases
    assert not np.array_equal(
        params.biases["layers.0.norm1.scale"].values, np.zeros(32)
    )
    assert np.array_equal(params.biases["layers.0.attn.qkv.bias"].values, np.zeros(96))


def test_forward_works_when_bias_blocks_are_disabled():
    params = small_parameters(projection_biases=False, norm_biases=False)
    output = params.forward([1, 2])
    assert np.all(np.isfinite(output.logits))


def test_parameter_set_round_trips_with_identical_fingerprint(tmp_path):
    params = small_parameters()
    before = params.forward([7, 8, 9]).logits

    params.save(tmp_path / "native")
    restored = NativeParameterSet.load(tmp_path / "native")

    assert restored.config == params.config
    assert restored.fingerprint() == params.fingerprint()
    assert np.array_equal(restored.forward([7, 8, 9]).logits, before)


def test_fingerprint_changes_with_the_seed():
    assert small_parameters().fingerprint() != build_parameters(small_config(), seed=99).fingerprint()


# ── Memory provenance pipeline ────────────────────────────────────────────────


def test_text_hash_and_doc_id_are_content_bound():
    assert text_sha256("niblit") == text_sha256("niblit")
    assert text_sha256("niblit") != text_sha256("Niblit")

    doc_id = memory_doc_id("niblit")
    assert doc_id.startswith("mem-")
    assert len(doc_id) == 28
    assert int(doc_id[4:], 16) >= 0


def test_embedding_is_384d_unit_norm_and_prefix_sensitive():
    passage = embed_384("hello world", prefix=PASSAGE_PREFIX)
    query = embed_384("hello world", prefix=QUERY_PREFIX)

    assert len(passage) == EMBEDDING_DIM == 384
    assert math.isclose(sum(value * value for value in passage), 1.0, rel_tol=1e-9)
    assert passage != query

    with pytest.raises(ValueError, match="prefix"):
        embed_384("hello", prefix="doc: ")


def test_pipeline_tokenisation_is_deterministic_and_bounded():
    pipeline = NativeLLMPipeline(small_config(), seed=1)
    assert pipeline.tokenize("abc") == pipeline.tokenize("abc")
    assert pipeline.tokenize("") == [0]
    assert len(pipeline.tokenize("x" * 100)) == pipeline.config.max_seq_len
    assert all(0 <= token < pipeline.config.vocab_size for token in pipeline.tokenize("abc"))


def test_core_proposal_carries_authoritative_provenance():
    port = RecordingMemoryPort()
    pipeline = NativeLLMPipeline(small_config(), seed=1, memory_port=port)

    proposal = pipeline.propose("authoritative fact")

    assert proposal.authority == "niblit-core"
    assert proposal.derived is False
    assert proposal.source_doc_id is None
    assert proposal.doc_id == memory_doc_id("authoritative fact")
    assert proposal.text_sha256 == text_sha256("authoritative fact")
    assert port.proposals == [proposal]

    payload = proposal.to_dict()
    assert payload["embedding"]["model"] == EMBEDDING_MODEL
    assert payload["embedding"]["dim"] == 384
    assert payload["embedding"]["query_prefix"] == "query: "
    assert payload["embedding"]["passage_prefix"] == "passage: "
    assert payload["embedding"]["fallback"] is True
    assert payload["authority"] == "niblit-core"


def test_cloud_derivative_proposal_points_at_its_core_source():
    port = RecordingMemoryPort()
    pipeline = NativeLLMPipeline(small_config(), seed=1, memory_port=port)

    derivative = pipeline.propose_derivative("shared passage")

    assert derivative.derived is True
    assert derivative.authority == "niblit-core"
    assert derivative.source_doc_id == memory_doc_id("shared passage")
    assert derivative.doc_id == derivative.source_doc_id
    assert len(port) == 1


def test_proposal_rejects_invalid_provenance():
    vector = embed_384("x")
    with pytest.raises(ValueError, match="niblit-core"):
        MemoryProposal("mem-" + "a" * 24, text_sha256("x"), vector, authority="niblit-cloud")
    with pytest.raises(ValueError, match="source"):
        MemoryProposal("mem-" + "a" * 24, text_sha256("x"), vector, derived=True)
    with pytest.raises(ValueError, match="source"):
        MemoryProposal(
            "mem-" + "a" * 24, text_sha256("x"), vector, source_doc_id="mem-" + "b" * 24
        )
    with pytest.raises(ValueError, match="384"):
        MemoryProposal("mem-" + "a" * 24, text_sha256("x"), (0.0, 0.0))


def test_pipeline_score_reports_a_json_safe_summary():
    pipeline = NativeLLMPipeline(small_config(), seed=1)
    summary = pipeline.score("score me", domain="trading")

    assert summary["model_id"] == "niblit-native-llm-v1"
    assert summary["domain"] == "trading"
    assert 0 <= summary["next_token_id"] < 512
    assert len(summary["top_tokens"]) == 5
    assert summary["text_sha256"] == text_sha256("score me")
    json.dumps(summary)  # must be serialisable
