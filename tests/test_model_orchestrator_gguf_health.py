"""GGUF header verification and degraded-escalation policy for routing health.

The baseline health contract (``test_model_orchestrator_health.py``) treats a
local artifact as healthy when the configured path exists. This file covers the
two hardening layers on top of it:

* a bounded GGUF magic/version check, so a truncated download or a renamed file
  is ``unhealthy`` instead of silently routable;
* an opt-in ``block_degraded_remote`` policy, so an operator can make a
  reachable-but-unserviceable remote provider skip rather than win the cascade.

No real daemon, model file or socket is touched: artifacts are written under
``tmp_path`` and every probe is injected.
"""

from __future__ import annotations

import pytest

import modules.model_orchestrator as mo

ALL_MODELS = ("qwen", "llama3", "cloud", "gpt", "tft", "native")

LOCAL_PATH_ENV = {
    "qwen": ("NIBLIT_GGUF_MODEL_PATH", "NIBLIT_LOCAL_MODEL", "NIBLIT_NATIVE_LOCAL_MODEL"),
    "llama3": ("NIBLIT_LLAMA_MODEL_PATH", "NIBLIT_NATIVE_LOCAL_MODEL"),
}
LOCAL_DIR_ENV = {
    "qwen": ("NIBLIT_MODEL_DIRS", "NIBLIT_GGUF_DIRS"),
    "llama3": ("NIBLIT_LLAMA_MODEL_DIRS", "NIBLIT_MODEL_DIRS"),
}


def write_gguf(path, *, version: int = 3, payload: bytes = b"\x00" * 16):
    """Write the shortest plausible GGUF file: magic + version + opaque body."""
    path.write_bytes(mo.GGUF_MAGIC + int(version).to_bytes(4, "little") + payload)
    return path


def clear_artifact_env(monkeypatch, model_id: str = "qwen") -> None:
    for name in (*LOCAL_PATH_ENV.get(model_id, ()), *LOCAL_DIR_ENV.get(model_id, ())):
        monkeypatch.delenv(name, raising=False)


class _Rec:
    def __init__(self, prefer_qwen: bool = False, reason: str = "test-rec") -> None:
        self.prefer_qwen = prefer_qwen
        self.reason = reason


def _probe(mapping=None, *, block_degraded_remote: bool = False) -> mo.HealthProbe:
    verdicts = dict(mapping or {})
    return mo.HealthProbe(
        enabled=True,
        ttl_seconds=15.0,
        block_degraded_remote=block_degraded_remote,
        probes={
            model_id: (
                lambda _timeout, mid=model_id: verdicts.get(
                    mid, (mo.HEALTH_HEALTHY, "stub_healthy")
                )
            )
            for model_id in ALL_MODELS
        },
    )


def _orchestrator(monkeypatch, probe, *, gpt=False, cloud=False):
    monkeypatch.setattr(mo, "_ENABLED", True)
    monkeypatch.setattr(mo, "_LLAMA_ENABLED", True)
    monkeypatch.setattr(mo, "_GPT_AVAILABLE", gpt)
    monkeypatch.setattr(mo, "_CLOUD_URL", "http://127.0.0.1:11434" if cloud else "")
    monkeypatch.setattr(mo, "_NATIVE_ENABLED", True)
    orch = mo.ModelOrchestrator(health_probe=probe)
    monkeypatch.setattr(orch, "_get_resource_rec", lambda: _Rec(False))
    return orch


# ── GGUF header state machine ─────────────────────────────────────────────────


@pytest.mark.parametrize("version", [1, 2, 3])
def test_gguf_header_state_accepts_every_supported_version(tmp_path, version):
    artifact = write_gguf(tmp_path / f"model-v{version}.gguf", version=version)

    assert mo.gguf_header_state(str(artifact)) == (mo.HEALTH_HEALTHY, f"gguf_v{version}")


def test_gguf_header_state_rejects_a_bad_magic(tmp_path):
    artifact = tmp_path / "renamed.gguf"
    artifact.write_bytes(b"NOPE" + (3).to_bytes(4, "little") + b"\x00" * 8)

    assert mo.gguf_header_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_INVALID_GGUF_HEADER,
    )


@pytest.mark.parametrize("size", [0, 4, 7])
def test_gguf_header_state_rejects_a_truncated_file(tmp_path, size):
    artifact = tmp_path / "partial.gguf"
    artifact.write_bytes(b"GGUF"[: min(size, 4)] + b"\x00" * max(0, size - 4))

    assert mo.gguf_header_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ARTIFACT_TRUNCATED,
    )


def test_gguf_header_state_rejects_an_unsupported_version(tmp_path):
    artifact = write_gguf(tmp_path / "future.gguf", version=99)

    assert mo.gguf_header_state(str(artifact)) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_UNSUPPORTED_GGUF_VERSION,
    )


def test_gguf_header_state_reports_a_missing_artifact(tmp_path):
    assert mo.gguf_header_state(str(tmp_path / "absent.gguf")) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ARTIFACT_MISSING,
    )


def test_gguf_header_state_reports_an_unreadable_path(tmp_path):
    # A directory is not a file; opening it must never raise out of the probe.
    assert mo.gguf_header_state(str(tmp_path)) == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ARTIFACT_UNREADABLE,
    )


def test_gguf_header_state_ignores_the_payload(tmp_path):
    artifact = write_gguf(tmp_path / "big.gguf", payload=b"\xff" * 4096)

    assert mo.gguf_header_state(str(artifact)) == (mo.HEALTH_HEALTHY, "gguf_v3")
    assert mo.GGUF_HEADER_PROBE_BYTES == mo.GGUF_MIN_HEADER_BYTES == 8


# ── Artifact state + local probe ─────────────────────────────────────────────


def test_artifact_state_skips_the_header_check_for_non_gguf_paths(tmp_path):
    other = tmp_path / "weights.bin"
    other.write_bytes(b"not a gguf")

    assert mo._artifact_state(str(other)) == (mo.HEALTH_HEALTHY, "artifact_present")


def test_artifact_state_honours_the_disable_flag(tmp_path, monkeypatch):
    corrupt = tmp_path / "corrupt.gguf"
    corrupt.write_bytes(b"junkjunkjunk")
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "0")

    assert mo.verify_gguf_magic_enabled() is False
    assert mo._artifact_state(str(corrupt)) == (mo.HEALTH_HEALTHY, "artifact_present")


@pytest.mark.parametrize("raw", ["1", "true", "yes", ""])
def test_verify_gguf_magic_enabled_defaults_to_on(monkeypatch, raw):
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", raw)

    assert mo.verify_gguf_magic_enabled() is True


@pytest.mark.parametrize("raw", ["0", "false"])
def test_verify_gguf_magic_can_be_turned_off(monkeypatch, raw):
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", raw)

    assert mo.verify_gguf_magic_enabled() is False


def test_local_artifact_probe_flags_a_corrupt_gguf(tmp_path, monkeypatch):
    clear_artifact_env(monkeypatch)
    corrupt = tmp_path / "qwen2.5-coder-3b.gguf"
    corrupt.write_bytes(b"truncated")
    monkeypatch.setenv("NIBLIT_GGUF_MODEL_PATH", str(corrupt))

    assert mo._probe_local_artifact("qwen") == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_INVALID_GGUF_HEADER,
    )


def test_local_artifact_probe_accepts_a_valid_gguf(tmp_path, monkeypatch):
    clear_artifact_env(monkeypatch)
    artifact = write_gguf(tmp_path / "qwen3-4b.gguf")
    monkeypatch.setenv("NIBLIT_GGUF_MODEL_PATH", str(artifact))

    assert mo._probe_local_artifact("qwen") == (mo.HEALTH_HEALTHY, "gguf_v3")


def test_directory_scan_validates_the_matching_artifact(tmp_path, monkeypatch):
    clear_artifact_env(monkeypatch)
    (tmp_path / "llama-3.2-1b.gguf").write_bytes(b"GGUF" + (3).to_bytes(4, "little"))
    (tmp_path / "qwen3-1.7b.gguf").write_bytes(b"broken-gguf-payload")
    monkeypatch.setenv("NIBLIT_MODEL_DIRS", str(tmp_path))

    assert mo._probe_local_artifact("qwen") == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_INVALID_GGUF_HEADER,
    )
    assert mo._probe_local_artifact("llama3") == (mo.HEALTH_HEALTHY, "gguf_v3")


def test_directory_scan_ignores_unrelated_families(tmp_path, monkeypatch):
    clear_artifact_env(monkeypatch)
    write_gguf(tmp_path / "gemma-3-4b-it.gguf")
    monkeypatch.setenv("NIBLIT_MODEL_DIRS", str(tmp_path))

    assert mo._probe_local_artifact("qwen") == (
        mo.HEALTH_UNHEALTHY,
        mo.HEALTH_REASON_ARTIFACT_MISSING,
    )


# ── Degraded-escalation policy ───────────────────────────────────────────────


def test_degraded_remote_stays_advisory_by_default():
    report = _probe({"cloud": (mo.HEALTH_DEGRADED, "no_models_served")}).check("cloud")

    assert report.state == mo.HEALTH_DEGRADED
    assert report.policy_blocked is False
    assert report.blocks_selection is False


def test_block_degraded_remote_promotes_the_verdict_to_blocking():
    report = _probe(
        {"cloud": (mo.HEALTH_DEGRADED, "no_models_served")}, block_degraded_remote=True
    ).check("cloud")

    assert report.policy_blocked is True
    assert report.blocks_selection is True
    assert report.to_dict()["policy_blocked"] is True


def test_block_degraded_remote_does_not_affect_local_candidates():
    report = _probe(
        {"qwen": (mo.HEALTH_DEGRADED, "local_slow")}, block_degraded_remote=True
    ).check("qwen")

    assert report.state == mo.HEALTH_DEGRADED
    assert report.policy_blocked is False
    assert report.blocks_selection is False


def test_block_degraded_remote_leaves_healthy_and_unhealthy_untouched():
    probe = _probe(
        {
            "cloud": (mo.HEALTH_UNHEALTHY, mo.HEALTH_REASON_ENDPOINT_UNREACHABLE),
            "gpt": (mo.HEALTH_HEALTHY, "provider_configured"),
        },
        block_degraded_remote=True,
    )

    assert probe.check("cloud").policy_blocked is False
    assert probe.check("cloud").blocks_selection is True
    assert probe.check("gpt").policy_blocked is False
    assert probe.check("gpt").blocks_selection is False


def test_policy_off_keeps_a_degraded_cloud_selected(monkeypatch):
    probe = _probe({"cloud": (mo.HEALTH_DEGRADED, "no_models_served")})
    orch = _orchestrator(monkeypatch, probe, cloud=True, gpt=True)

    selection = orch.select({"complexity": 0.9})

    assert selection.model_id == "cloud"
    assert selection.skipped == []


def test_policy_on_skips_a_degraded_cloud_and_escalates_to_gpt(monkeypatch):
    probe = _probe({"cloud": (mo.HEALTH_DEGRADED, "no_models_served")}, block_degraded_remote=True)
    orch = _orchestrator(monkeypatch, probe, cloud=True, gpt=True)

    selection = orch.select({"complexity": 0.9})

    assert selection.model_id == "gpt"
    assert selection.skipped == ["cloud:no_models_served"]


def test_policy_on_falls_back_to_local_when_every_remote_is_degraded(monkeypatch):
    probe = _probe(
        {
            "cloud": (mo.HEALTH_DEGRADED, "no_models_served"),
            "gpt": (mo.HEALTH_DEGRADED, "rate_limited"),
        },
        block_degraded_remote=True,
    )
    orch = _orchestrator(monkeypatch, probe, cloud=True, gpt=True)

    selection = orch.select({"complexity": 0.95})

    assert selection.model_id == "qwen"
    assert selection.is_local is True
    assert selection.skipped == ["cloud:no_models_served", "gpt:rate_limited"]


def test_status_reports_the_active_health_policy(monkeypatch):
    monkeypatch.setenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "1")
    orch = _orchestrator(monkeypatch, _probe({}, block_degraded_remote=True))

    policy = orch.status()["health_policy"]

    assert policy["verify_gguf_magic"] is True
    assert policy["block_degraded_remote"] is True
    assert policy["timeout_seconds"] > 0
    assert policy["ttl_seconds"] >= 0


def test_health_report_serialises_policy_state():
    payload = mo.HealthReport(
        model_id="cloud", state=mo.HEALTH_DEGRADED, policy_blocked=True
    ).to_dict()

    assert payload["policy_blocked"] is True
    assert payload["blocks_selection"] is True


def test_healthy_local_artifact_keeps_the_default_cascade(monkeypatch):
    clear_artifact_env(monkeypatch)
    probe = _probe()
    orch = _orchestrator(monkeypatch, probe)

    selection = orch.select({"complexity": 0.6})

    assert selection.model_id == "llama3"
    assert selection.skipped == []
