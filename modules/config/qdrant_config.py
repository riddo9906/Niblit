import os
from dataclasses import dataclass
from typing import Optional


def _profile_values() -> dict:
    """Read the private memory-laboratory profile when direct Qdrant env is absent."""
    path = os.getenv("NIBLIT_MEMORY_LAB_ENV_FILE", "").strip()
    if not path:
        return {}
    try:
        from dotenv import dotenv_values
        return {key: value for key, value in dotenv_values(path).items() if value is not None}
    except Exception:
        return {}


@dataclass
class QdrantConfig:
    url: str
    api_key: Optional[str]
    collection: str
    prefix: str

    @staticmethod
    def load() -> "QdrantConfig":
        profile = _profile_values()
        url = os.getenv("QDRANT_URL") or profile.get("QDRANT_URL") or "http://localhost:6333"
        api_key = os.getenv("QDRANT_API_KEY") or profile.get("QDRANT_API_KEY") or None
        collection = os.getenv("QDRANT_COLLECTION") or profile.get("QDRANT_COLLECTION") or "niblit_vectors"
        prefix = os.getenv("QDRANT_COLLECTION_PREFIX") or profile.get("QDRANT_COLLECTION_PREFIX") or "niblit"
        return QdrantConfig(url=url, api_key=api_key, collection=collection, prefix=prefix)
