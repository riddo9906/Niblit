"""NIBLIT PHASE 5B — TASK 1: REAL SEARCH PROVIDER ADAPTER.

Bridges Niblit's existing key-free research engine
(`modules.researcher_engine.ResearcherEngine.web_search_hits`, the Phase 5B
structured variant of the same SerpEx -> DuckDuckGo -> Wikipedia chain used
by `web_search`) into the stable Phase 5A GovernedSearch result contract.

Design rules honored:
- NO new crawler / second search architecture (thin normalization boundary).
- Provider identity is preserved on every result.
- Results are strictly bounded.
- Nothing here touches memory or persistence.
- Failures are surfaced, never silently converted to fake success.
- Legacy summary-only engines degrade honestly: URL-less summaries are
  dropped (no fabricated provenance), never promoted into fake hits.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

PROVIDER_NAME = "duckduckgo"


def _as_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)


def normalize_hit(raw: Any, query: str, rank: int,
                  retrieved_at: Optional[str] = None) -> Dict[str, Any]:
    """Normalize one provider hit (dict or attribute object) into the contract shape."""
    hit: Dict[str, Any]
    if isinstance(raw, dict):
        hit = dict(raw)
    else:
        hit = {}
        for attr in ("title", "name", "url", "href", "link", "snippet", "body",
                     "summary", "description", "source"):
            if hasattr(raw, attr):
                hit[attr] = getattr(raw, attr)

    timestamp = retrieved_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return {
        "query": query,
        "title": _as_text(hit.get("title") or hit.get("name")),
        "url": _as_text(hit.get("url") or hit.get("href") or hit.get("link")),
        "snippet": _as_text(hit.get("snippet") or hit.get("body")
                            or hit.get("summary") or hit.get("description")),
        "provider": _as_text(hit.get('source') or PROVIDER_NAME),
        "source": hit.get("source") or PROVIDER_NAME,
        "rank": hit["rank"] if isinstance(hit.get("rank"), int) else rank,
        "retrieved_at": timestamp,
    }


class ManagerSearchProvider:
    """GovernedSearch-compatible provider over the one internet manager.

    Uses ``modules.internet.providers.search_via_manager``: the same provider
    registry (Tavily first) and quota ledger as ``/internet/search/discover``.
    Provider name and URL survive on every hit.
    """

    name = "internet_manager"

    def __init__(self, max_results_default: int = 5) -> None:
        self.max_results_default = int(max_results_default)

    def search(self, query: str, max_results: Optional[int] = None,
               objective: Optional[str] = None) -> List[Dict[str, Any]]:
        limit = int(max_results or self.max_results_default)
        if not query or not query.strip():
            raise ValueError("empty_search_query")
        from modules.internet.providers import search_via_manager

        outcome = search_via_manager(query.strip(), max_results=limit,
                                     objective=objective)
        if outcome.get("error"):
            raise RuntimeError(str(outcome["error"]))
        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        results: List[Dict[str, Any]] = []
        for rank, raw in enumerate(outcome.get("results") or [], start=1):
            if not raw.get("url"):
                continue
            hit = normalize_hit(raw, query.strip(), rank, timestamp)
            hit["snippet"] = _as_text(raw.get("snippet"))[:800]
            results.append(hit)
        return results


from modules.governed_research import GovernedSearch as _GovernedSearch


class ManagerGovernedSearch(_GovernedSearch):
    """GovernedSearch contract that answers through the internet manager.

    Same input/output shape as :class:`modules.governed_research.GovernedSearch`
    (``results`` with title/url/domain/provider), plus ``snippet`` and plain
    ``error``/``warnings`` fields when the manager is unavailable or over quota.
    """

    def __init__(self, permission_check=None) -> None:
        super().__init__(permission_check=permission_check, provider=None)

    def search(self, query: str, max_results: int = 5,
               objective: Optional[str] = None) -> Dict[str, Any]:
        if not query or not query.strip():
            return {"error": "empty query"}
        limit = min(int(max_results), 10)
        if self.permission_check is not None and not self.permission_check("web.search"):
            return {"error": "permission denied for web.search", "query": query}
        from modules.internet.providers import search_via_manager

        outcome = search_via_manager(query.strip(), max_results=limit,
                                     objective=objective)
        results: List[Dict[str, Any]] = []
        for raw in (outcome.get("results") or [])[:limit]:
            if not raw.get("url"):
                continue
            results.append({
                "title": _as_text(raw.get("title"))[:200],
                "url": raw["url"],
                "domain": raw.get("domain") or "",
                "provider": _as_text(raw.get("provider") or "unknown"),
                "snippet": _as_text(raw.get("snippet"))[:800],
            })
        out: Dict[str, Any] = {
            "query": query,
            "results": results,
            "count": len(results),
            "duration_ms": outcome.get("duration_ms", 0.0),
        }
        if outcome.get("fallback"):
            out["fallback"] = True
            out["category"] = outcome.get("category")
        if outcome.get("warnings"):
            out["warnings"] = list(outcome["warnings"])
        if outcome.get("error"):
            out["error"] = str(outcome["error"])
        return out


class DuckDuckGoSearchProvider:
    """GovernedSearch-compatible provider over the existing research engine."""

    name = PROVIDER_NAME

    def __init__(self, max_results_default: int = 5) -> None:
        self.max_results_default = int(max_results_default)
        self._engine: Any = None

    def _resolve_engine(self) -> Any:
        """Instantiate the real engine once (key-free; Qdrant optional)."""
        if self._engine is None:
            from modules.researcher_engine import ResearcherEngine

            import inspect
            self._engine = (ResearcherEngine(enable_vector_cache=False)
                            if 'enable_vector_cache' in inspect.signature(ResearcherEngine).parameters
                            else ResearcherEngine())
        return self._engine

    def search(self, query: str, max_results: Optional[int] = None) -> List[Dict[str, Any]]:
        """Run the real provider. Raises on provider failure (callers decide policy)."""
        limit = int(max_results or self.max_results_default)
        if not query or not query.strip():
            raise ValueError("empty_search_query")

        engine = self._resolve_engine()
        raw_results = None
        hits_fn = getattr(engine, "web_search_hits", None)
        if callable(hits_fn):
            import inspect
            if 'governed' in inspect.signature(hits_fn).parameters:
                raw_results = hits_fn(query.strip(), limit, governed=True)
            else:
                raw_results = hits_fn(query.strip(), limit)
        if raw_results is None:
            # Legacy summary-only engine: degrade honestly to a single
            # URL-less hit; GovernedSearch drops it and callers see the gap.
            summary = engine.web_search(query.strip())
            raw_results = [{"title": query.strip()[:120], "url": "",
                            "snippet": summary or ""}]

        if not raw_results:
            return []

        timestamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        results: List[Dict[str, Any]] = []
        rank = 1
        for raw in list(raw_results)[:limit]:
            normalized = normalize_hit(raw, query.strip(), rank, timestamp)
            if normalized["url"]:
                results.append(normalized)
                rank += 1
        return results[:limit]
