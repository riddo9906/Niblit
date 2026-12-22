"""Tests for gateway backend kinds and serve-time shard verification."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

import modules.native_inference_gateway as gw_mod
from modules.native_inference_gateway import InferenceError, NativeInferenceGateway

MODEL_ID = "qwen2.5-0.5b"


def _record(path: str, sha: str = "", kind: str = "llama_cpp", *, model_id: str = MODEL_ID):
    return {
        "model_id": model_id,
        "active": True,
        "validation_status": "verified",
        "active_profile_id": "p1",
        "file_path": path,
        "context_window": 4096,
        "capabilities": ["chat"],
        "profiles": [{
            "profile_id": "p1",
            "validated": True,
            "model_path": path,
            "model_hash": sha,
            "ctx_size": 4096,
            "kind": kind,
            "runtime_version": "9205 (dd7cad719)",
        }],
    }


class _Registry:
    def __init__(self, records):
        self._records = records

    def list_models(self):
        return self._records


def _gateway(record, handler, audits):
    return NativeInferenceGateway(
        registry=_Registry([record]),
        transport=httpx.MockTransport(handler),
        server_url="http://127.0.0.1:8123",
        auditor=lambda **kw: audits.append(kw),
    )


def test_mock_kind_answers_without_any_http(tmp_path):
    paths: list[str] = []
    audits: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return httpx.Response(500)

    gateway = _gateway(_record(str(tmp_path / "m.gguf"), kind="mock"), handler, audits)
    result = gateway.chat([{"role": "user", "content": "hello world"}],
                          correlation_id="mock-1")

    assert paths == [], "the mock backend must not touch the runtime"
    assert result["provider"] == "mock"
    assert result["text"].startswith("mock:hello world")
    assert len(audits) == 1 and audits[0]["outcome"] == "ok"
    assert audits[0]["detail"]["kind"] == "mock"

    events = list(gateway.stream_chat([{"role": "user", "content": "stream"}],
                                      correlation_id="mock-2"))
    assert [e["event"] for e in events] == ["start", "delta", "done"]
    assert events[-1]["provider"] == "mock"


def test_serve_time_checksum_refuses_a_tampered_file(tmp_path):
    model = tmp_path / "m.gguf"
    model.write_bytes(b"original-weights")
    sha = hashlib.sha256(b"original-weights").hexdigest()
    audits: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}],
                                         "usage": {"completion_tokens": 1}})

    gateway = _gateway(_record(str(model), sha), handler, audits)
    assert gateway.chat([{"role": "user", "content": "hi"}])["text"] == "ok"

    model.write_bytes(b"tampered-weights-changed")
    with pytest.raises(InferenceError) as excinfo:
        gateway.chat([{"role": "user", "content": "hi"}])
    assert excinfo.value.code == "model_checksum_mismatch"
    assert excinfo.value.status_code == 409
    assert audits[-1]["outcome"] == "failed"
    assert audits[-1]["detail"]["code"] == "model_checksum_mismatch"


def test_checksum_is_hashed_once_per_file_state(tmp_path, monkeypatch):
    model = tmp_path / "m.gguf"
    model.write_bytes(b"weights")
    sha = hashlib.sha256(b"weights").hexdigest()
    calls: list[Path] = []

    def counted(path: Path) -> str:
        calls.append(path)
        return sha

    monkeypatch.setattr(gw_mod, "_file_sha256", counted)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    gateway = _gateway(_record(str(model), sha), handler, [])
    gateway.chat([{"role": "user", "content": "one"}])
    gateway.chat([{"role": "user", "content": "two"}])
    assert len(calls) == 1


def test_missing_model_file_with_a_pinned_hash_is_refused(tmp_path):
    path = str(tmp_path / "absent.gguf")
    gateway = _gateway(_record(path, "a" * 64), lambda request: httpx.Response(500), [])
    with pytest.raises(InferenceError) as excinfo:
        gateway.chat([{"role": "user", "content": "hi"}])
    assert excinfo.value.code == "model_file_missing"


def test_unknown_kind_is_refused(tmp_path):
    gateway = _gateway(_record(str(tmp_path / "m.gguf"), kind="megatron"),
                       lambda request: httpx.Response(500), [])
    with pytest.raises(InferenceError) as excinfo:
        gateway.chat([{"role": "user", "content": "hi"}])
    assert excinfo.value.code == "unknown_backend_kind"


def test_ollama_kind_uses_its_health_route_and_reports_its_provider(tmp_path):
    paths: list[str] = []
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "m"}]})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"models": [{"name": "m"}]})
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ollama ok"}}]})

    model = tmp_path / "m.gguf"
    model.write_bytes(b"ollama-model-bytes")
    sha = hashlib.sha256(b"ollama-model-bytes").hexdigest()
    gateway = _gateway(_record(str(model), sha, kind="ollama"), handler, [])
    result = gateway.chat([{"role": "user", "content": "hi"}])

    assert paths[0] == "/api/tags"
    assert result["provider"] == "ollama"
    assert result["kind"] == "ollama"
    assert payloads[0]["model"] == MODEL_ID


def test_response_format_and_tools_reach_the_runtime_payload(tmp_path):
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": []})
        payloads.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    model = tmp_path / "m.gguf"
    model.write_bytes(b"payload-model-bytes")
    sha = hashlib.sha256(b"payload-model-bytes").hexdigest()
    gateway = _gateway(_record(str(model), sha), handler, [])
    schema = {"type": "json_schema", "json_schema": {"name": "route", "schema": {}}}
    tool = {"type": "function", "function": {"name": "consult_expert"}}
    result = gateway.chat([{"role": "user", "content": "hi"}],
                          response_format=schema, tools=[tool])

    assert payloads[0]["response_format"] == schema
    assert payloads[0]["tools"] == [tool]
    assert result["agent_tools_enabled"] is True
