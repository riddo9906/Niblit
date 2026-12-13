"""Hybrid retrieval over acquired knowledge: meaning + exact words, then rerank.

The dense and lexical candidates come from the existing governed memory
gateway (``MemoryGateway.retrieve``) which already fuses Qdrant with the FTS5
lexical table. This layer adds the sparse keyword index (exact words and
identifiers), keeps only approved providers, and reranks the top passages with
a small, explainable score. Nothing here changes the embedding space.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from .contracts import APPROVED_PROVIDERS, tokens
from .sparse import SparseKeywordIndex

RRF_K = 60


def _rrf(rank: int) -> float:
    return 1.0 / (RRF_K + rank + 1)


def _overlap(query_terms: set[str], text: str) -> float:
    if not query_terms:
        return 0.0
    body = set(tokens(text))
    return len(query_terms & body) / float(len(query_terms))


class KnowledgeRetriever:
    def __init__(self, gateway, *, index: SparseKeywordIndex | None = None):
        self.gateway = gateway
        self.index = index or SparseKeywordIndex(gateway.path)

    def retrieve(self, topic: str, *, namespace: str, principal: str,
                 limit: int = 3) -> dict[str, Any]:
        text = str(topic or "").strip()
        if not text:
            raise ValueError("a topic is required for retrieval")
        issues: list[str] = []
        query_terms = {term for term in tokens(text) if len(term) > 2}
        candidates: dict[str, dict[str, Any]] = {}
        try:
            recalled = self.gateway.retrieve(text, namespace=namespace, principal=principal,
                                             limit=min(20, max(8, limit * 4)))
        except Exception as exc:
            recalled = {"results": [], "issues": [type(exc).__name__], "mode": "unavailable"}
        issues.extend(recalled.get("issues") or [])
        for rank, hit in enumerate(recalled.get("results") or []):
            key = str(hit.get("id") or "")
            if not key:
                continue
            candidates[key] = {"hit": hit, "score": _rrf(rank), "dense_rank": rank,
                               "sparse_rank": None}
        try:
            exact = self.index.search(text, namespace=namespace, principal=principal, limit=32)
        except Exception as exc:
            exact = {}
            issues.append("sparse_index:" + type(exc).__name__)
        for rank, (key, weight) in enumerate(sorted(exact.items(), key=lambda item: -item[1])):
            entry = candidates.setdefault(key, {"hit": None, "score": 0.0,
                                                "dense_rank": None, "sparse_rank": None})
            entry["score"] += _rrf(rank)
            entry["sparse_rank"] = rank
            entry["weight"] = weight

        missing = [key for key, entry in candidates.items() if entry["hit"] is None]
        for key, payload in self._payloads(missing, namespace=namespace, principal=principal):
            if key in candidates:
                hit = payload
                candidates[key]["hit"] = hit

        ranked = []
        for key, entry in candidates.items():
            hit = entry["hit"]
            if not hit:
                continue
            provenance = dict(hit.get("provenance") or {})
            provider = str(provenance.get("provider") or "")
            if provider and provider not in APPROVED_PROVIDERS:
                continue
            content = str(hit.get("content") or "")
            overlap = _overlap(query_terms, content)
            confidence = float(hit.get("confidence") or 0.0)
            final = entry["score"] + 0.35 * overlap + 0.10 * confidence
            ranked.append({
                "id": key,
                "content": content,
                "text": content,
                "citation": str(hit.get("citation") or provenance.get("source_url") or ""),
                "source_location": str(hit.get("citation") or provenance.get("source_url") or ""),
                "source_type": f"{provider or 'memory'}_knowledge",
                "provider": provider or "memory",
                "title": str(provenance.get("title") or ""),
                "published_at": str(provenance.get("published_at") or ""),
                "licence": str(provenance.get("licence") or ""),
                "document_id": str(provenance.get("document_id") or ""),
                "document_version": str(provenance.get("document_version") or ""),
                "keywords": list(provenance.get("keywords") or []),
                "entities": list(provenance.get("entities") or []),
                "verification": "unverified",
                "confidence": confidence,
                "score": round(final, 6),
                "dense_rank": entry["dense_rank"],
                "sparse_rank": entry["sparse_rank"],
                "matched_terms": sorted(query_terms & set(tokens(content)))[:12],
            })
        ranked.sort(key=lambda item: item["score"], reverse=True)
        wanted = max(1, min(limit, 10))
        # Simple diversity cap: at most two passages from one provider, then
        # fill the remaining slots by score. A citation set from one source is
        # weaker evidence than the same count from different providers.
        selected: list[dict[str, Any]] = []
        per_provider: dict[str, int] = {}
        for item in ranked:
            if per_provider.get(item["provider"], 0) >= 2:
                continue
            selected.append(item)
            per_provider[item["provider"]] = per_provider.get(item["provider"], 0) + 1
            if len(selected) == wanted:
                break
        if len(selected) < wanted:
            for item in ranked:
                if item not in selected:
                    selected.append(item)
                if len(selected) == wanted:
                    break
        selected.sort(key=lambda item: item["score"], reverse=True)
        return {
            "topic": text,
            "passages": selected,
            "citations": [item["citation"] for item in selected],
            "providers": sorted({item["provider"] for item in selected}),
            "issues": issues,
            "mode": "hybrid" if not issues else "hybrid_degraded",
            "candidate_count": len(candidates),
            "policy": "imported_knowledge_is_unverified",
        }

    def _payloads(self, ids: Iterable[str], *, namespace: str, principal: str):
        wanted = [key for key in ids if key]
        if not wanted:
            return []
        found = []
        with self.gateway.db() as db:
            for offset in range(0, len(wanted), 200):
                batch = wanted[offset:offset + 200]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    "SELECT id,payload FROM records WHERE id IN (" + placeholders + ")"
                    " AND namespace=? AND principal=? AND active=1 AND projection='verified'",
                    (*batch, namespace, principal),
                ).fetchall()
                for row in rows:
                    import json
                    payload = json.loads(row["payload"])
                    if payload.get("verification") == "rejected":
                        continue
                    found.append((row["id"], {
                        "id": row["id"],
                        "content": payload.get("content", ""),
                        "citation": payload.get("source_location", ""),
                        "confidence": payload.get("confidence", 0.0),
                        "verification": payload.get("verification", "unverified"),
                        "provenance": payload.get("provenance") or {},
                    }))
        return found


__all__ = ["KnowledgeRetriever"]
