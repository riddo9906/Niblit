"""Focused tests for Qdrant profile fallback and named-vector insert shape."""
from __future__ import annotations

from modules.config.qdrant_config import QdrantConfig
from modules.hybrid_qdrant_manager import HybridQdrantManager


def test_qdrant_config_falls_back_to_memory_profile(tmp_path, monkeypatch):
    profile = tmp_path / "memory.env"
    profile.write_text(
        "QDRANT_URL=http://127.0.0.1:6333\n"
        "QDRANT_API_KEY=profile-key\n"
        "NIBLIT_MEMORY_COLLECTION_PREFIX=niblit_lab\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("QDRANT_URL", raising=False)
    monkeypatch.delenv("QDRANT_API_KEY", raising=False)
    monkeypatch.setenv("NIBLIT_MEMORY_LAB_ENV_FILE", str(profile))
    config = QdrantConfig.load()
    assert config.url == "http://127.0.0.1:6333"
    assert config.api_key == "profile-key"
    assert config.prefix == "niblit"


def test_qdrant_config_direct_env_wins(tmp_path, monkeypatch):
    profile = tmp_path / "memory.env"
    profile.write_text("QDRANT_URL=http://127.0.0.1:6333\nQDRANT_API_KEY=profile-key\n", encoding="utf-8")
    monkeypatch.setenv("NIBLIT_MEMORY_LAB_ENV_FILE", str(profile))
    monkeypatch.setenv("QDRANT_URL", "http://env-host:6333")
    monkeypatch.setenv("QDRANT_API_KEY", "env-key")
    config = QdrantConfig.load()
    assert config.url == "http://env-host:6333"
    assert config.api_key == "env-key"


class _FakeClient:
    def __init__(self):
        self.created = []
        self.upserted = []

    def get_collections(self):
        class Result:
            collections = []
        return Result()

    def create_collection(self, collection_name, **kwargs):
        self.created.append((collection_name, kwargs))

    def upsert(self, collection_name, points):
        self.upserted.append((collection_name, points))


def test_insert_wraps_dense_vector_in_named_vector(monkeypatch):
    manager = HybridQdrantManager.__new__(HybridQdrantManager)
    manager._url = "http://127.0.0.1:6333"
    manager._api_key = "k"
    manager._prefix = "niblit"
    manager._collection_default = "niblit_vectors"
    manager._client = _FakeClient()
    manager._known_collections = set()
    manager._lock = __import__("threading").Lock()
    ok = manager.insert(
        "hello",
        {"collection": "niblit_runtime_memory", "doc_id": "d1", "models": ["e5"],
         "payload": {}, "vector": [0.1] * 384},
    )
    assert ok is True
    assert manager._client.created[0][0] == "niblit_runtime_memory"
    created_vectors = manager._client.created[0][1]["vectors_config"]
    assert set(created_vectors) == {"e5"}
    assert created_vectors["e5"].size == 384
    sent = manager._client.upserted[0][1][0]["vector"]
    assert set(sent) == {"e5"}
    assert len(sent["e5"]) == 384
