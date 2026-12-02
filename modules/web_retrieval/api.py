"""HTTP surface for retrieval, mounted into the single Core application.

Design boundary: this router **does not fetch remote URLs**.  Server-side
fetching of caller-supplied URLs is a request-forgery primitive (OWASP SSRF),
so network acquisition stays in the operator-run CLI, where a person chose the
seed and the policy.  The HTTP surface accepts text the caller already holds,
and searches the index that was built locally.

Search responses carry the method configuration and per-hit signal breakdown,
so a caller can tell a BM25 match from a graph-expanded or diversified one.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

router = APIRouter(tags=["retrieval"])


def _store():
    from .cli import database_path
    from .store import Store

    return Store(database_path())


def _engine():
    from .retrieve import SearchEngine

    return SearchEngine(_store())


@router.get("/api/web-retrieval/stats")
def retrieval_stats() -> dict[str, Any]:
    """Index size, entity summary and recent ingestion runs."""
    store = _store()
    return {"available": True, **store.stats()}


@router.get("/api/web-retrieval/search")
def retrieval_search(
    q: str = Query(..., min_length=1, max_length=500, description="search query"),
    top_k: int = Query(8, ge=1, le=50),
    expand: bool = Query(True, description="spreading-activation query expansion"),
    diversify: bool = Query(True, description="MMR diversification"),
    graph: bool = Query(True, description="PageRank authority prior"),
) -> dict[str, Any]:
    """Rank passages with BM25, proximity, authority, expansion, RRF and MMR."""
    try:
        return _engine().search(q, top_k=top_k, expand=expand, diversify=diversify, use_graph=graph)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail={"code": "invalid_query", "message": str(exc)}) from exc


class IngestRequest(BaseModel):
    text: str = Field(..., min_length=1, description="document text to index")
    url: str = Field(..., min_length=1, description="identity/label for the document (URL, path or URN)")
    title: str | None = Field(default=None, description="optional display title")


@router.post("/api/web-retrieval/documents")
def retrieval_ingest(body: IngestRequest) -> dict[str, Any]:
    """Index caller-supplied text.  No remote fetch is performed."""
    from .index import Indexer

    store = _store()
    indexer = Indexer(store)
    payload = body.text if not body.title else f"# {body.title}\n\n{body.text}"
    try:
        result = indexer.ingest_text(payload, url=body.url)
    except Exception as exc:  # ingestion failures are typed, not silent
        raise HTTPException(
            status_code=422, detail={"code": "ingestion_failed", "message": f"{type(exc).__name__}: {exc}"}
        ) from exc
    return {"indexed": result, "index": store.corpus_statistics()}
