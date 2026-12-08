"""Contract tests for native paths, manifest, bridge and adaptation exposure."""

from __future__ import annotations

import json
import math
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from modules.data_paths import native_directory
from modules.native_llm.model import (
    NativeLLMConfig,
    build_parameters,
    default_config_path,
)
from modules.native_llm.pipeline import (
    MemoryBridgeError,
    MemoryProposal,
    NativeLLMPipeline,
    NativeMemoryBridge,
    RecordingMemoryPort,
    embed_384,
    memory_doc_id,
    text_sha256,
)


def shipped_config() -> NativeLLMConfig:
    return NativeLLMConfig.load(default_config_path())


def test_native_directory_defaults_to_the_workspace_root(monkeypatch):
    monkeypatch.delenv("NIBLIT_NATIVE_DIR", raising=False)
    root = native_directory()
    assert root.name == "native-model"
    assert str(root).lower().replace("/", "\\").startswith("d:\\niblitaios")


def test_native_directory_honours_an_explicit_override(monkeypatch, tmp_path):
    monkeypatch.setenv("NIBLIT_NATIVE_DIR", str(tmp_path))
    assert native_directory() == tmp_path


def test_architect_writable_path_never_falls_back_to_cwd(monkeypatch, tmp_path):
    monkeypatch.setenv("NIBLIT_NATIVE_DIR", str(tmp_path))
    monkeypatch.delenv("NIBLIT_SFT_DATASET_PATH", raising=False)
    from modules.llm_architect_engine import _writable_path

    assert _writable_path("dataset.jsonl") == tmp_path / "dataset.jsonl"
    assert _writable_path("dataset.jsonl") != Path.cwd() / "dataset.jsonl"


def test_tokenizer_default_never_uses_a_relative_directory(monkeypatch, tmp_path):
    monkeypatch.setenv("NIBLIT_NATIVE_DIR", str(tmp_path))
    monkeypatch.delenv("NIBLIT_DATA_DIR", raising=False)
    monkeypatch.delenv("NIBLIT_TOKENIZER_DIR", raising=False)
    from modules.tokenizer_trainer import _default_tokenizer_dir

    assert _default_tokenizer_dir() == tmp_path / "tokenizer"


def test_agentic_sft_export_defaults_stay_under_the_native_root(monkeypatch, tmp_path):
    monkeypatch.setenv("NIBLIT_NATIVE_DIR", str(tmp_path))
    monkeypatch.delenv("NIBLIT_AGENTIC_SFT_MESSAGES_PATH", raising=False)
    monkeypatch.delenv("NIBLIT_SFT_DATASET_PATH", raising=False)
    from modules.agentic_sft_dataset import export_agentic_sft_datasets

    summary = export_agentic_sft_datasets()
    messages_path = Path(summary["messages_jsonl"])
    legacy_path = Path(summary["legacy_jsonl"])
    assert messages_path.parent == tmp_path / "training-work"
    assert legacy_path.parent == tmp_path / "training-work"
    assert messages_path.is_file() and legacy_path.is_file()


def test_inspection_manifest_accounts_for_every_block():
    parameters = build_parameters(shipped_config())
    manifest = parameters.inspection_manifest()
    counts = manifest["counts"]

    assert manifest["contract"] == "niblit.native-parameter-inspection/1"
    assert counts["spec_count"] == 63
    assert len(manifest["entries"]) == 63
    assert counts["total_params"] == 6_855_168
    assert counts["weight_params"] == 6_833_152
    assert counts["calibration_params"] == 22_016
    assert counts["bias_params"] == 17_408
    assert counts["norm_params"] == 4_608
    assert counts["weight_tensors"] == 24
    assert counts["calibration_blocks"] == 39
    assert counts["routing_params"] == 32_768
    assert counts["total_with_routing"] == 6_887_936
    assert manifest["routing"]["cap"] == 0.25
    assert manifest["routing"]["within_caps"] is True
    assert all(entry["finite"] for entry in manifest["entries"])
    for domain in manifest["routing"]["domains"].values():
        assert domain["peak"] <= 0.25 + 1e-12
        assert domain["size"] == 8192


def test_inspection_manifest_is_stable_and_seed_sensitive():
    first = build_parameters(shipped_config(), seed=42).inspection_manifest()
    second = build_parameters(shipped_config(), seed=42).inspection_manifest()
    other = build_parameters(shipped_config(), seed=43).inspection_manifest()

    assert first["identity_digest"] == second["identity_digest"]
    assert first["fingerprint"] == second["fingerprint"]
    assert first["identity_digest"] != other["identity_digest"]
    assert first["fingerprint"] != other["fingerprint"]


def test_routing_mutation_changes_identity_but_not_fingerprint():
    parameters = build_parameters(shipped_config(), seed=42)
    before = parameters.inspection_manifest()
    parameters.routing.set("general", np.full(8192, 0.1, dtype="float64"))
    after = parameters.inspection_manifest()

    assert after["routing_digest"] != before["routing_digest"]
    assert after["identity_digest"] != before["identity_digest"]
    assert after["fingerprint"] == before["fingerprint"]
    assert after["routing"]["within_caps"] is True


def _bridge_payload() -> dict:
    return json.loads(Path(default_config_path()).read_text(encoding="utf-8"))


def _write_bridge(tmp_path: Path, payload: dict) -> Path:
    path = tmp_path / "native.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p["native_memory_bridge"].update({"contract": "niblit.native-memory-bridge/2"}),
        lambda p: p["native_memory_bridge"].update({"authority": "cloud"}),
        lambda p: p["native_memory_bridge"].update({"derived": False}),
        lambda p: p["native_memory_bridge"].update({"embedding_dim": 768}),
        lambda p: p["native_memory_bridge"].update({"preprocessing_version": "other/1"}),
        lambda p: p["native_memory_bridge"].update({"require_unit_norm": False}),
        lambda p: p["memory_contract"].update({"query_prefix": "q: "}),
        lambda p: p["memory_contract"].update({"embedding_model": "other/model"}),
    ],
)
def test_memory_bridge_fails_closed_on_config_drift(tmp_path, mutate):
    payload = _bridge_payload()
    mutate(payload)
    with pytest.raises(MemoryBridgeError):
        NativeMemoryBridge.from_config(_write_bridge(tmp_path, payload))


def test_memory_bridge_matches_the_shipped_contract():
    bridge = NativeMemoryBridge.from_config()
    assert bridge.contract == "niblit.native-memory-bridge/1"
    assert bridge.authority == "niblit-core"
    assert bridge.derived is True
    assert bridge.embedding_dim == 384
    assert bridge.preprocessing_version == "niblit.e5-prefix/1"
    assert bridge.require_unit_norm is True
    assert bridge.query_prefix == "query: "
    assert bridge.passage_prefix == "passage: "


def test_pipeline_loads_memory_bridge_from_its_architecture_config(tmp_path):
    payload = _bridge_payload()
    payload["native_memory_bridge"]["authority"] = "cloud"
    path = _write_bridge(tmp_path, payload)

    with pytest.raises(MemoryBridgeError, match="only niblit-core"):
        NativeLLMPipeline(config_path=path)


def test_pipeline_rejects_explicit_memory_bridge_that_diverges_from_config():
    default_bridge = NativeMemoryBridge.from_config()
    divergent_bridge = NativeMemoryBridge(
        **{**default_bridge.to_dict(), "passage_prefix": "document: "}
    )

    with pytest.raises(MemoryBridgeError, match="disagrees with the architecture config"):
        NativeLLMPipeline(shipped_config(), memory_bridge=divergent_bridge)


def test_pipeline_binds_the_bridge_to_the_config_objects_own_profile(tmp_path):
    """A config object must not adopt the default profile's bridge.

    The architecture fields are valid, so ``NativeLLMConfig.load`` succeeds and
    the config remembers its source; only the bridge in that same file is
    broken. Loading the bridge from the default path instead would accept it.
    """
    payload = _bridge_payload()
    payload["native_memory_bridge"]["authority"] = "cloud"
    path = _write_bridge(tmp_path, payload)
    config = NativeLLMConfig.load(path)

    with pytest.raises(MemoryBridgeError, match="only niblit-core"):
        NativeLLMPipeline(config)


def test_pipeline_rejects_a_config_mutated_away_from_its_profile():
    config = replace(shipped_config(), hidden_dim=128)
    assert config.source_path == Path(default_config_path())

    with pytest.raises(ValueError, match="no longer matches its architecture profile"):
        NativeLLMPipeline(config)


def test_pipeline_wraps_a_malformed_profile_as_unreadable(tmp_path):
    """Invalid JSON must fail closed as ``ValueError``, not leak the decoder."""
    path = tmp_path / "native.json"
    path.write_text('{"model_id": 7,', encoding="utf-8")
    config = replace(shipped_config(), source_path=path)

    with pytest.raises(ValueError, match="architecture profile for this config is unreadable"):
        NativeLLMPipeline(config)


def test_pipeline_accepts_an_in_memory_config_without_a_profile():
    config = NativeLLMConfig(
        hidden_dim=32,
        num_layers=2,
        num_heads=2,
        ffn_dim=64,
        vocab_size=512,
        max_seq_len=16,
    )
    assert config.source_path is None
    pipeline = NativeLLMPipeline(config, memory_port=RecordingMemoryPort())

    assert pipeline.config == config
    assert pipeline.memory_bridge == NativeMemoryBridge.from_config()


def test_config_source_path_never_leaks_into_output_or_identity(tmp_path):
    """The profile association is internal: it must not serialise or compare.

    ``source_path`` exists only so the pipeline can bind the bridge to the config
    object's own file. ``to_dict``, repr, equality and the persisted snapshot
    must describe the architecture alone, even for two configs that differ only
    in which profile file they came from.
    """
    shipped = NativeLLMConfig.load(default_config_path())
    other = NativeLLMConfig.load(_write_bridge(tmp_path, _bridge_payload()))

    assert shipped.source_path == Path(default_config_path())
    assert other.source_path == tmp_path / "native.json"
    assert "source_path" not in shipped.to_dict()
    assert "source_path" not in repr(shipped)
    assert shipped == other

    root = build_parameters(shipped).save(tmp_path / "snapshot")
    snapshot = json.loads((root / "config.json").read_text(encoding="utf-8"))
    assert "source_path" not in snapshot


def test_embedder_and_proposal_use_the_validated_bridge_values():
    bridge = NativeMemoryBridge(
        contract="niblit.native-memory-bridge/1",
        authority="niblit-core",
        derived=True,
        embedding_dim=8,
        preprocessing_version="niblit.e5-prefix/1",
        require_unit_norm=True,
        query_prefix="q: ",
        passage_prefix="p: ",
        embedding_model="test/e5-fixture",
    )
    vector = embed_384("bridge-driven", prefix="p: ", bridge=bridge)
    assert len(vector) == 8

    proposal = MemoryProposal(
        doc_id=memory_doc_id("bridge-driven"),
        text_sha256=text_sha256("bridge-driven"),
        vector=vector,
        bridge=bridge,
    )
    payload = proposal.to_index_payload()
    assert payload["embedding"]["dim"] == 8
    assert payload["embedding"]["model"] == "test/e5-fixture"
    assert payload["embedding"]["query_prefix"] == "q: "
    assert payload["embedding"]["passage_prefix"] == "p: "


def test_pipeline_proposal_is_unit_norm_and_labels_the_fallback():
    pipeline = NativeLLMPipeline(
        shipped_config(),
        parameters=build_parameters(shipped_config(), seed=42),
        memory_port=RecordingMemoryPort(),
    )
    proposal = pipeline.propose("hello native memory")
    payload = proposal.to_index_payload()

    norm = math.sqrt(sum(value * value for value in proposal.vector))
    assert abs(norm - 1.0) <= 1e-6
    assert payload["embedding"]["fallback"] is True
    assert payload["embedding"]["dim"] == 384
    assert payload["embedding"]["preprocessing_version"] == "niblit.e5-prefix/1"
    assert len(pipeline.memory_port) == 1


def test_pipeline_rejects_a_non_unit_norm_vector_before_the_port(monkeypatch):
    pipeline = NativeLLMPipeline(
        shipped_config(),
        parameters=build_parameters(shipped_config(), seed=42),
        memory_port=RecordingMemoryPort(),
    )
    monkeypatch.setattr(
        "modules.native_llm.pipeline.embed_384",
        lambda text, prefix="passage: ", bridge=None: (0.5,) * 384,
    )
    with pytest.raises(MemoryBridgeError, match="unit norm"):
        pipeline.propose("hello")
    assert len(pipeline.memory_port) == 0


def test_adaptation_is_not_reachable_from_a_tool_or_route():
    repo = Path(__file__).resolve().parents[1]
    surface = [
        repo / "server.py",
        repo / "modules" / "control_api.py",
        repo / "modules" / "core_tool_runtime.py",
        repo / "modules" / "mcp_server.py",
    ]
    for path in surface:
        text = path.read_text(encoding="utf-8")
        assert "NativeLLMPipeline" not in text, f"{path} exposes the native pipeline"
        assert "run_adaptation_steps" not in text, f"{path} exposes adaptation steps"
