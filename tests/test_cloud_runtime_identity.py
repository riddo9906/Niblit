from __future__ import annotations

import json
import urllib.request

from modules.unified_runtime import probe_cloud_runtime_identity, resolve_cloud_backend_url


class _Response:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, limit):
        assert limit == 65536
        return json.dumps(self.payload).encode("utf-8")


class _Opener:
    def __init__(self, payload):
        self.payload = payload
        self.urls = []

    def open(self, request, timeout):
        self.urls.append((request.full_url, timeout))
        return _Response(self.payload)


def test_cloud_backend_url_resolves_the_effective_configured_route():
    assert resolve_cloud_backend_url({
        "NIBLIT_CLOUD_SERVER_URL": "http://127.0.0.1:8791/",
        "NIBLIT_CLOUD_URL": "http://127.0.0.1:9999",
    }) == "http://127.0.0.1:8791"
    assert resolve_cloud_backend_url({"NIBLIT_CLOUD_URL": "http://127.0.0.1:9001"}) == "http://127.0.0.1:9001"
    assert resolve_cloud_backend_url({"NIBLIT_CLOUD_SERVER_PRIMARY_PORT": "8899"}) == "http://127.0.0.1:8899"
    assert resolve_cloud_backend_url({}) == "http://127.0.0.1:8791"


def test_cloud_identity_reports_configured_default_model_without_model_path(monkeypatch):
    opener = _Opener({
        "runtime": "niblit_cognitive_cloud_runtime",
        "version": "2",
        "phase": "ready",
        "default_model": {
            "model_id": "qwen2.5-coder-3b",
            "model_path": "D:/models/private-model-path.gguf",
        },
    })
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: opener)

    result = probe_cloud_runtime_identity("http://127.0.0.1:8791")

    assert result == {
        "status": "reachable",
        "runtime_name": "niblit_cognitive_cloud_runtime",
        "version": "2",
        "phase": "ready",
        "default_model": "qwen2.5-coder-3b",
        "source": "/v1/runtime/status",
    }
    assert opener.urls[0][0] == "http://127.0.0.1:8791/v1/runtime/status"


def test_cloud_identity_probe_is_loopback_and_port_allowlisted(monkeypatch):
    called = []
    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: called.append(True))

    assert probe_cloud_runtime_identity("https://example.com:8791")["status"] == "not_probed"
    assert probe_cloud_runtime_identity("http://127.0.0.1:8801")["status"] == "not_probed"
    assert probe_cloud_runtime_identity("http://127.0.0.1:8791/path")["status"] == "not_probed"
    assert called == []


def test_cloud_identity_missing_url_and_unavailable_service_are_explicit(monkeypatch):
    assert probe_cloud_runtime_identity("") == {
        "status": "not_configured",
        "reason": "cloud_backend_url_missing",
    }

    def fail_open(*args, **kwargs):
        raise TimeoutError("timeout")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *handlers: type(
        "Opener", (), {"open": staticmethod(fail_open)}
    )())
    result = probe_cloud_runtime_identity("http://localhost:8791")
    assert result == {"status": "unavailable", "reason": "TimeoutError"}
