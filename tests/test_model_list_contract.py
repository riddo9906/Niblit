"""Contract tests for Core's one model-list contract.

Canonical route: GET /v1/inference/models
Thin alias:     GET /api/models
Both must return the same status, schema and model ids from the same builder.
"""

from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient

import server
from test_inference_bridge import FakeCloudClient, patch_cloud_client

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "contracts" / "niblit.model-list-1.schema.json"
CLOUD_MODELS = [
    "qwen2.5-coder-3b",
    "qwen2.5-0.5b",
    "llama3.2-1b",
    "qwen2.5-0.5b-behaviour",
]


class FourModelCloud(FakeCloudClient):
    async def list_models(self):
        return {
            "object": "list",
            "data": [{"id": model_id, "object": "model"} for model_id in CLOUD_MODELS],
        }


class DownCloud(FakeCloudClient):
    async def list_models(self):
        raise RuntimeError("cloud_unreachable:test")


def _client(monkeypatch, cloud):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    patch_cloud_client(monkeypatch, cloud)
    return TestClient(server.app)


def test_model_list_alias_and_canonical_paths_share_status_schema_ids_and_builder(monkeypatch):
    import jsonschema

    monkeypatch.setattr(server, "_configured_codex_models", lambda: [{
        "id": "codex/gpt-5.6-luna", "object": "model", "owned_by": "codex",
        "availability": "available", "source": "codex_cli", "harness_backed": True,
        "raw_model_api": False, "chat_model_id": "codex/gpt-5.6-luna",
    }])
    monkeypatch.setattr(server, "_configured_antigravity_models", lambda: [{
        "id": "antigravity/gemini-helium-low", "object": "model",
        "owned_by": "antigravity", "availability": "cli_ready_mcp_unavailable",
        "source": "antigravity_cli", "harness_backed": True, "raw_model_api": False,
        "identity": "antigravity.user",
        "chat_model_id": "antigravity/gemini-helium-low",
    }])
    monkeypatch.setattr(server, "_configured_freebuff_models", lambda: [])
    client = _client(monkeypatch, FourModelCloud())
    calls = []
    original = server._build_model_list_payload

    async def spy():
        calls.append(1)
        return await original()

    monkeypatch.setattr(server, "_build_model_list_payload", spy)
    canonical = client.get(server.MODEL_LIST_CANONICAL_PATH)
    alias = client.get(server.MODEL_LIST_ALIAS_PATH)
    assert canonical.status_code == alias.status_code == 200
    assert len(calls) == 2
    schema = json.loads(CONTRACT.read_text(encoding="utf-8"))
    for response in (canonical, alias):
        payload = response.json()
        assert payload["schema"] == "niblit.model-list/1"
        jsonschema.validate(payload, schema)
        assert [item["id"] for item in payload["data"]] == CLOUD_MODELS + [
            "codex/gpt-5.6-luna", "antigravity/gemini-helium-low"]
    assert canonical.json() == alias.json()


def test_model_list_alias_and_canonical_paths_return_same_503_when_cloud_is_down(monkeypatch):
    client = _client(monkeypatch, DownCloud())
    canonical = client.get(server.MODEL_LIST_CANONICAL_PATH)
    alias = client.get(server.MODEL_LIST_ALIAS_PATH)
    assert canonical.status_code == alias.status_code == 503
    assert canonical.json() == alias.json()
    assert canonical.json()["error"]["code"] == "cloud_unreachable"
