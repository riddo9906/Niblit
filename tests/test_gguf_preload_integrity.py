from __future__ import annotations

import hashlib
import json

from modules import model_orchestrator as mo
from modules.llama_server_manager import LlamaServerManager


def write_gguf(path, *, version=3, tensors=2, fields=3):
    floor = mo.compute_gguf_minimum_body_bytes(tensors, fields)
    header = (
        b"GGUF"
        + int(version).to_bytes(4, "little")
        + int(tensors).to_bytes(8, "little")
        + int(fields).to_bytes(8, "little")
    )
    path.write_bytes(header + b"\x00" * (floor - len(header)))
    return path


def test_probe_gguf_structure_reports_counts_and_body_floor(tmp_path):
    artifact = write_gguf(tmp_path / "fixture.gguf", tensors=4, fields=5)

    report = mo.probe_gguf_structure(str(artifact))

    assert report["state"] == mo.HEALTH_HEALTHY
    assert report["gguf_version"] == 3
    assert report["tensor_count"] == 4
    assert report["metadata_field_count"] == 5
    assert report["size_bytes"] == artifact.stat().st_size
    assert report["meets_floor"] is True


def test_gguf_sha256_state_accepts_a_matching_digest(tmp_path):
    artifact = write_gguf(tmp_path / "fixture.gguf")
    expected = hashlib.sha256(artifact.read_bytes()).hexdigest()

    assert mo.gguf_sha256_state(str(artifact), expected) == (
        mo.HEALTH_HEALTHY, "sha256_verified"
    )


def test_gguf_sha256_state_rejects_a_mismatching_digest(tmp_path):
    artifact = write_gguf(tmp_path / "fixture.gguf")

    assert mo.gguf_sha256_state(str(artifact), "0" * 64) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_SHA256_MISMATCH
    )


def test_gguf_sha256_state_rejects_an_invalid_expected_digest(tmp_path):
    artifact = write_gguf(tmp_path / "fixture.gguf")

    assert mo.gguf_sha256_state(str(artifact), "not-a-sha256") == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_SHA256_EXPECTED_INVALID
    )


def test_preload_verification_checks_exact_manifest_path_and_digest(tmp_path, monkeypatch):
    artifact = write_gguf(tmp_path / "pinned.gguf", tensors=7, fields=9)
    manifest = tmp_path / "integrity.json"
    manifest.write_text(json.dumps({
        "schema": "niblit.gguf-integrity/1",
        "artifacts": {
            str(artifact): {
                "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                "size_bytes": artifact.stat().st_size,
                "gguf_version": 3,
                "tensor_count": 7,
                "metadata_field_count": 9,
            }
        },
    }), encoding="utf-8")
    monkeypatch.setenv(mo.GGUF_INTEGRITY_MANIFEST_ENV, str(manifest))

    assert mo.verify_gguf_preload(str(artifact)) == (
        mo.HEALTH_HEALTHY, "gguf_structure_sha256_verified"
    )


def test_preload_verification_rejects_manifest_metadata_mismatch(tmp_path, monkeypatch):
    artifact = write_gguf(tmp_path / "pinned.gguf")
    manifest = tmp_path / "integrity.json"
    manifest.write_text(json.dumps({
        "schema": "niblit.gguf-integrity/1",
        "artifacts": {
            str(artifact): {
                "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
                "size_bytes": artifact.stat().st_size + 1,
            }
        },
    }), encoding="utf-8")
    monkeypatch.setenv(mo.GGUF_INTEGRITY_MANIFEST_ENV, str(manifest))

    assert mo.verify_gguf_preload(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_MANIFEST_METADATA_MISMATCH
    )


def test_preload_verification_fails_closed_for_a_bad_manifest(tmp_path, monkeypatch):
    artifact = write_gguf(tmp_path / "pinned.gguf")
    manifest = tmp_path / "integrity.json"
    manifest.write_text("{bad json", encoding="utf-8")
    monkeypatch.setenv(mo.GGUF_INTEGRITY_MANIFEST_ENV, str(manifest))

    assert mo.verify_gguf_preload(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID
    )


def test_unpinned_gguf_still_requires_a_valid_structure(tmp_path, monkeypatch):
    artifact = write_gguf(tmp_path / "unpinned.gguf")
    manifest = tmp_path / "integrity.json"
    manifest.write_text(json.dumps({
        "schema": "niblit.gguf-integrity/1",
        "artifacts": {},
    }), encoding="utf-8")
    monkeypatch.setenv(mo.GGUF_INTEGRITY_MANIFEST_ENV, str(manifest))

    assert mo.verify_gguf_preload(str(artifact)) == (
        mo.HEALTH_HEALTHY, "gguf_structure_verified_unpinned"
    )


def manager_for_test():
    manager = LlamaServerManager()
    manager._binary = "test-llama-server"
    manager._is_server_alive = lambda: False
    manager._probe_http = lambda: False
    manager._resolve_model_path = lambda _name: "D:/models/test.gguf"
    return manager


def test_llama_server_manager_refuses_to_spawn_on_failed_preload_integrity(monkeypatch):
    manager = manager_for_test()
    spawned = []
    manager._spawn_server = lambda path: spawned.append(path) or True
    monkeypatch.setattr(
        mo, "verify_gguf_preload",
        lambda _path: (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_SHA256_MISMATCH),
    )

    assert manager.start() is False
    assert spawned == []


def test_llama_server_manager_spawns_only_after_preload_integrity_passes(monkeypatch):
    manager = manager_for_test()
    spawned = []
    manager._spawn_server = lambda path: spawned.append(path) or True
    monkeypatch.setattr(
        mo, "verify_gguf_preload",
        lambda _path: (mo.HEALTH_HEALTHY, "gguf_structure_sha256_verified"),
    )

    assert manager.start() is True
    assert spawned == ["D:/models/test.gguf"]
