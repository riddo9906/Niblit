"""R22 model-inventory contract tests.

The inventory must never imply that a GGUF file on disk is runnable. These
tests pin the distinction between discovered files and a usable runtime.
"""

from __future__ import annotations

import modules.control_api as control


def test_inventory_separates_discovered_models_from_runnable_runtime():
    inventory = control.model_inventory()
    assert isinstance(inventory["models"], list)
    assert isinstance(inventory["inference_available"], bool)
    probe = inventory["runtime_binary"]
    assert set(probe) >= {"ready", "binary", "searched", "reason", "owner"}
    assert probe["owner"] == "niblit-cloud"
    # A local binary or a loaded Cloud engine is inference; neither alone is.
    assert inventory["inference_available"] is bool(
        probe["ready"] or inventory["cloud_loaded_models"])
    if not probe["ready"]:
        assert probe["reason"] == "llama_server_binary_missing"
        assert probe["detail"]
    for model in inventory["models"]:
        assert set(model) >= {"model_id", "path", "exists", "sha256", "enabled", "loaded"}


def test_runtime_binary_probe_reports_the_configured_path_when_present(tmp_path, monkeypatch):
    binary = tmp_path / ("llama-server.exe" if control.os.name == "nt" else "llama-server")
    binary.write_bytes(b"stub")
    monkeypatch.setenv("NIBLIT_LLAMA_SERVER_BIN", str(binary))
    probe = control.runtime_binary_probe()
    assert probe["ready"] is True and probe["binary"] == str(binary)
    assert probe["reason"] == "configured"


def test_runtime_binary_probe_refuses_to_guess(tmp_path, monkeypatch):
    monkeypatch.setenv("NIBLIT_LLAMA_SERVER_BIN", str(tmp_path / "missing.exe"))
    monkeypatch.setenv("NIBLIT_LLAMA_RUNTIME_DIR", str(tmp_path / "empty-runtime"))
    probe = control.runtime_binary_probe()
    assert probe["ready"] is False
    assert probe["binary"] is None
    assert probe["reason"] == "llama_server_binary_missing"
