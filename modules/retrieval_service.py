#!/usr/bin/env python3
"""
modules/retrieval_service.py — one retrieval path over Niblit's retrieval stacks.

Before this module Niblit had four retrieval stacks with no shared entry point:

===================  ==============================================  ==========
stack                what it answers                                 cost
===================  ==============================================  ==========
``web_retrieval``    lexical passages: BM25, proximity, PageRank,      ~0.1 s
                     spreading activation, RRF, MMR
``graph_rag``        authoritative Tier-1 facts and Tier-2 stats       ~0 s
``vector_store``     dense/embedding similarity (Qdrant/FAISS/mem)     model load
``knowledge_        multi-hop spreading activation over the memory    ~7 s
comprehension``      graph (SECA)
===================  ==============================================  ==========

Each was reachable from a different caller, so chat, agents and the CLI could
disagree about what Niblit "knows".  This module is the single query and
ingestion surface: it consults the configured sources, fuses their rankings,
and reports which source produced each hit.

Fusion uses **Reciprocal Rank Fusion** (Cormack, Clarke & Büttcher, 2009) —
``Σ 1 / (k + rank)`` with ``k = 60`` — because the sources produce
incomparable scores (BM25 totals are unbounded, cosine similarity is
``[-1, 1]``, SECA scores are activation counts).  RRF needs only the ranks, so
no source can dominate through scale alone.  Authoritative graph facts are not
rank-fused: an exact ``subject predicate object`` match outranks any text
similarity, which is the same priority rule ``graph_rag`` already documents
(Tier 1 > Tier 2 > Tier 3).

Source selection
----------------
``NIBLIT_RETRIEVAL_SOURCES`` is a comma-separated list drawn from
``passages``, ``facts``, ``vectors`` and ``graph``.  The default is
``passages,facts``: both are fast (the passage index is a local SQLite file and
the fact store is in memory), so they are safe on a per-turn chat path.

``vectors`` and ``graph`` are **opt-in on purpose**:

* ``vectors`` constructs a ``VectorStore``, which loads a sentence-transformer
  model (and downloads it on first use) — seconds of latency and network
  traffic that must not happen inside a request.
* ``graph`` constructs the SECA memory graph; measured on this tree at 12.6 s
  to build and 7.2 s per query.

Every source is failure-isolated: an unavailable or broken backend is recorded
in ``degraded`` with its reason and simply contributes nothing, so retrieval
degrades instead of failing a chat turn.

Usage::

    from modules.retrieval_service import get_retrieval_service

    service = get_retrieval_service()
    result = service.search("rotary positional embeddings", top_k=5)
    print(result["provenance"])       # {"passages": 5, "facts": 0}
    print(service.render(result["hits"]))   # prompt-ready context block

    service.ingest("# Notes\\n\\nRoPE rotates query and key vectors.",
                   url="urn:notes:rope", title="RoPE notes")
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

log = logging.getLogger("Niblit.Retrieval")

#: Fusion constant from Cormack et al. (2009); keep in step with
#: ``modules.web_retrieval.retrieve.RRF_K``.
RRF_K = 60

#: Sources this service knows how to consult.
KNOWN_SOURCES = ("passages", "facts", "vectors", "graph")

#: Fast, local sources consulted by default.
DEFAULT_SOURCES = ("passages", "facts")

#: Maximum characters in a rendered context block.
DEFAULT_MAX_CHARS = 2400

#: Per-hit excerpt length inside a rendered context block.
EXCERPT_CHARS = 320

#: Facts are authoritative; Tier 2 statistics rank below Tier 1 facts.
_FACT_WEIGHTS = {"tier1_hits": 1.0, "tier2_hits": 0.8}


def configured_sources() -> tuple[str, ...]:
    """Return the enabled source names, honouring ``NIBLIT_RETRIEVAL_SOURCES``."""
    raw = ""
    try:
        import os

        raw = os.environ.get("NIBLIT_RETRIEVAL_SOURCES", "").strip()
    except Exception:  # pragma: no cover - os is always importable
        raw = ""
    if not raw:
        return DEFAULT_SOURCES
    names = tuple(part.strip().lower() for part in raw.split(",") if part.strip())
    valid = tuple(name for name in names if name in KNOWN_SOURCES)
    if not valid:
        log.warning("[Retrieval] ignoring NIBLIT_RETRIEVAL_SOURCES=%r (no known source)", raw)
        return DEFAULT_SOURCES
    return valid


def _normalise(text: str) -> str:
    return " ".join((text or "").split())


def _key(text: str) -> str:
    """Collapse text to a comparison key so the same passage is counted once."""
    return _normalise(text).lower()[:240]


def _truncate(text: str, limit: int = EXCERPT_CHARS) -> str:
    text = _normalise(text)
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit(" ", 1)[0]
    return cut + "…"


def _quad_text(quad: Any) -> str:
    """Render an SPOC quad as a readable sentence."""
    try:
        subject, predicate, obj = quad[0], quad[1], quad[2]
        context = quad[3] if len(quad) > 3 else ""
    except Exception:  # pragma: no cover - defensive
        return str(quad)
    statement = f"{subject} {str(predicate).replace('_', ' ')} {obj}"
    return f"{statement} ({context})" if context else statement


@dataclass
class Hit:
    """One retrieved item with the source(s) that produced it."""

    text: str
    sources: list[str] = field(default_factory=list)
    score: float = 0.0
    title: str = ""
    url: str = ""
    authoritative: bool = False
    ranks: dict[str, int] = field(default_factory=dict)
    scores: dict[str, float] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def source(self) -> str:
        return "+".join(self.sources) if self.sources else ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "source": self.source,
            "sources": list(self.sources),
            "score": round(float(self.score), 6),
            "title": self.title,
            "url": self.url,
            "authoritative": self.authoritative,
            "ranks": dict(self.ranks),
            "scores": {key: round(float(value), 6) for key, value in self.scores.items()},
            "meta": dict(self.meta),
        }


class RetrievalService:
    """Fused retrieval over Niblit's passage index and knowledge graph.

    Every backend is resolved lazily and once: a backend that cannot be built
    is recorded in :attr:`degraded` and never retried, so a failing source does
    not add latency to every subsequent query.

    Parameters
    ----------
    store_path:
        Passage-index SQLite file.  Defaults to the ``web_retrieval`` CLI
        database (``NIBLIT_RETRIEVAL_DB`` or ``runtime/web_retrieval``).
    passage_engine, graph_pipeline, vector_store, knowledge_graph:
        Pre-built backends; supplying one bypasses lazy construction (used by
        tests and by callers that already hold a shared instance).
    sources:
        Source names to consult.  Defaults to :func:`configured_sources`.
    max_chars:
        Cap for :meth:`render` / :meth:`context`.
    """

    def __init__(
        self,
        *,
        store_path: str | Path | None = None,
        passage_engine: Any = None,
        graph_pipeline: Any = None,
        vector_store: Any = None,
        knowledge_graph: Any = None,
        sources: Sequence[str] | None = None,
        max_chars: int = DEFAULT_MAX_CHARS,
        rrf_k: int = RRF_K,
        per_source: int = 8,
    ) -> None:
        self._store_path = store_path
        self._passages = passage_engine
        self._facts_pipeline = graph_pipeline
        self._vectors = vector_store
        self._graph = knowledge_graph
        self.sources = tuple(sources) if sources else configured_sources()
        unknown = [name for name in self.sources if name not in KNOWN_SOURCES]
        if unknown:
            raise ValueError(f"unknown retrieval sources: {', '.join(unknown)}")
        self.max_chars = int(max_chars)
        self.rrf_k = int(rrf_k)
        self.per_source = int(per_source)
        self.degraded: dict[str, str] = {}
        self._lock = threading.Lock()

    # -- backend resolution ------------------------------------------------
    def _passage_engine(self, *, create: bool = False) -> Any:
        """Resolve the passage index.

        ``create`` is only set by ingestion: a search against a missing index
        fails with a clear message instead of silently creating an empty one.
        """
        with self._lock:
            if self._passages is not None:
                return self._passages
            if "passages" in self.degraded and not create:
                return None
            try:
                from modules.web_retrieval.cli import database_path
                from modules.web_retrieval.retrieve import SearchEngine
                from modules.web_retrieval.store import Store

                path = Path(self._store_path) if self._store_path else database_path()
                if not Path(path).exists() and not create:
                    raise FileNotFoundError(
                        f"passage index not built at {path} (run: python -m modules.web_retrieval ingest ...)"
                    )
                self._passages = SearchEngine(Store(path))
                self.degraded.pop("passages", None)
                return self._passages
            except Exception as exc:
                self.degraded["passages"] = f"{type(exc).__name__}: {exc}"
                log.debug("[Retrieval] passages unavailable: %s", exc)
                return None

    def _graph_pipeline(self) -> Any:
        """Resolve the fact store once.

        Held under the same lock as the passage engine: without it two threads
        handling their first chat turn can both construct the pipeline, which
        loads the fact store twice and can leave a half-initialised instance
        visible to the loser of the race.
        """
        with self._lock:
            if self._facts_pipeline is not None:
                return self._facts_pipeline
            if "facts" in self.degraded:
                return None
            try:
                from modules.graph_rag import get_graph_rag_pipeline

                self._facts_pipeline = get_graph_rag_pipeline()
                return self._facts_pipeline
            except Exception as exc:
                self.degraded["facts"] = f"{type(exc).__name__}: {exc}"
                log.debug("[Retrieval] fact store unavailable: %s", exc)
                return None

    def _vector_backend(self) -> Any:
        with self._lock:
            if self._vectors is not None:
                return self._vectors
            if "vectors" in self.degraded:
                return None
            try:
                from modules.vector_store import VectorStore

                self._vectors = VectorStore()
                return self._vectors
            except Exception as exc:
                self.degraded["vectors"] = f"{type(exc).__name__}: {exc}"
                log.debug("[Retrieval] dense backend unavailable: %s", exc)
                return None

    def _knowledge_backend(self) -> Any:
        with self._lock:
            if self._graph is not None:
                return self._graph
            if "graph" in self.degraded:
                return None
            try:
                from modules.knowledge_comprehension import get_knowledge_comprehension

                self._graph = get_knowledge_comprehension()
                return self._graph
            except Exception as exc:
                self.degraded["graph"] = f"{type(exc).__name__}: {exc}"
                log.debug("[Retrieval] memory graph unavailable: %s", exc)
                return None

    # -- per-source retrieval ---------------------------------------------
    def _fact_hits(self, query: str, limit: int) -> tuple[list[Hit], str]:
        """Tier-1/Tier-2 facts plus the tiered conflict-resolution prompt.

        ``fact_lookup`` is preferred over ``query`` because the latter also
        searches Tier 3, which loads an embedding model for a lookup that needs
        no vectors at all.
        """
        pipeline = self._graph_pipeline()
        if pipeline is None:
            return [], ""
        try:
            if hasattr(pipeline, "fact_lookup"):
                result = pipeline.fact_lookup(query)
            else:
                result = pipeline.query(query, top_k=limit)
        except Exception as exc:
            self.degraded["facts"] = f"{type(exc).__name__}: {exc}"
            log.debug("[Retrieval] fact query failed: %s", exc)
            return [], ""
        hits: list[Hit] = []
        seen: set[str] = set()
        for name, weight in _FACT_WEIGHTS.items():
            for quad in result.get(name, []) or []:
                text = _quad_text(quad)
                key = _key(text)
                if not key or key in seen:
                    continue
                seen.add(key)
                hits.append(
                    Hit(text=text, sources=["facts"], score=weight, authoritative=True, meta={"tier": name})
                )
        prompt = ""
        if result.get("tier1_hits") or result.get("tier2_hits"):
            prompt = str(result.get("system_prompt", "") or "")
        return hits, prompt

    def _passage_hits(self, query: str, limit: int) -> list[Hit]:
        engine = self._passage_engine()
        if engine is None:
            return []
        try:
            result = engine.search(query, top_k=limit)
        except Exception as exc:
            self.degraded["passages"] = f"{type(exc).__name__}: {exc}"
            log.debug("[Retrieval] passage search failed: %s", exc)
            return []
        return [
            Hit(
                text=str(item.get("text", "")),
                sources=["passages"],
                score=float(item.get("score", 0.0)),
                title=str(item.get("title", "") or ""),
                url=str(item.get("url", "") or ""),
                meta={"heading": item.get("heading", ""), "signals": item.get("signals", {})},
            )
            for item in result.get("hits", [])
            if str(item.get("text", "")).strip()
        ]

    def _vector_hits(self, query: str, limit: int) -> list[Hit]:
        backend = self._vector_backend()
        if backend is None:
            return []
        try:
            results = backend.search(query, top_k=limit)
        except Exception as exc:
            self.degraded["vectors"] = f"{type(exc).__name__}: {exc}"
            log.debug("[Retrieval] dense search failed: %s", exc)
            return []
        return [
            Hit(
                text=str(item.get("text", "")),
                sources=["vectors"],
                score=float(item.get("score", 0.0)),
                url=str(item.get("id", "") or ""),
            )
            for item in results
            if str(item.get("text", "")).strip()
        ]

    def _memory_hits(self, query: str, limit: int) -> list[Hit]:
        backend = self._knowledge_backend()
        if backend is None:
            return []
        try:
            results = backend.search_graph(query, top_k=limit, depth=2)
        except Exception as exc:
            self.degraded["graph"] = f"{type(exc).__name__}: {exc}"
            log.debug("[Retrieval] memory-graph search failed: %s", exc)
            return []
        return [
            Hit(
                text=str(item.get("text", "")),
                sources=["graph"],
                score=float(item.get("score", 0.0)),
                meta={"node_id": item.get("id", ""), "hops": item.get("hops", 0)},
            )
            for item in results
            if str(item.get("text", "")).strip()
        ]

    # -- fusion ------------------------------------------------------------
    def _fuse(self, ranked: dict[str, list[Hit]]) -> list[Hit]:
        """Reciprocal Rank Fusion across sources, merging duplicate passages."""
        fused: dict[str, Hit] = {}
        for name, hits in ranked.items():
            for rank, hit in enumerate(hits):
                key = _key(hit.text)
                if not key:
                    continue
                entry = fused.get(key)
                if entry is None:
                    entry = Hit(text=hit.text, title=hit.title, url=hit.url, meta=dict(hit.meta))
                    fused[key] = entry
                entry.score += 1.0 / (self.rrf_k + rank + 1)
                entry.ranks[name] = rank + 1
                entry.scores[name] = hit.score
                if name not in entry.sources:
                    entry.sources.append(name)
                if not entry.url and hit.url:
                    entry.url = hit.url
                if not entry.title and hit.title:
                    entry.title = hit.title
        return sorted(fused.values(), key=lambda hit: hit.score, reverse=True)

    def search(
        self,
        query: str,
        *,
        top_k: int | None = None,
        sources: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Retrieve for *query* from the enabled sources.

        Returns ``query``, ``hits`` (authoritative facts first), ``provenance``
        (per-source hit counts), ``degraded`` (source → reason), ``priority_prompt``
        (the tiered conflict-resolution prompt when facts matched) and ``method``.

        Contract for ``top_k``: it bounds the *fused* text hits.  Authoritative
        facts are never truncated, so a caller asking for 3 receives more than 3
        when the fact store matched.  The asymmetry is deliberate — a matched
        fact is an answer, not a ranking candidate — and ``render`` still applies
        ``max_chars``, so prompt size stays bounded.
        """
        if not isinstance(query, str) or not query.strip():
            raise ValueError("query must be a non-empty string")
        limit = self.per_source if top_k is None else int(top_k)
        if not 1 <= limit <= 100:
            raise ValueError("top_k must be in [1, 100]")

        enabled = tuple(sources) if sources else self.sources
        unknown = [name for name in enabled if name not in KNOWN_SOURCES]
        if unknown:
            raise ValueError(f"unknown retrieval sources: {', '.join(unknown)}")

        per_source = max(limit, self.per_source)
        fact_hits: list[Hit] = []
        priority_prompt = ""
        if "facts" in enabled:
            fact_hits, priority_prompt = self._fact_hits(query, per_source)

        ranked: dict[str, list[Hit]] = {}
        if "passages" in enabled:
            ranked["passages"] = self._passage_hits(query, per_source)
        if "vectors" in enabled:
            ranked["vectors"] = self._vector_hits(query, per_source)
        if "graph" in enabled:
            ranked["graph"] = self._memory_hits(query, per_source)

        fused = self._fuse(ranked)
        hits = (fact_hits + fused)[: max(limit, len(fact_hits))]

        provenance = {"facts": len(fact_hits)}
        provenance.update({name: len(items) for name, items in ranked.items()})
        log.debug("[Retrieval] query=%r sources=%s provenance=%s", query[:60], enabled, provenance)

        return {
            "query": query,
            "hits": [hit.as_dict() for hit in hits],
            "provenance": provenance,
            "degraded": dict(self.degraded),
            "priority_prompt": priority_prompt,
            "method": {
                "sources": list(enabled),
                "fusion": "rrf",
                "rrf_k": self.rrf_k,
                "facts_priority": "tier1 > tier2 > text similarity",
                "per_source": per_source,
            },
        }

    # -- rendering ---------------------------------------------------------
    def render(self, hits: Iterable[Any], header: str = "Relevant context (retrieval):") -> str:
        """Render fused hits as a prompt-ready block, facts first, capped by ``max_chars``."""
        lines: list[str] = [header]
        total = len(header)
        for hit in hits:
            if isinstance(hit, dict):
                text = str(hit.get("text", ""))
                source = str(hit.get("source", "") or "")
                authoritative = bool(hit.get("authoritative"))
                url = str(hit.get("url", "") or "")
            else:
                text = hit.text
                source = hit.source
                authoritative = hit.authoritative
                url = hit.url
            excerpt = _truncate(text)
            if not excerpt:
                continue
            label = "fact" if authoritative else (source or "retrieval")
            where = f" — {url}" if url and not authoritative else ""
            entry = f"- [{label}] {excerpt}{where}"
            if total + len(entry) > self.max_chars:
                break
            lines.append(entry)
            total += len(entry)
        return "\n".join(lines) + "\n" if len(lines) > 1 else ""

    def context(
        self,
        query: str,
        *,
        top_k: int | None = None,
        sources: Sequence[str] | None = None,
    ) -> str:
        """Retrieve and render in one call."""
        result = self.search(query, top_k=top_k, sources=sources)
        sources_label = ", ".join(result["method"]["sources"])
        return self.render(result["hits"], header=f"Relevant context (retrieval: {sources_label}):")

    # -- ingestion ---------------------------------------------------------
    def ingest(
        self,
        text: str,
        *,
        url: str,
        title: str | None = None,
        targets: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Index *text* into every available writable target.

        One ingestion call keeps the stacks consistent instead of leaving a
        document searchable through one engine and invisible to another.  Each
        target reports ``ok`` or the reason it was skipped, so a partial write
        is visible rather than silently half-indexed.
        """
        if not text or not text.strip():
            raise ValueError("text must be non-empty")
        if not url or not url.strip():
            raise ValueError("url must be non-empty")
        wanted = tuple(targets) if targets else self.sources
        payload = f"# {title}\n\n{text}" if title else text
        report: dict[str, Any] = {"url": url, "targets": {}, "index": None}

        if "passages" in wanted:
            engine = self._passage_engine(create=True)
            if engine is None:
                report["targets"]["passages"] = {
                    "ok": False,
                    "reason": self.degraded.get("passages", "unavailable"),
                }
            else:
                try:
                    from modules.web_retrieval.index import Indexer

                    store = getattr(engine, "store", None)
                    if store is None:
                        raise RuntimeError("passage engine exposes no store")
                    result = Indexer(store).ingest_text(payload, url=url)
                    report["targets"]["passages"] = {
                        "ok": True,
                        "document_id": result.get("document_id"),
                        "passages": result.get("passages"),
                    }
                    report["index"] = store.corpus_statistics()
                except Exception as exc:
                    report["targets"]["passages"] = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}

        if "vectors" in wanted:
            backend = self._vector_backend()
            if backend is None:
                report["targets"]["vectors"] = {"ok": False, "reason": self.degraded.get("vectors", "unavailable")}
            else:
                try:
                    report["targets"]["vectors"] = {"ok": bool(backend.add(url, payload))}
                except Exception as exc:
                    report["targets"]["vectors"] = {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}

        if "facts" in wanted:
            report["targets"]["facts"] = {
                "ok": False,
                "reason": "structured facts are ingested with graph_rag.add_fact(subject, predicate, object)",
            }
        if "graph" in wanted:
            report["targets"]["graph"] = {
                "ok": False,
                "reason": "the memory graph is written through knowledge_comprehension",
            }

        log.debug("[Retrieval] ingest url=%s targets=%s", url, report["targets"])
        return report

    # -- introspection -----------------------------------------------------
    def status(self) -> dict[str, Any]:
        """Report configured sources, availability and index size."""
        available: dict[str, Any] = {}
        if "passages" in self.sources:
            engine = self._passage_engine()
            store = getattr(engine, "store", None)
            available["passages"] = bool(engine)
            if store is not None:
                available["index"] = store.corpus_statistics()
        if "facts" in self.sources:
            pipeline = self._graph_pipeline()
            available["facts"] = bool(pipeline)
            if pipeline is not None:
                try:
                    available["facts_status"] = pipeline.status()
                except Exception:
                    pass
        for name in ("vectors", "graph"):
            if name in self.sources:
                available[name] = True  # opt-in sources are reported as configured, not probed
        return {
            "sources": list(self.sources),
            "available": available,
            "degraded": dict(self.degraded),
            "max_chars": self.max_chars,
        }


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_service: RetrievalService | None = None
_service_lock = threading.Lock()


def get_retrieval_service(**kwargs: Any) -> RetrievalService:
    """Return the process-wide :class:`RetrievalService` singleton.

    Arguments are used only on the first call.
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = RetrievalService(**kwargs)
    return _service


def reset_retrieval_service() -> None:
    """Drop the singleton (tests and runtime reconfiguration)."""
    global _service
    with _service_lock:
        _service = None


__all__ = [
    "DEFAULT_MAX_CHARS",
    "DEFAULT_SOURCES",
    "EXCERPT_CHARS",
    "Hit",
    "KNOWN_SOURCES",
    "RRF_K",
    "RetrievalService",
    "configured_sources",
    "get_retrieval_service",
    "reset_retrieval_service",
]


if __name__ == "__main__":
    print("Running retrieval_service.py")
