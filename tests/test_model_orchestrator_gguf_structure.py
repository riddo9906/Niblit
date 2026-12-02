"""Optional structural GGUF verification above the magic/version gate.

``gguf_header_state`` answers "is this plausibly a GGUF file?"; this layer
answers "are its tensor and metadata counts plausible, and is the body
obviously truncated?" using one bounded 24-byte read. No metadata is parsed and
no tensor payload is touched, so the cost is independent of artifact size.

Structural verification is opt-in: the 8-byte header check keeps its shipped
default, which is what keeps minimal fixtures and older artifacts routing.
"""

from __future__ import annotations

import pytest

from modules import model_orchestrator as mo


def write_gguf(path, *, version: int = 3, tensors: int = 1, fields: int = 2,
               body: bytes = b"\x00" * 64):
    header = (
        b"GGUF"
        + int(version).to_bytes(4, "little")
        + int(tensors).to_bytes(8, "little")
        + int(fields).to_bytes(8, "little")
    )
    path.write_bytes(header + body)
    return path


@pytest.mark.parametrize("version", [1, 2, 3])
def test_structure_accepts_every_supported_version(tmp_path, version):
    artifact = write_gguf(tmp_path / f"model-v{version}.gguf", version=version)

    assert mo.gguf_structure_state(str(artifact)) == (mo.HEALTH_HEALTHY, f"gguf_v{version}")


@pytest.mark.parametrize("size", [0, 7, 8, 23])
def test_structure_rejects_a_header_shorter_than_the_counts(tmp_path, size):
    artifact = tmp_path / "short.gguf"
    artifact.write_bytes((b"GGUF" + (3).to_bytes(4, "little") + b"\x00" * 8)[:size])

    assert mo.gguf_structure_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_TRUNCATED)


def test_structure_rejects_a_renamed_file(tmp_path):
    artifact = tmp_path / "pretend.gguf"
    artifact.write_bytes(b"NOPE" + b"\x00" * 20)

    assert mo.gguf_structure_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_INVALID_GGUF_HEADER)


def test_structure_rejects_an_unsupported_version(tmp_path):
    artifact = write_gguf(tmp_path / "future.gguf", version=9)

    assert mo.gguf_structure_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_UNSUPPORTED_GGUF_VERSION)


def test_structure_rejects_a_file_with_no_tensors(tmp_path):
    artifact = write_gguf(tmp_path / "empty.gguf", tensors=0)

    assert mo.gguf_structure_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_NO_TENSORS)


def test_structure_rejects_an_unbounded_tensor_count(tmp_path):
    artifact = write_gguf(tmp_path / "huge.gguf", tensors=mo.GGUF_MAX_TENSORS + 1)

    assert mo.gguf_structure_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_METADATA_UNBOUNDED)


def test_structure_rejects_an_unbounded_metadata_count(tmp_path):
    artifact = write_gguf(tmp_path / "wide.gguf", fields=mo.GGUF_MAX_METADATA_FIELDS + 1)

    assert mo.gguf_structure_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_METADATA_UNBOUNDED)


def test_structure_accepts_a_tiny_body_when_truncation_is_not_checked(tmp_path):
    artifact = write_gguf(tmp_path / "tiny.gguf", tensors=4, body=b"\x00" * 4)

    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=False) == (
        mo.HEALTH_HEALTHY, "gguf_v3")


def test_structure_rejects_a_grossly_truncated_body_when_asked(tmp_path):
    artifact = write_gguf(tmp_path / "cut.gguf", tensors=4, body=b"\x00" * 4)

    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_STRUCTURE_TRUNCATED)


def test_structure_accepts_a_padded_body_when_asked(tmp_path):
    artifact = write_gguf(tmp_path / "padded.gguf", tensors=2, body=b"\x00" * 4096)

    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_HEALTHY, "gguf_v3")


def test_structure_reports_a_missing_artifact(tmp_path):
    assert mo.gguf_structure_state(str(tmp_path / "absent.gguf")) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_MISSING)


def test_structure_reports_a_directory_as_unreadable(tmp_path):
    directory = tmp_path / "folder.gguf"
    directory.mkdir()

    assert mo.gguf_structure_state(str(directory)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_UNREADABLE)


def test_artifact_state_dispatches_to_the_structure_check(tmp_path, monkeypatch):
    # A 24-byte header with zero tensors passes the magic check but not the
    # structural one, which is what makes the dispatch observable.
    artifact = write_gguf(tmp_path / "zero.gguf", tensors=0)
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "1")
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", "1")

    assert mo._artifact_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_NO_TENSORS)


def test_artifact_state_falls_back_to_the_header_gate(tmp_path, monkeypatch):
    artifact = write_gguf(tmp_path / "zero.gguf", tensors=0)
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "1")
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", "0")

    assert mo._artifact_state(str(artifact)) == (mo.HEALTH_HEALTHY, "gguf_v3")


def test_artifact_state_skips_every_check_when_magic_verification_is_off(tmp_path, monkeypatch):
    artifact = tmp_path / "anything.gguf"
    artifact.write_bytes(b"not a gguf at all")
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "0")
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", "1")

    assert mo._artifact_state(str(artifact)) == (mo.HEALTH_HEALTHY, "artifact_present")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("true", True), ("0", False), ("false", False)],
)
def test_enablement_flags_are_env_overridable(monkeypatch, raw, expected):
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", raw)
    monkeypatch.setenv("NIBLIT_MO_REJECT_TRUNCATED_BODY", raw)

    assert mo.verify_gguf_structure_enabled() is expected
    assert mo.reject_truncated_body_enabled() is expected


def test_enablement_flags_default_to_their_import_time_setting(monkeypatch):
    monkeypatch.delenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", raising=False)
    monkeypatch.delenv("NIBLIT_MO_REJECT_TRUNCATED_BODY", raising=False)

    assert mo.verify_gguf_structure_enabled() is mo._VERIFY_GGUF_STRUCTURE
    assert mo.reject_truncated_body_enabled() is mo._REJECT_TRUNCATED_BODY


def test_status_reports_the_structure_policy(monkeypatch):
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", "1")
    monkeypatch.setenv("NIBLIT_MO_REJECT_TRUNCATED_BODY", "0")
    orchestrator = mo.ModelOrchestrator(health_probe=mo.HealthProbe(enabled=False))

    policy = orchestrator.status()["health_policy"]

    assert policy["verify_gguf_magic"] is True
    assert policy["verify_gguf_structure"] is True
    assert policy["reject_truncated_body"] is False
    assert policy["gguf_structure_header_bytes"] == 24


# ── Documented body floor ────────────────────────────────────────────────────


def documented_floor(*, tensors: int, fields: int) -> int:
    """The published lower bound: header + descriptors + metadata KV pairs."""
    return (
        mo.GGUF_STRUCTURE_HEADER_BYTES
        + tensors * mo.GGUF_MIN_TENSOR_DESCRIPTOR_BYTES
        + fields * mo.GGUF_MIN_METADATA_FIELD_BYTES
    )


def test_body_floor_covers_the_metadata_table_as_well_as_the_tensors():
    assert mo.GGUF_MIN_METADATA_FIELD_BYTES == 13
    assert mo.GGUF_MIN_TENSOR_DESCRIPTOR_BYTES == 24
    assert documented_floor(tensors=8, fields=40) == 24 + 8 * 24 + 40 * 13


def test_a_file_truncated_inside_the_metadata_table_is_refused(tmp_path):
    # 200 metadata fields are declared but the body stops after 16 bytes. A
    # tensor-only floor accepts this; the documented floor must not.
    artifact = write_gguf(tmp_path / "kv-cut.gguf", tensors=2, fields=200,
                          body=b"\x00" * 16)

    assert artifact.stat().st_size < documented_floor(tensors=2, fields=200)
    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_STRUCTURE_TRUNCATED)
    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=False) == (
        mo.HEALTH_HEALTHY, "gguf_v3")


def test_a_file_meeting_the_documented_floor_is_accepted(tmp_path):
    floor = documented_floor(tensors=3, fields=4)
    artifact = write_gguf(tmp_path / "floor.gguf", tensors=3, fields=4,
                          body=b"\x00" * (floor - mo.GGUF_STRUCTURE_HEADER_BYTES))

    assert artifact.stat().st_size >= floor
    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_HEALTHY, "gguf_v3")


def test_status_reports_the_body_floor_components():
    orchestrator = mo.ModelOrchestrator(health_probe=mo.HealthProbe(enabled=False))

    policy = orchestrator.status()["health_policy"]

    assert policy["gguf_body_floor_per_tensor_bytes"] == mo.GGUF_MIN_TENSOR_DESCRIPTOR_BYTES
    assert policy["gguf_body_floor_per_metadata_field_bytes"] == (
        mo.GGUF_MIN_METADATA_FIELD_BYTES)


def test_header_probe_contract_is_unchanged():
    # The opt-in layer must not move the shipped default read size.
    assert mo.GGUF_HEADER_PROBE_BYTES == 8
    assert mo.GGUF_MIN_HEADER_BYTES == 8


# ── The body floor is one named formula ─────────────────────────────────────


def test_the_helper_matches_the_documented_formula():
    assert mo.compute_gguf_minimum_body_bytes(8, 40) == 24 + 8 * 24 + 40 * 13
    assert mo.compute_gguf_minimum_body_bytes(0, 0) == mo.GGUF_STRUCTURE_HEADER_BYTES
    assert mo.GGUF_BODY_FLOOR_CONTRACT == "niblit.gguf-body-floor/1"


def test_the_helper_is_monotonic_in_both_counts():
    base = mo.compute_gguf_minimum_body_bytes(10, 10)

    assert mo.compute_gguf_minimum_body_bytes(11, 10) == base + 24
    assert mo.compute_gguf_minimum_body_bytes(10, 11) == base + 13


@pytest.mark.parametrize(
    "values",
    [(-1, 0), (0, -1), (True, 0), (0, True), (1.0, 0), (0, "1"), (None, 0)],
)
def test_the_helper_refuses_counts_it_cannot_trust(values):
    with pytest.raises(ValueError):
        mo.compute_gguf_minimum_body_bytes(*values)


def test_a_body_one_byte_under_the_floor_is_refused(tmp_path):
    floor = documented_floor(tensors=3, fields=4)
    artifact = write_gguf(tmp_path / "under.gguf", tensors=3, fields=4,
                          body=b"\x00" * (floor - mo.GGUF_STRUCTURE_HEADER_BYTES - 1))

    assert artifact.stat().st_size == floor - 1
    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_STRUCTURE_TRUNCATED)


def test_the_structure_check_delegates_to_the_helper(tmp_path, monkeypatch):
    # A padded artifact would pass; making the helper refuse it proves this is
    # the single place the floor is decided.
    artifact = write_gguf(tmp_path / "padded.gguf", tensors=2, body=b"\x00" * 4096)
    monkeypatch.setattr(mo, "compute_gguf_minimum_body_bytes", lambda tensors, fields: 10**9)

    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_STRUCTURE_TRUNCATED)


def test_an_implausible_header_is_refused_before_the_floor_is_computed(tmp_path, monkeypatch):
    def explode(tensors, fields):  # pragma: no cover - must never run
        raise AssertionError("floor computed for an unbounded header")

    artifact = write_gguf(tmp_path / "wide.gguf", fields=mo.GGUF_MAX_METADATA_FIELDS + 1)
    monkeypatch.setattr(mo, "compute_gguf_minimum_body_bytes", explode)

    assert mo.gguf_structure_state(str(artifact), reject_truncated_body=True) == (
        mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ARTIFACT_METADATA_UNBOUNDED)


def test_status_reports_the_floor_contract():
    orchestrator = mo.ModelOrchestrator(health_probe=mo.HealthProbe(enabled=False))

    policy = orchestrator.status()["health_policy"]

    assert policy["gguf_body_floor_contract"] == mo.GGUF_BODY_FLOOR_CONTRACT
    assert policy["gguf_body_floor_header_bytes"] == mo.GGUF_STRUCTURE_HEADER_BYTES
