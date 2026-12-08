"""Core-governed native embeddings & Qdrant memory service.

Enforces embedding profile compatibility (dimensions + preprocessing),
domain-scoped collections, provenance metadata, deduplication, and
explicit re-embed migration. Embeddings are local (ONNX e5-small) unless the
operator opts into remote embeddings. Retrieved records are always tagged as
untrusted data (never executable instructions).
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any

import httpx

from modules.native_embedding_provider import EmbeddingRouter, EmbeddingUnavailable

MEMORY_DOMAINS = frozenset({
    "conversation",
    "knowledge",
    "workspace",
    "agent_execution",
    "architecture",
    "long_term",
})

MEMORY_SCOPES = frozenset({"private", "workspace", "global"})


class MemoryGovernanceError(ValueError):
    """Raised on unauthorized scope, invalid domain, or embedding mismatch."""


@dataclass
class EmbeddingProfile:
    profile_id: str
    model_id: str
    dimensions: int
    distance: str = "Cosine"
    max_tokens: int = 512
    query_prefix: str = "query: "
    document_prefix: str = "passage: "
    preprocessing_version: str = "niblit.e5-prefix/1"
    normalize: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class EmbeddingProfileRegistry:
    def __init__(self) -> None:
        self._profiles: dict[str, EmbeddingProfile] = {
            "e5-small-onnx-384": EmbeddingProfile(
                profile_id="e5-small-onnx-384",
                model_id="intfloat/multilingual-e5-small",
                dimensions=384,
                distance="Cosine",
                max_tokens=512,
                query_prefix="query: ",
                document_prefix="passage: ",
            )
        }
        self._active_id = "e5-small-onnx-384"

    def get(self, profile_id: str | None = None) -> EmbeddingProfile:
        pid = profile_id or self._active_id
        prof = self._profiles.get(pid)
        if not prof:
            raise MemoryGovernanceError(f"unknown_embedding_profile:{pid}")
        return prof

    def register(self, profile: EmbeddingProfile) -> EmbeddingProfile:
        if profile.dimensions <= 0:
            raise MemoryGovernanceError("embedding_dimensions_must_be_positive")
        self._profiles[profile.profile_id] = profile
        return profile

    def list_profiles(self) -> list[dict[str, Any]]:
        return [p.to_dict() for p in self._profiles.values()]


class NativeMemoryService:
    """Core-governed Qdrant retrieval + embedding dimension guard."""

    def __init__(
        self,
        *,
        qdrant_url: str | None = None,
        qdrant_api_key: str | None = None,
        cloud_url: str | None = None,
        collection_prefix: str | None = None,
        embedding_router: EmbeddingRouter | None = None,
        allow_remote_embeddings: bool | None = None,
    ) -> None:
        self.qdrant_url = (qdrant_url or os.getenv("QDRANT_URL") or "http://127.0.0.1:6333").rstrip("/")
        self.qdrant_api_key = (qdrant_api_key if qdrant_api_key is not None else os.getenv("QDRANT_API_KEY", "")).strip()
        self.cloud_url = (cloud_url or os.getenv("NIBLIT_CLOUD_SERVER_URL") or "http://127.0.0.1:8791").rstrip("/")
        self.prefix = (collection_prefix or os.getenv("QDRANT_COLLECTION_PREFIX") or "niblit").strip()
        self.profiles = EmbeddingProfileRegistry()
        self.embedder = embedding_router or EmbeddingRouter(
            cloud_url=self.cloud_url,
            allow_remote=allow_remote_embeddings,
        )

    def embedding_availability(self) -> dict[str, Any]:
        return self.embedder.availability()

    def _qdrant_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.qdrant_api_key:
            headers["api-key"] = self.qdrant_api_key
        return headers

    def collection_name(self, domain: str, profile_id: str | None = None) -> str:
        dom = domain.strip().lower()
        if dom not in MEMORY_DOMAINS:
            raise MemoryGovernanceError(f"invalid_memory_domain:{domain}")
        prof = self.profiles.get(profile_id)
        safe_prof = prof.profile_id.replace("-", "_")
        return f"{self.prefix}_{dom}_{safe_prof}"

    def health(self, *, transport: httpx.BaseTransport | None = None) -> dict[str, Any]:
        with httpx.Client(timeout=4.0, trust_env=False, transport=transport) as client:
            try:
                hz = client.get(f"{self.qdrant_url}/healthz")
                cols = client.get(f"{self.qdrant_url}/collections", headers=self._qdrant_headers())
                collections = []
                if cols.status_code == 200:
                    collections = [c.get("name") for c in (cols.json().get("result", {}).get("collections") or [])]
                return {
                    "healthy": hz.status_code == 200 or cols.status_code == 200,
                    "qdrant_url": self.qdrant_url,
                    "auth_configured": bool(self.qdrant_api_key),
                    "collections_status": cols.status_code,
                    "collections": collections,
                    "active_embedding_profile": self.profiles.get().to_dict(),
                }
            except httpx.HTTPError as exc:
                return {
                    "healthy": False,
                    "qdrant_url": self.qdrant_url,
                    "error": str(exc),
                    "active_embedding_profile": self.profiles.get().to_dict(),
                }

    def embed_with_disclosure(
        self,
        texts: list[str],
        *,
        input_type: str = "passage",
        profile_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> tuple[list[list[float]], EmbeddingProfile, dict[str, Any]]:
        """Embed locally by default; remote only with explicit opt-in."""
        prof = self.profiles.get(profile_id)
        try:
            vectors, disclosure = self.embedder.embed(texts, input_type=input_type)
        except EmbeddingUnavailable as exc:
            raise MemoryGovernanceError(f"embedding_unavailable:{exc.code}") from exc
        if len(vectors) != len(texts):
            raise MemoryGovernanceError("embedding_count_mismatch")
        for vec in vectors:
            if len(vec) != prof.dimensions:
                raise MemoryGovernanceError(
                    f"embedding_dimension_mismatch:expected={prof.dimensions},got={len(vec)}"
                )
        return vectors, prof, disclosure

    def embed_texts(
        self,
        texts: list[str],
        *,
        input_type: str = "passage",
        profile_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> tuple[list[list[float]], EmbeddingProfile]:
        vectors, prof, _disclosure = self.embed_with_disclosure(
            texts, input_type=input_type, profile_id=profile_id, transport=transport,
        )
        return vectors, prof

    def ensure_collection(
        self,
        domain: str,
        *,
        profile_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> str:
        prof = self.profiles.get(profile_id)
        col = self.collection_name(domain, prof.profile_id)
        try:
            with httpx.Client(timeout=6.0, trust_env=False, transport=transport) as client:
                return self._ensure_collection_request(client, col, domain, prof)
        except httpx.HTTPError as exc:
            raise MemoryGovernanceError(f"qdrant_unavailable:{type(exc).__name__}") from exc

    def _ensure_collection_request(
        self, client: httpx.Client, col: str, domain: str, prof: EmbeddingProfile,
    ) -> str:
        info = client.get(f"{self.qdrant_url}/collections/{col}", headers=self._qdrant_headers())
        if info.status_code == 200:
            cfg = info.json().get("result", {}).get("config", {}).get("params", {}).get("vectors", {})
            existing_size = cfg.get("size") if isinstance(cfg, dict) else None
            if existing_size is not None and int(existing_size) != prof.dimensions:
                raise MemoryGovernanceError(
                    f"collection_dimension_conflict:{col}:expected={prof.dimensions},actual={existing_size}"
                )
            return col
        create = client.put(
            f"{self.qdrant_url}/collections/{col}",
            headers=self._qdrant_headers(),
            json={
                "vectors": {"size": prof.dimensions, "distance": prof.distance},
                "metadata": {"embedding_profile_id": prof.profile_id, "domain": domain},
            },
        )
        create.raise_for_status()
        return col

    def _find_by_content_hash(
        self,
        collection: str,
        content_hash: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> str | None:
        """Return an existing point id for identical content, or None."""
        try:
            with httpx.Client(timeout=6.0, trust_env=False, transport=transport) as client:
                resp = client.post(
                    f"{self.qdrant_url}/collections/{collection}/points/scroll",
                    headers=self._qdrant_headers(),
                    json={
                        "filter": {"must": [{"key": "content_hash", "match": {"value": content_hash}}]},
                        "limit": 1,
                        "with_payload": False,
                    },
                )
                if resp.status_code != 200:
                    return None
                points = resp.json().get("result", {}).get("points") or []
                return str(points[0].get("id")) if points else None
        except (httpx.HTTPError, ValueError, AttributeError):
            return None

    def upsert_document(
        self,
        *,
        domain: str,
        text: str,
        source_ref: str,
        scope: str = "workspace",
        metadata: dict[str, Any] | None = None,
        profile_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> dict[str, Any]:
        if scope not in MEMORY_SCOPES:
            raise MemoryGovernanceError(f"invalid_memory_scope:{scope}")
        col = self.ensure_collection(domain, profile_id=profile_id, transport=transport)
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
        existing = self._find_by_content_hash(col, content_hash, transport=transport)
        prof = self.profiles.get(profile_id)
        if existing is not None:
            return {
                "collection": col,
                "point_id": existing,
                "content_hash": content_hash,
                "embedding_profile_id": prof.profile_id,
                "dimensions": prof.dimensions,
                "deduplicated": True,
            }
        vectors, prof = self.embed_texts([text], input_type="passage", profile_id=profile_id, transport=transport)
        point_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{domain}:{content_hash}"))
        payload = {
            **(metadata or {}),
            "text": text,
            "domain": domain,
            "scope": scope,
            "source_ref": source_ref,
            "content_hash": content_hash,
            "embedding_profile_id": prof.profile_id,
            "preprocessing_version": prof.preprocessing_version,
            "timestamp": time.time(),
            "untrusted_content": True,
        }
        try:
            with httpx.Client(timeout=8.0, trust_env=False, transport=transport) as client:
                resp = client.put(
                    f"{self.qdrant_url}/collections/{col}/points?wait=true",
                    headers=self._qdrant_headers(),
                    json={"points": [{"id": point_id, "vector": vectors[0], "payload": payload}]},
                )
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise MemoryGovernanceError(f"qdrant_unavailable:{type(exc).__name__}") from exc
        return {
            "collection": col,
            "point_id": point_id,
            "content_hash": content_hash,
            "embedding_profile_id": prof.profile_id,
            "dimensions": prof.dimensions,
            "deduplicated": False,
        }

    def search_documents(
        self,
        *,
        domain: str,
        query: str,
        limit: int = 5,
        scope: str | None = None,
        profile_id: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> dict[str, Any]:
        if scope is not None and scope not in MEMORY_SCOPES:
            raise MemoryGovernanceError(f"invalid_memory_scope:{scope}")
        col = self.collection_name(domain, profile_id)
        vectors, prof = self.embed_texts([query], input_type="query", profile_id=profile_id, transport=transport)
        body: dict[str, Any] = {
            "vector": vectors[0],
            "limit": max(1, min(50, int(limit))),
            "with_payload": True,
        }
        if scope:
            body["filter"] = {"must": [{"key": "scope", "match": {"value": scope}}]}
        try:
            with httpx.Client(timeout=8.0, trust_env=False, transport=transport) as client:
                resp = client.post(
                    f"{self.qdrant_url}/collections/{col}/points/search",
                    headers=self._qdrant_headers(),
                    json=body,
                )
                if resp.status_code == 404:
                    return {"collection": col, "results": [], "embedding_profile_id": prof.profile_id}
                resp.raise_for_status()
                hits = resp.json().get("result") or []
        except httpx.HTTPError as exc:
            raise MemoryGovernanceError(f"qdrant_unavailable:{type(exc).__name__}") from exc
        results = []
        for hit in hits:
            pl = dict(hit.get("payload") or {})
            pl["untrusted_content"] = True
            results.append({
                "id": hit.get("id"),
                "score": hit.get("score"),
                "payload": pl,
            })
        return {"collection": col, "results": results, "embedding_profile_id": prof.profile_id}

    def reembed_domain(
        self,
        *,
        domain: str,
        source_profile_id: str,
        target_profile_id: str,
        limit: int = 256,
        transport: httpx.BaseTransport | None = None,
    ) -> dict[str, Any]:
        """Copy a domain's text into the target profile's collection.

        The source collection is never rewritten: a re-embed is a new
        collection plus a copied payload, so retrieval can be compared and
        rolled back. Idempotent - point ids derive from domain + content hash,
        so replaying the same batch overwrites rather than duplicates.
        """
        if source_profile_id == target_profile_id:
            raise MemoryGovernanceError("reembed_requires_distinct_profiles")
        src = self.collection_name(domain, source_profile_id)
        self.profiles.get(target_profile_id)  # reject an unknown target profile
        dst = self.ensure_collection(domain, profile_id=target_profile_id, transport=transport)
        with httpx.Client(timeout=20.0, trust_env=False, transport=transport) as client:
            resp = client.post(
                f"{self.qdrant_url}/collections/{src}/points/scroll",
                headers=self._qdrant_headers(),
                json={"limit": max(1, min(1024, int(limit))), "with_payload": True, "with_vector": False},
            )
            if resp.status_code == 404:
                return {"source_collection": src, "target_collection": dst,
                        "scanned": 0, "written": 0, "missing_source": True}
            resp.raise_for_status()
            points = resp.json().get("result", {}).get("points") or []

        items = [
            (str(payload.get("text") or ""), payload)
            for payload in (dict(point.get("payload") or {}) for point in points)
        ]
        items = [(text, payload) for text, payload in items if text]
        if not items:
            return {"source_collection": src, "target_collection": dst,
                    "source_profile_id": source_profile_id,
                    "target_profile_id": target_profile_id,
                    "scanned": len(points), "written": 0}

        # One embedding batch, one write: re-embedding must not be N round trips.
        vectors, prof = self.embed_texts(
            [text for text, _ in items], input_type="passage",
            profile_id=target_profile_id, transport=transport,
        )
        records = []
        for (text, payload), vector in zip(items, vectors):
            content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            records.append({
                "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{domain}:{content_hash}")),
                "vector": vector,
                "payload": {
                    **{k: v for k, v in payload.items()
                       if k not in {"text", "content_hash", "embedding_profile_id",
                                    "preprocessing_version", "timestamp"}},
                    "text": text,
                    "domain": domain,
                    "content_hash": content_hash,
                    "embedding_profile_id": prof.profile_id,
                    "preprocessing_version": prof.preprocessing_version,
                    "timestamp": time.time(),
                    "untrusted_content": True,
                },
            })
        try:
            with httpx.Client(timeout=30.0, trust_env=False, transport=transport) as client:
                resp = client.put(
                    f"{self.qdrant_url}/collections/{dst}/points?wait=true",
                    headers=self._qdrant_headers(),
                    json={"points": records},
                )
                resp.raise_for_status()
        except httpx.HTTPError as exc:
            raise MemoryGovernanceError(f"qdrant_unavailable:{type(exc).__name__}") from exc
        return {
            "source_collection": src,
            "target_collection": dst,
            "source_profile_id": source_profile_id,
            "target_profile_id": prof.profile_id,
            "scanned": len(points),
            "written": len(records),
        }
