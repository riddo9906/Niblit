"""Portable defaults: Ollama 11435, Cloud 8791, repo-relative paths."""

from __future__ import annotations

import json
from pathlib import Path

from modules import portal_model
from modules.chat_trace import default_trace_dir
from modules.data_paths import native_directory
from modules.llm_tool_loop import _resolve_cloud_root
from modules.model_providers_api import _gguf_dir
from modules.native_embedding_provider import _default_model_dir

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_portal_ollama_default_is_real_ollama_port(monkeypatch):
    monkeypatch.setenv("NIBLIT_PORTAL_MODEL_BACKEND", "ollama")
    monkeypatch.delenv("NIBLIT_PORTAL_OLLAMA_URL", raising=False)
    monkeypatch.delenv("NIBLIT_PORTAL_OLLAMA_PORT", raising=False)
    backend, endpoint, _headers = portal_model.settings()
    assert backend == "ollama"
    assert endpoint == "http://127.0.0.1:11435"


def test_portal_explicit_ollama_url_override_is_preserved(monkeypatch):
    monkeypatch.setenv("NIBLIT_PORTAL_MODEL_BACKEND", "ollama")
    monkeypatch.setenv("NIBLIT_PORTAL_OLLAMA_URL", "http://ollama:11434")
    monkeypatch.delenv("NIBLIT_PORTAL_OLLAMA_PORT", raising=False)
    _backend, endpoint, _headers = portal_model.settings()
    assert endpoint == "http://ollama:11434"


def test_native_llm_architecture_config_points_at_11435():
    data = json.loads((REPO_ROOT / "config" / "native_llm_architecture.json").read_text(encoding="utf-8"))
    assert data["health_probe"]["ollama_base_url"] == "http://127.0.0.1:11435"


def test_core_cloud_fallback_points_at_8791(monkeypatch):
    monkeypatch.delenv("NIBLIT_CLOUD_SERVER_URL", raising=False)
    monkeypatch.delenv("NIBLIT_CLOUD_SERVER_PRIMARY_PORT", raising=False)
    assert _resolve_cloud_root() == "http://127.0.0.1:8791"


def test_runtime_directories_default_under_repo_or_env(monkeypatch, tmp_path):
    monkeypatch.delenv("NIBLIT_DATA_DIR", raising=False)
    monkeypatch.delenv("NIBLIT_CHAT_TRACE_DIR", raising=False)
    monkeypatch.delenv("NIBLIT_NATIVE_DIR", raising=False)
    monkeypatch.delenv("NIBLIT_GGUF_MODEL_DIR", raising=False)
    monkeypatch.delenv("NIBLIT_EMBEDDING_MODEL_DIR", raising=False)
    assert default_trace_dir() == REPO_ROOT / "runtime" / "r21-data" / "chat_traces"
    assert native_directory() == REPO_ROOT / "native-model"
    assert _gguf_dir() == REPO_ROOT / "models"
    assert Path(_default_model_dir()) == REPO_ROOT / "models" / "onnx" / "e5-small"
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_NATIVE_DIR", str(tmp_path / "native"))
    monkeypatch.setenv("NIBLIT_GGUF_MODEL_DIR", str(tmp_path / "models"))
    assert default_trace_dir() == tmp_path / "chat_traces"
    assert native_directory() == tmp_path / "native"
    assert _gguf_dir() == tmp_path / "models"
    assert Path(_default_model_dir()) == tmp_path / "models" / "onnx" / "e5-small"
