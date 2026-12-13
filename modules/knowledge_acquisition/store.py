"""Route acquired records into Niblit's own memory: pinned E5 embed, ledger, sparse index."""
from __future__ import annotations

from typing import Any, Iterable

from .contracts import KnowledgeRecord
from .sparse import SparseKeywordIndex


class KnowledgeStore:
    """The only writer for acquired knowledge.

    The provider supplies text and provenance. Embedding is done by the
    existing memory gateway (pinned multilingual E5), never by a provider.
    """

    def __init__(self, gateway, *, index: SparseKeywordIndex | None = None):
        self.gateway = gateway
        self.index = index or SparseKeywordIndex(gateway.path)

    @property
    def embedding_identity(self) -> tuple[str, str]:
        config = self.gateway.config
        return str(config.model), str(config.revision)

    def store(self, records: Iterable[KnowledgeRecord], *, namespace: str,
              principal: str) -> dict[str, Any]:
        model, revision = self.embedding_identity
        stored: list[dict[str, Any]] = []
        failures: list[dict[str, str]] = []
        for record in records:
            if not isinstance(record, KnowledgeRecord):
                failures.append({"reason": "not_a_knowledge_record"})
                continue
            record = record.with_embedding(model, revision)
            segments = record.chunks()
            try:
                receipt = self.gateway.ingest(
                    segments, source=record.source_url, namespace=namespace,
                    principal=principal, category="semantic",
                    metadata=record.to_metadata(),
                )
            except Exception as exc:
                failures.append({"provider": record.provider,
                                 "source_url": record.source_url,
                                 "reason": type(exc).__name__})
                continue
            ids = list(receipt.get("ids") or [])
            for index, chunk_id in enumerate(ids):
                text = segments[index][0] if index < len(segments) else record.text
                try:
                    self.index.index(chunk_id, namespace=namespace, principal=principal,
                                     text=text, keywords=record.keywords,
                                     entities=record.entities)
                except Exception:
                    # The ledger record is already authoritative; the sparse
                    # index is rebuildable and must not fail the ingestion.
                    pass
            stored.append({
                "provider": record.provider,
                "source_url": record.source_url,
                "ids": ids,
                "verified": bool(receipt.get("verified")),
                "chunks": len(segments),
                "provenance": record.provenance(),
            })
        return {"stored": len(stored), "records": stored, "failures": failures,
                "embedding_model": model, "embedding_version": revision,
                "namespace": namespace, "principal": principal}


__all__ = ["KnowledgeStore"]
