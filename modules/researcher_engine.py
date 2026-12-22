# modules/researcher_engine.py
# Advanced research engine for NiblitOS v5

import logging
import os
import re

import requests

from modules.config.qdrant_config import QdrantConfig

log = logging.getLogger("ResearcherEngine")

SERPEX_API_URL = "https://api.serpex.dev/api/search"

# ── canonical memory ──────────────────────────────────────────────────────────
try:
    from niblit_memory import NiblitMemory as _NiblitMemory
    _GLOBAL_MEMORY = _NiblitMemory()
except Exception:
    _GLOBAL_MEMORY = None  # type: ignore[assignment]

class ResearcherEngine:
    """
    Web research engine with optional Qdrant-backed result caching.

    When ``QDRANT_URL`` is set, vector operations are routed through
    :class:`modules.hybrid_qdrant_manager.HybridQdrantManager` by
    :class:`modules.vector_store.VectorStore`.

    Research workflow
    -----------------
    1. :meth:`run` checks the vector store for a cached summary of *topic*.
    2. If a sufficiently fresh result is found it is returned immediately.
    3. Otherwise the web is searched via SerpEx → DuckDuckGo fallback.
    4. The new result is stored in the vector store for future calls.
    5. Results are also stored in niblit_memory for cross-module availability.
    """

    def __init__(
        self,
        qdrant_url: str = "",
        qdrant_api_key: str = "",
        memory=None,
        enable_vector_cache: bool = True,
    ) -> None:
        qdrant_config = QdrantConfig.load()
        _url = qdrant_url or qdrant_config.url
        _key = qdrant_api_key or (qdrant_config.api_key or "")
        collection_name = (
            f"{qdrant_config.prefix}_research"
            if qdrant_config.prefix
            else "research"
        )

        # ── Canonical niblit_memory ───────────────────────────────────────────
        self.memory = memory or _GLOBAL_MEMORY

        # ── Qdrant routing handled centrally by HybridQdrantManager ──────────
        self.qdrant_client = None
        if _url:
            log.info("ResearcherEngine: Qdrant routing delegated to HybridQdrantManager (%s)", _url)

        # ── VectorStore (uses same Qdrant backend when available) ─────────────
        self.vector_store = None
        if not enable_vector_cache:
            return
        try:
            from modules.vector_store import VectorStore
            self.vector_store = VectorStore(
                collection=collection_name,
                qdrant_url=_url,
                qdrant_api_key=_key,
            )
        except Exception as exc:
            log.debug("ResearcherEngine: VectorStore unavailable: %s", exc)

    # ── helpers ───────────────────────────────────────────────────────────────

    def clean(self, text):
        return re.sub(r"\s+", " ", text).strip()

    def serpex_search(self, topic: str, api_key: str) -> str | None:
        """Search via SerpEx API and return the best text snippet."""
        params = {
            "q": topic,
            "engine": "auto",
            "category": "web",
            "time_range": "week",
        }
        headers = {"Authorization": f"Bearer {api_key}"}
        try:
            r = requests.get(SERPEX_API_URL, headers=headers, params=params, timeout=300)
            r.raise_for_status()
            data = r.json()
            items = (
                data.get("organic_results")
                or data.get("results")
                or []
            )
            snippets = []
            # Featured answer box
            box = data.get("answer_box") or data.get("knowledge_graph")
            if isinstance(box, dict):
                text = box.get("description") or box.get("answer") or box.get("snippet", "")
                if text:
                    snippets.append(str(text))
            for item in items[:3]:
                if isinstance(item, dict):
                    text = (
                        item.get("snippet")
                        or item.get("description")
                        or item.get("content")
                        or ""
                    )
                    if text:
                        snippets.append(str(text))
            return " ".join(snippets) if snippets else None
        except Exception:
            return None

    def web_search(self, topic: str) -> str | None:
        """Search the web for *topic* and return the best text snippet found.

        Uses the one internet manager authority (``search_via_manager``) -- the
        same provider registry and quota ledger as ``/internet/search/discover``.
        Returns *None* when nothing useful is found.
        """
        try:
            from modules.internet.providers import search_via_manager

            outcome = search_via_manager(topic, max_results=5)
        except Exception as exc:
            log.debug("ResearcherEngine: manager search failed: %s", exc)
            return None
        if outcome.get("error"):
            log.warning("ResearcherEngine: web search: %s", outcome["error"])
            return None
        parts: list[str] = []
        for hit in outcome.get("results") or []:
            snippet = str(hit.get("snippet") or "").strip()
            if snippet:
                parts.append(snippet)
            elif hit.get("title"):
                parts.append(str(hit["title"]).strip())
        text = " ".join(p for p in parts if p)
        return text or None

    def web_search_hits(self, topic: str, max_results: int = 5, *, governed: bool = False) -> list[dict]:
        """Structured web search through the one internet manager authority.

        Calls ``search_via_manager`` (same registry/quota ledger as
        ``/internet/search/discover``) and returns hits in the legacy shape
        ``{"title": str, "url": str, "snippet": str, "source": str}`` where
        ``source`` keeps the answering provider name. Never raises; returns
        ``[]`` when nothing useful is found. ``governed`` is accepted for
        backward compatibility; the manager path is always used.
        """
        try:
            from modules.internet.providers import search_via_manager

            outcome = search_via_manager(topic, max_results=max_results)
        except Exception as exc:
            log.debug("ResearcherEngine: manager search failed: %s", exc)
            return []
        if outcome.get("error"):
            log.warning("ResearcherEngine: web search: %s", outcome["error"])
        hits: list[dict] = []
        for hit in outcome.get("results") or []:
            if not hit.get("url"):
                continue
            hits.append({
                "title": hit.get("title", ""),
                "url": hit["url"],
                "snippet": hit.get("snippet", ""),
                "source": hit.get("provider", "unknown"),
            })
        return hits[:max(1, int(max_results))]

    def _check_cache(self, topic: str) -> str | None:
        """Return a cached summary from the vector store, or None."""
        if self.vector_store is None:
            return None
        try:
            hits = self.vector_store.search(topic, top_k=1)
            if hits and hits[0].get("score", 0) >= 0.85:
                cached = hits[0].get("text", "")
                if cached:
                    log.debug("ResearcherEngine: cache hit for '%s' (score=%.2f)", topic, hits[0]["score"])
                    return cached
        except Exception:
            pass
        return None

    def _store_result(self, topic: str, summary: str) -> None:
        """Persist a research summary to the vector store and niblit_memory."""
        # Vector store
        if self.vector_store is not None and summary:
            try:
                import hashlib
                from datetime import datetime, timezone
                ts = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
                doc_id = f"research:{hashlib.md5(topic.encode()).hexdigest()[:12]}:{ts}"
                # Build short topic label — never store topic slug as payload field.
                try:
                    from modules.qdrant_tools import TopicSummariser as _TS  # type: ignore[import]
                    _topic_label = _TS.summarise(summary, hint=topic)
                except Exception:
                    _topic_label = topic[:80]
                self.vector_store.add(doc_id, summary[:6000], topic=_topic_label)
            except Exception as exc:
                log.debug("ResearcherEngine: failed to store result in VectorStore: %s", exc)

        # niblit_memory canonical store
        if self.memory is not None and summary:
            try:
                key = f"research:{topic[:80]}"
                if hasattr(self.memory, "add_fact"):
                    self.memory.add_fact(key, summary[:500], tags=["research", "web"])
                elif hasattr(self.memory, "store_learning"):
                    self.memory.store_learning({"topic": topic, "summary": summary[:500], "tags": ["research"]})
            except Exception as exc:
                log.debug("ResearcherEngine: niblit_memory store failed: %s", exc)

    # ── public API ────────────────────────────────────────────────────────────

    def run(self, topic: str) -> dict:
        """Research *topic* and return ``{"topic": str, "summary": str}``.

        Follows the multi-query retrieval pattern: instead of a single flat
        search, up to 3 aspect queries are tried in sequence (conceptual →
        mechanistic → practical) until a useful snippet is found.  This
        mirrors the strategy used by PhasedResearchEngine.

        The vector-store cache is checked first, and the final result is
        always stored for future lookups.
        """
        # 1. Check vector-store cache
        cached = self._check_cache(topic)
        if cached:
            return {"topic": topic, "summary": cached, "source": "cache"}

        # 2. Build expanded queries — try each until we get useful content.
        #    _expand_topic_queries is imported from phased_research_engine;
        #    if unavailable we fall back to a simple list of [topic].
        try:
            from modules.phased_research_engine import _expand_topic_queries
            queries = _expand_topic_queries(topic)
        except Exception:
            queries = [topic]

        best_result: str | None = None
        for query in queries:
            raw = self.web_search(query)
            if raw:
                cleaned = self.clean(str(raw))
                if cleaned:
                    best_result = cleaned
                    break

        if not best_result:
            return {"error": "No research results."}

        # 3. Persist to vector store and memory
        self._store_result(topic, best_result)

        return {"topic": topic, "summary": best_result, "source": "web"}

engine = ResearcherEngine()

def run(topic):
    return engine.run(topic)


if __name__ == "__main__":
    print('Running researcher_engine.py')
