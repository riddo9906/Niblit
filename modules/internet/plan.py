"""Query planning and the search-provider registry.

Planning is deterministic. It decomposes an objective into subjects and
evidence facets, emits one focused query per (subject, facet) pair, and records
which part of the objective each query serves. Cloud may *propose* extra
reformulations later (that hook exists and is reported), but the planner never
lets a model decide that research is finished: budget and deadline are
enforced here, in code.

Providers are adapters with an explicit availability declaration. A provider
with missing configuration reports `missing_configuration`; it does not return
an empty list that looks like "no results exist". Wikipedia is enabled because
it is a documented, credential-free, rate-limited public API (MediaWiki Action
API). Nothing here invents search results.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Iterable, Protocol

from modules.internet.acquire import AcquisitionError, fetch_resource

STOPWORDS = frozenset(
    "a an the of for to in on with and or vs versus compared compare comparison investigate "
    "research explain describe what which how why is are was were be been being do does did "
    "from by as at into about their its this that these those between among than then "
    "please provide detail details overview".split()
)

# Facet lexicon: domain terms that turn an objective into independently
# answerable questions. Each entry is (facet, query terms, evidence kind).
FACETS: tuple[tuple[str, str, str], ...] = (
    ("composition", "chemical composition standard grade", "specification"),
    ("mechanical", "mechanical properties yield strength tensile", "specification"),
    ("thermal", "thermal conductivity thermal expansion", "measurement"),
    ("corrosion", "corrosion resistance mechanism", "mechanism"),
    ("coating", "zinc coating galvanising thickness", "specification"),
    ("standards", "technical standard specification EN ISO ASTM", "standard"),
    ("datasheet", "manufacturer datasheet properties", "datasheet"),
    ("application", "outdoor fabrication welding suitability", "guidance"),
    ("limitations", "limitations service conditions temperature", "guidance"),
)

FACET_TRIGGERS: dict[str, tuple[str, ...]] = {
    "composition": ("composition", "alloy", "grade", "element"),
    "mechanical": ("mechanical", "strength", "tensile", "hardness", "ductility"),
    "thermal": ("thermal", "heat", "temperature", "conductivity", "expansion"),
    "corrosion": ("corrosion", "rust", "oxidation", "galvanic", "environmental"),
    "coating": ("coating", "galvanis", "galvaniz", "zinc", "plated"),
    "standards": ("standard", "specification", "iso", "astm", "en ", "code"),
    "datasheet": ("datasheet", "data sheet", "manufacturer", "supplier"),
    "application": ("fabricat", "weld", "outdoor", "application", "use"),
    "limitations": ("limitation", "caveat", "condition", "risk", "comparison"),
}


@dataclass
class QueryPlanEntry:
    text: str
    facet: str
    subject: str
    evidence_kind: str
    rationale: str

    def as_dict(self) -> dict[str, Any]:
        return {"text": self.text, "facet": self.facet, "subject": self.subject,
                "evidence_kind": self.evidence_kind, "rationale": self.rationale}


@dataclass
class QueryPlan:
    objective: str
    subjects: list[str]
    facets: list[str]
    queries: list[QueryPlanEntry]
    constraints: list[str] = field(default_factory=list)
    method: str = "deterministic.v1"
    budget: dict[str, Any] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {"objective": self.objective, "subjects": self.subjects,
                "facets": self.facets, "queries": [q.as_dict() for q in self.queries],
                "constraints": self.constraints, "method": self.method,
                "budget": self.budget, "notes": self.notes}


_SPLIT = re.compile(r"\s+(?:compared\s+(?:with|to)|versus|vs\.?|and)\s+", re.I)


def _strip_lead(text: str) -> str:
    text = text.strip()
    for _ in range(2):
        text = re.sub(r"^(?:investigate|research|compare|analyse|analyze|explain|describe|"
                      r"find|determine|assess)\s+", "", text, flags=re.I)
        text = re.sub(r"^(?:the|a|an)\s+", "", text, flags=re.I)
    return text.strip(" .,:;")


def _subject_phrases(objective: str) -> tuple[list[str], list[str]]:
    """Split a comparative objective into subject phrases plus constraints.

    The last clause beginning with "for" is treated as the application
    constraint, e.g. "... for outdoor fabrication" — it constrains the answer
    but is not a material to search for.
    """
    text = objective.strip()
    constraint_clause = ""
    for_span = re.search(r"\bfor\s+([a-z][^.;,]{2,60}?)(?=\s+(?:and|but|while)\b|[.;,]|$)",
                          text, flags=re.I)
    if for_span and len(_strip_lead(text[:for_span.start()]).split()) >= 3:
        constraint_clause = for_span.group(1).strip(" .;,")
        text = (text[:for_span.start()] + " " + text[for_span.end():]).strip(" ,;")
    subjects: list[str] = []
    generic_heads = ("properties", "property", "behaviour", "behavior", "characteristics",
                     "composition", "performance", "resistance", "comparison")
    property_phrase = re.compile(
        r"(?:physical\s+)?(?:properties|property|behaviour|behavior|characteristics|composition|"
        r"performance|resistance|corrosion\s+resistance)\s+of\s+(.+)$", re.I)
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        sentence = _strip_lead(sentence).strip(" .,:;")
        if not sentence:
            continue
        # "the physical, thermal and corrosion properties of X and Y" names two
        # subjects; the modifier list before "properties of" is not a subject.
        match = property_phrase.search(sentence)
        candidate_text = match.group(1) if match else sentence
        for chunk in _SPLIT.split(candidate_text):
            chunk = _strip_lead(re.split(r"\.\s|;\s", chunk)[0]).strip(" .,:;")
            words = chunk.split()
            if not words:
                continue
            cut = next((index for index, word in enumerate(words)
                        if word.lower() in ("of", "in", "with", "under", "at") and index >= 2),
                       len(words))
            phrase = " ".join(words[:cut]).strip(" .,:;")
            facet_words = {facet for facet, _, _ in FACETS} | {
                "thermal", "corrosion", "mechanical", "physical", "chemical", "materials",
                "material", "properties", "comparison", "limitations"}
            tokens = {token.strip(",").lower() for token in phrase.split()}
            discourse = {"limitation", "limitations", "comparison", "explanation",
                         "properties", "property", "characteristics", "behaviour"}
            if len(phrase.split()) < 2 or tokens <= facet_words:
                continue
            if tokens & discourse:
                continue  # "the limitations of the comparison" is an instruction, not an entity
            if phrase.lower().startswith(("explain", "compare", "describe", "investigate")):
                continue
            if phrase.lower() not in {item.lower() for item in subjects}:
                subjects.append(phrase)
    constraints = [constraint_clause] if constraint_clause else []
    return subjects, constraints


def plan_queries(objective: str, *, max_queries: int = 10, subjects: Iterable[str] | None = None,
                 facets: Iterable[str] | None = None,
                 deadline_ms: int | None = None) -> QueryPlan:
    """Build a bounded, traceable query plan for one research objective."""
    if not objective or not objective.strip():
        raise ValueError("objective is required")
    explicit_subjects = [s.strip() for s in subjects or [] if s and s.strip()]
    if explicit_subjects:
        subject_phrases = explicit_subjects
        constraints: list[str] = []
    else:
        subject_phrases, constraints = _subject_phrases(objective)

    lowered = objective.lower()
    requested = [facet for facet, _, _ in FACETS
                 if any(trigger in lowered for trigger in FACET_TRIGGERS[facet])]
    explicit_facets = [f for f in (facets or []) if f]
    # Only search facets the objective actually asks about. Defaulting to a
    # fixed facet set (previously composition/application/limitations) turned
    # unrelated objectives into metallurgy queries and the provider returned
    # material-science pages for a software question.
    selected = explicit_facets or requested
    known = {facet for facet, _, _ in FACETS}
    unknown = [f for f in selected if f not in known]
    selected = [f for f in selected if f in known]

    queries: list[QueryPlanEntry] = []
    seen: set[str] = set()
    # The user's own words are always the first query. Facet expansion is
    # additive; it may never replace the recorded intent.
    objective_text = objective.strip()[:200]
    queries.append(QueryPlanEntry(
        text=objective_text, facet="open", subject=objective.strip()[:80],
        evidence_kind="unspecified",
        rationale="verbatim user objective, queried before any facet expansion",
    ))
    seen.add(objective_text.lower())
    # Facet-major order so a comparison covers every subject for a facet before
    # spending the budget on more facets for the first subject alone.
    for facet in selected:
        terms, evidence_kind = next((t, k) for name, t, k in FACETS if name == facet)
        for subject in subject_phrases[:6]:
            # Quoted subject phrase: MediaWiki treats it as a phrase search, which
            # keeps a long facet list from pulling in unrelated articles.
            text = f'"{subject}" {terms}'.strip()
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            queries.append(QueryPlanEntry(
                text=text, facet=facet, subject=subject, evidence_kind=evidence_kind,
                rationale=f"facet '{facet}' of subject '{subject}' in the research objective",
            ))
            if len(queries) >= max_queries:
                break
        if len(queries) >= max_queries:
            break

    notes = []
    if unknown:
        notes.append(f"ignored unknown facets: {', '.join(unknown)}")
    if not subject_phrases:
        notes.append("no subject phrase could be extracted; the verbatim objective is the query")
    budget = {"max_queries": max_queries, "queries_planned": len(queries)}
    if deadline_ms is not None:
        budget["deadline_ms"] = int(deadline_ms)
    return QueryPlan(objective=objective, subjects=subject_phrases, facets=selected,
                     queries=queries, constraints=constraints, budget=budget, notes=notes)


# ── providers ─────────────────────────────────────────────────────────────
@dataclass
class SearchHit:
    url: str
    title: str
    snippet: str
    provider: str
    rank: int
    extra: dict[str, Any] = field(default_factory=dict)


class ProviderUnavailable(Exception):
    def __init__(self, provider: str, reason: str, detail: str = "") -> None:
        super().__init__(f"{provider}: {reason} {detail}".strip())
        self.provider = provider
        self.reason = reason
        self.detail = detail


class SearchProvider(Protocol):
    provider_id: str
    requires_credentials: bool

    def availability(self) -> dict[str, Any]: ...

    def search(self, query: str, *, limit: int) -> list[SearchHit]: ...


class WikipediaProvider:
    """MediaWiki Action API search (documented, credential-free).

    https://www.mediawiki.org/wiki/API:Search — `list=search`, `srsearch`,
    `srlimit`; results carry `title`, `snippet` (HTML) and `pageid`. The result
    URL is built from the title, and the page itself is then retrieved through
    the normal acquisition pipeline so that content is fetched, hashed and
    extracted rather than trusted from the search API.
    """

    provider_id = "wikipedia"
    requires_credentials = False
    API = "https://en.wikipedia.org/w/api.php"

    def __init__(self, *, language: str = "en") -> None:
        self.language = language
        self.api = f"https://{language}.wikipedia.org/w/api.php"

    def availability(self) -> dict[str, Any]:
        return {"provider": self.provider_id, "available": True, "requires_credentials": False,
                "documented_api": self.api, "notes": "MediaWiki Action API list=search"}

    @staticmethod
    def _relevance(query: str, title: str, snippet: str) -> float:
        """Deterministic reordering of API results by query-token overlap.

        MediaWiki's own ranking is not tuned for a technical comparison query;
        ordering by title/snippet overlap is a documented local decision, not a
        claim about the provider's relevance model.
        """
        query_tokens = {token for token in re.findall(r"[a-z0-9]{3,}", query.lower())}
        title_tokens = {token for token in re.findall(r"[a-z0-9]{3,}", title.lower())}
        snippet_tokens = {token for token in re.findall(r"[a-z0-9]{3,}", snippet.lower())}
        return 2.0 * len(query_tokens & title_tokens) + len(query_tokens & snippet_tokens)

    def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        params = {"action": "query", "list": "search", "srsearch": query,
                  "srlimit": str(max(4, min(limit * 4, 10))), "format": "json",
                  "formatversion": "2", "utf8": "1"}
        url = f"{self.api}?{urllib.parse.urlencode(params)}"
        try:
            resource = fetch_resource(url, timeout=12.0, max_bytes=1_000_000,
                                      respect_robots=False)  # documented API client, not a crawler
        except AcquisitionError as exc:
            raise ProviderUnavailable(self.provider_id, exc.code, exc.detail) from exc
        try:
            payload = json.loads(resource.body.decode("utf-8"))
        except ValueError as exc:
            raise ProviderUnavailable(self.provider_id, "invalid_json", str(exc)) from exc
        items = ((payload.get("query") or {}).get("search") or [])
        ranked = []
        for rank, item in enumerate(items):
            title = str(item.get("title") or "").strip()
            if not title:
                continue
            snippet = " ".join(re.sub(r"<[^>]+>", "", str(item.get("snippet") or "")).split())
            ranked.append((self._relevance(query, title, snippet), -rank, title, snippet, item))
        ranked.sort(key=lambda row: (-row[0], -row[1]))
        hits = []
        for position, (score, neg_rank, title, snippet, item) in enumerate(ranked[:limit]):
            hits.append(SearchHit(
                url=f"https://{self.language}.wikipedia.org/wiki/"
                    f"{urllib.parse.quote(title.replace(' ', '_'))}",
                title=title, snippet=snippet, provider=self.provider_id, rank=position,
                extra={"pageid": item.get("pageid"), "query": query,
                       "provider_rank": -neg_rank, "overlap_score": score},
            ))
        return hits


class SeedUrlProvider:
    """Provider over URLs supplied with the request.

    Used when the operator already knows the authoritative documents. It is not
    a search engine: it returns the seeds for the first query only, and says so.
    """

    provider_id = "seed_urls"
    requires_credentials = False

    def __init__(self, urls: Iterable[str]) -> None:
        self.urls = [url for url in urls if url]

    def availability(self) -> dict[str, Any]:
        return {"provider": self.provider_id, "available": bool(self.urls),
                "requires_credentials": False, "seed_count": len(self.urls)}

    def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        if not self.urls:
            raise ProviderUnavailable(self.provider_id, "missing_configuration", "no seed_urls")
        return [SearchHit(url=url, title=url, snippet="operator-supplied seed URL",
                          provider=self.provider_id, rank=rank, extra={"query": query})
                for rank, url in enumerate(self.urls[:limit])]


class ConfiguredSearchProvider:
    """Generic JSON search endpoint configured by the operator.

    `NIBLIT_SEARCH_ENDPOINTS` is a JSON array of
    `{"id": str, "url_template": str with {query}, "auth_env": optional env var,
      "results_key": optional dotted path (default "results")}`.
    Response rows must carry `url` (required) and may carry `title`, `snippet`.
    Nothing is assumed about a provider that is not configured.
    """

    requires_credentials = False
    provider_id = "configured"

    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.provider_id = str(spec.get("id") or "configured")

    def availability(self) -> dict[str, Any]:
        auth_env = self.spec.get("auth_env")
        if auth_env and not os.environ.get(auth_env):
            return {"provider": self.provider_id, "available": False,
                    "requires_credentials": True, "reason": f"{auth_env} is not set"}
        return {"provider": self.provider_id, "available": bool(self.spec.get("url_template")),
                "requires_credentials": bool(auth_env), "url_template": self.spec.get("url_template")}

    def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        status = self.availability()
        if not status["available"]:
            raise ProviderUnavailable(self.provider_id, "missing_configuration",
                                      status.get("reason", "url_template missing"))
        url = self.spec["url_template"].format(query=urllib.parse.quote_plus(query))
        try:
            resource = fetch_resource(url, timeout=12.0, max_bytes=1_500_000,
                                      respect_robots=False)
        except AcquisitionError as exc:
            raise ProviderUnavailable(self.provider_id, exc.code, exc.detail) from exc
        try:
            payload = json.loads(resource.body.decode("utf-8"))
        except ValueError as exc:
            raise ProviderUnavailable(self.provider_id, "invalid_json", str(exc)) from exc
        rows: Any = payload
        for part in str(self.spec.get("results_key") or "results").split("."):
            rows = rows.get(part) if isinstance(rows, dict) else []
        hits = []
        for rank, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, dict) or not row.get("url"):
                continue
            hits.append(SearchHit(url=str(row["url"]), title=str(row.get("title") or ""),
                                  snippet=str(row.get("snippet") or ""),
                                  provider=self.provider_id, rank=rank,
                                  extra={"query": query}))
            if len(hits) >= limit:
                break
        return hits


class InternetManagerProvider:
    """Bridge to the existing Serpex/SerpAPI-backed `InternetManager`.

    Reused rather than reimplemented: it already carries the operator's keys and
    result normalisation. Results without a URL cannot be retrieved, so they are
    counted and reported as `snippet_only` instead of being promoted to sources.
    """

    provider_id = "internet_manager"
    requires_credentials = True

    def __init__(self) -> None:
        self._manager = None
        self._reason = ""

    def _load(self):
        if self._manager is not None or self._reason:
            return self._manager
        keys = [name for name in ("SERPEX_API_KEY", "SERPAPI_API_KEY") if os.environ.get(name)]
        if not keys:
            # Preserved R20 contract: without a configured paid search key this
            # provider reports itself unavailable. The manager's DuckDuckGo
            # fallback is not advertised as a guaranteed search authority.
            self._reason = "no SERPEX_API_KEY or SERPAPI_API_KEY configured"
            return None
        try:
            from modules.internet_manager import InternetManager

            self._manager = InternetManager()
        except Exception as exc:  # import or constructor failure is reported, not hidden
            self._reason = f"InternetManager unavailable: {type(exc).__name__}"
        return self._manager

    def availability(self) -> dict[str, Any]:
        manager = self._load()
        keys = [name for name in ("SERPEX_API_KEY", "SERPAPI_API_KEY") if os.environ.get(name)]
        return {"provider": self.provider_id, "available": manager is not None,
                "requires_credentials": True,
                "upstream": "serpex/serpapi" if keys else None,
                "reason": "" if manager is not None else self._reason}

    def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        manager = self._load()
        if manager is None:
            raise ProviderUnavailable(self.provider_id, "missing_credentials", self._reason)
        try:
            results = manager.search(query, max_results=limit, use_llm=False) or []
        except Exception as exc:
            raise ProviderUnavailable(self.provider_id, "provider_error", str(exc)[:200]) from exc
        hits, snippet_only = [], 0
        for rank, row in enumerate(results):
            url = row.get("url") if isinstance(row, dict) else None
            if not url:
                snippet_only += 1
                continue
            hits.append(SearchHit(url=str(url), title=str(row.get("source") or ""),
                                  snippet=str(row.get("text") or "")[:500],
                                  provider=self.provider_id, rank=rank,
                                  extra={"query": query, "snippet_only_dropped": snippet_only,
                                         "upstream": str(row.get("source") or "")}))
        return hits


def build_registry(*, seed_urls: Iterable[str] = (), allow_wikipedia: bool = True,
                   configured: list[dict[str, Any]] | None = None,
                   include_webz: bool = False, webz_max_credits: int = 0) -> list[SearchProvider]:
    providers: list[SearchProvider] = []
    if seed_urls:
        providers.append(SeedUrlProvider(seed_urls))
    if allow_wikipedia:
        providers.append(WikipediaProvider())
    specs = configured
    if specs is None:
        raw = os.environ.get("NIBLIT_SEARCH_ENDPOINTS", "").strip()
        if raw:
            try:
                specs = json.loads(raw)
            except ValueError:
                specs = []
    for spec in specs or []:
        if isinstance(spec, dict) and spec.get("id") and spec.get("url_template"):
            providers.append(ConfiguredSearchProvider(spec))
    if include_webz:
        from modules.internet.webz import WebzSearchProvider

        providers.append(WebzSearchProvider(max_credits=webz_max_credits))
    web_added = False
    if os.environ.get("NIBLIT_SEARCH_CATEGORIES", "1") != "0":
        # Category-routed providers (web, news, papers, code). Append every
        # category that has at least one usable provider, so keyless free
        # providers (grep.app, OpenAlex, arXiv) are reachable without a key.
        from modules.internet.providers import CategorySearchProvider, build_chains

        for chain in build_chains().values():
            if any(row.get("available") for row in chain.status()):
                providers.append(CategorySearchProvider(chain))
                if chain.category == "web":
                    web_added = True
    # Legacy SerpEx/SerpApi bridge: only listed when no category web provider is
    # usable, so capabilities reports the real working search (for example Tavily).
    if not web_added:
        providers.append(InternetManagerProvider())
    return providers


def registry_status(providers: Iterable[SearchProvider]) -> list[dict[str, Any]]:
    statuses = []
    for provider in providers:
        try:
            statuses.append(dict(provider.availability()))
        except Exception as exc:  # availability probing must not break a research run
            statuses.append({"provider": getattr(provider, "provider_id", "?"),
                             "available": False, "reason": f"probe failed: {type(exc).__name__}"})
    return statuses


def reciprocal_rank_fusion(hit_lists: Iterable[Iterable[SearchHit]], *, k: int = 60) -> list[SearchHit]:
    """Fuse ranked lists by RRF (Cormack et al. 2009), not by raw score.

    Raw scores from different providers are not comparable, so they are not
    combined. RRF only needs ranks, which every provider has.
    """
    scores: dict[str, float] = {}
    best: dict[str, SearchHit] = {}
    for hits in hit_lists:
        for rank, hit in enumerate(hits):
            scores[hit.url] = scores.get(hit.url, 0.0) + 1.0 / (k + rank + 1)
            current = best.get(hit.url)
            if current is None or len(hit.snippet) > len(current.snippet):
                best[hit.url] = hit
    ordered = sorted(best.values(), key=lambda hit: (-scores[hit.url], hit.url))
    for rank, hit in enumerate(ordered):
        hit.extra = {**hit.extra, "rrf_score": round(scores[hit.url], 6), "fused_rank": rank}
    return ordered


__all__ = ["ConfiguredSearchProvider", "FACETS", "InternetManagerProvider", "ProviderUnavailable",
           "QueryPlan", "QueryPlanEntry", "SearchHit", "SearchProvider", "SeedUrlProvider",
           "WikipediaProvider", "build_registry", "plan_queries", "reciprocal_rank_fusion",
           "registry_status"]
