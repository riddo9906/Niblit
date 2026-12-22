"""Category-routed search providers for Niblit's internet manager.

Why this module exists
----------------------
The R20 registry in :mod:`modules.internet.plan` knows one general web source
(``InternetManagerProvider``, backed by SerpEx and SerpAPI). One dead key
therefore empties the whole search path. This module adds small, documented
adapters per information category and a chain that moves to the next provider
when one is missing, over quota, or failing.

Contract
--------
Every adapter implements R20's ``SearchProvider`` protocol -- ``availability()``
and ``search(query, *, limit)`` -- and returns ``SearchHit`` objects. Relevance
is not decided here: each hit keeps the provider's own rank, so
``reciprocal_rank_fusion`` can fuse providers without comparing scores.

Quota and failure memory
------------------------
Each provider declares a monthly allowance. :class:`QuotaLedger` keeps the
count and short failure cooldowns in one JSON file, so a dead key is not
retried on every query. The file lives under ``NIBLIT_INTERNET_STATE_DIR``
(default ``<repo>/runtime-state/internet``).

Categories
----------
``web``    general web search
``news``   dated news coverage
``papers`` research literature
``code``   source code and repositories
"""

from __future__ import annotations

import inspect
import json
import logging
import os
import re
import tempfile
import time
from pathlib import Path
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Iterable
from urllib.parse import quote_plus, urlparse

import requests

from modules.internet.plan import ProviderUnavailable, SearchHit

log = logging.getLogger(__name__)

CATEGORIES = ("web", "news", "papers", "code")

_DEFAULT_STATE_DIR = str(Path(__file__).resolve().parents[2] / "runtime-state" / "internet")
_USER_AGENT = "Niblit/1.0 (+https://github.com/riddo9906/Niblit)"

# Failure cooldown: a provider that answers 401/403/429/5xx is not retried for
# this long, so one bad key costs one request, not one per query.
_FAILURE_COOLDOWN_SECONDS = int(os.getenv("NIBLIT_SEARCH_FAILURE_COOLDOWN", "900"))


# ─────────────────────────────────────────────────────────────────────────────
# quota ledger
# ─────────────────────────────────────────────────────────────────────────────
class QuotaLedger:
    """Monthly per-provider counters plus short failure cooldowns.

    One JSON file keeps the state so a restart does not reset the count. A
    missing or unreadable file is treated as an empty ledger: quota tracking is
    bookkeeping and must never break a search.
    """

    def __init__(self, path: str | None = None) -> None:
        if path is None:
            directory = os.environ.get("NIBLIT_INTERNET_STATE_DIR") or _DEFAULT_STATE_DIR
            path = os.path.join(directory, "provider_usage.json")
        self.path = path

    # -- persistence ---------------------------------------------------------
    def _load(self) -> dict[str, Any]:
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            data = {}
        month = datetime.now(timezone.utc).strftime("%Y-%m")
        if data.get("month") != month:
            return {"month": month, "counts": {}, "cooldowns": {}}
        data.setdefault("counts", {})
        data.setdefault("cooldowns", {})
        return data

    def _save(self, data: dict[str, Any]) -> None:
        try:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            with open(self.path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
        except OSError as exc:
            log.warning("internet providers: cannot save quota ledger: %s", exc)

    # -- queries -------------------------------------------------------------
    def usage(self, provider: str) -> int:
        return int(self._load()["counts"].get(provider, 0))

    def cooldown_remaining(self, provider: str) -> float:
        until = float(self._load()["cooldowns"].get(provider, 0.0))
        return max(0.0, until - time.time())

    def allowed(self, provider: str, monthly_limit: int) -> tuple[bool, str]:
        """Return (allowed, reason). A limit of 0 means unlimited."""
        remaining = self.cooldown_remaining(provider)
        if remaining > 0:
            return False, f"cooling down for {int(remaining)}s after a provider error"
        if monthly_limit > 0:
            used = self.usage(provider)
            if used >= monthly_limit:
                return False, f"monthly quota reached ({used}/{monthly_limit})"
        return True, ""

    def record_use(self, provider: str) -> None:
        data = self._load()
        data["counts"][provider] = int(data["counts"].get(provider, 0)) + 1
        self._save(data)

    def record_failure(self, provider: str, seconds: int = _FAILURE_COOLDOWN_SECONDS) -> None:
        data = self._load()
        data["cooldowns"][provider] = time.time() + seconds
        self._save(data)


# ─────────────────────────────────────────────────────────────────────────────
# base adapter
# ─────────────────────────────────────────────────────────────────────────────
class HttpSearchProvider:
    """Shared behaviour: credentials, quota, HTTP errors, hit building."""

    provider_id: str = ""
    category: str = "web"
    requires_credentials: bool = True
    key_env: str = ""
    monthly_limit: int = 0
    limit_env: str = ""
    timeout: float = float(os.getenv("NIBLIT_SEARCH_TIMEOUT", "15"))

    def __init__(self, ledger: QuotaLedger | None = None) -> None:
        self.ledger = ledger or QuotaLedger()

    # -- configuration -------------------------------------------------------
    def api_key(self) -> str:
        return os.environ.get(self.key_env, "").strip() if self.key_env else ""

    def limit(self) -> int:
        if self.limit_env and os.environ.get(self.limit_env):
            try:
                return int(os.environ[self.limit_env])
            except ValueError:
                pass
        return self.monthly_limit

    def availability(self) -> dict[str, Any]:
        status: dict[str, Any] = {"provider": self.provider_id, "category": self.category,
                                  "requires_credentials": self.requires_credentials,
                                  "monthly_limit": self.limit(),
                                  "used_this_month": self.ledger.usage(self.provider_id)}
        if self.requires_credentials and not self.api_key():
            status.update({"available": False, "reason": f"{self.key_env} is not set"})
            return status
        allowed, reason = self.ledger.allowed(self.provider_id, self.limit())
        status.update({"available": allowed, "reason": reason})
        return status

    # -- http ----------------------------------------------------------------
    def _request(self, method: str, url: str, *, params: dict | None = None,
                 json_body: dict | None = None, headers: dict | None = None) -> Any:
        merged = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
        merged.update(headers or {})
        try:
            response = requests.request(method, url, params=params, json=json_body,
                                        headers=merged, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProviderUnavailable(self.provider_id, "network_error", str(exc)[:200]) from exc
        if response.status_code in (401, 403):
            raise ProviderUnavailable(self.provider_id, "auth_failed", f"HTTP {response.status_code}")
        if response.status_code == 429:
            raise ProviderUnavailable(self.provider_id, "rate_limited", "HTTP 429")
        if response.status_code >= 400:
            raise ProviderUnavailable(self.provider_id, "http_error", f"HTTP {response.status_code}")
        if not (response.text or "").strip():
            raise ProviderUnavailable(self.provider_id, "empty_response", "empty body")
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderUnavailable(self.provider_id, "invalid_json", str(exc)[:120]) from exc

    # -- search --------------------------------------------------------------
    def search(self, query: str, *, limit: int = 5,
               objective: str | None = None) -> list[SearchHit]:
        status = self.availability()
        if not status["available"]:
            raise ProviderUnavailable(self.provider_id, "missing_credentials"
                                      if self.requires_credentials and not self.api_key()
                                      else "not_available", status.get("reason", ""))
        kwargs: dict[str, Any] = {"limit": max(1, int(limit))}
        if _accepts_keyword(self.collect, "objective"):
            kwargs["objective"] = objective
        try:
            hits = self.collect(query, **kwargs)
        except ProviderUnavailable as exc:
            if exc.reason in ("auth_failed", "rate_limited", "http_error", "network_error"):
                self.ledger.record_failure(self.provider_id)
            raise
        self.ledger.record_use(self.provider_id)
        return hits[:limit]

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        raise NotImplementedError

    # -- helpers -------------------------------------------------------------
    def _hit(self, url: str | None, title: str | None, snippet: str | None,
             query: str, rank: int, **extra: Any) -> SearchHit | None:
        if not url:
            return None
        return SearchHit(url=str(url), title=(title or "").strip()[:300],
                         snippet=_clean(snippet).strip()[:800], provider=self.provider_id,
                         rank=rank, extra={"query": query, "category": self.category, **extra})


def _accepts_keyword(fn: Any, name: str) -> bool:
    """True when fn accepts keyword *name* (explicitly or via **kwargs)."""
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in parameters:
        return True
    return any(param.kind == inspect.Parameter.VAR_KEYWORD
               for param in parameters.values())


def _clean(text: Any) -> str:
    """Strip HTML tags and collapse whitespace in a provider snippet."""
    if not text:
        return ""
    return " ".join(re.sub(r"<[^>]+>", " ", str(text)).split())


# ─────────────────────────────────────────────────────────────────────────────
# web
# ─────────────────────────────────────────────────────────────────────────────
class TavilyProvider(HttpSearchProvider):
    """Tavily search API -- mirrors for LLM agents.

    POST https://api.tavily.com/search
    Body: query, max_results, topic (general|news), search_depth.
    Response: results[].url/.title/.content.
    Free plan: 1,000 credits a month, no card (docs.tavily.com).
    """

    provider_id = "tavily"
    category = "web"
    key_env = "TAVILY_API_KEY"
    monthly_limit = 1000
    limit_env = "TAVILY_MONTHLY_LIMIT"
    url = "https://api.tavily.com/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("POST", self.url, json_body={
            "api_key": self.api_key(), "query": query, "max_results": limit,
            "topic": "general", "search_depth": "basic", "include_answer": False,
        })
        hits = []
        for rank, row in enumerate(payload.get("results") or []):
            hit = self._hit(row.get("url"), row.get("title"), row.get("content"), query, rank)
            if hit:
                hits.append(hit)
        return hits


class TavilyNewsProvider(TavilyProvider):
    """Tavily with topic=news: recent coverage, not general pages."""

    provider_id = "tavily_news"
    category = "news"
    limit_env = "TAVILY_NEWS_MONTHLY_LIMIT"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("POST", self.url, json_body={
            "api_key": self.api_key(), "query": query, "max_results": limit,
            "topic": "news", "search_depth": "basic", "include_answer": False,
        })
        hits = []
        for rank, row in enumerate(payload.get("results") or []):
            hit = self._hit(row.get("url"), row.get("title"), row.get("content"), query, rank)
            if hit:
                hits.append(hit)
        return hits


class ExaProvider(HttpSearchProvider):
    """Exa semantic search API.

    POST https://api.exa.ai/search, header x-api-key.
    Body: the recommended request from Exa's build-with-exa skill:
    query, type auto, contents.highlights true. No numResults or maxCharacters;
    highlights are the token-efficient snippets, and results are cut to limit.
    Response: results[].url/.title/.highlights.
    Free credit: $10 a month, no card; about 2,500 lite searches.
    """

    provider_id = "exa"
    category = "web"
    key_env = "EXA_API_KEY"
    monthly_limit = 2000
    limit_env = "EXA_MONTHLY_LIMIT"
    url = "https://api.exa.ai/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("POST", self.url,
                                headers={"x-api-key": self.api_key()},
                                json_body={"query": query, "type": "auto",
                                           "contents": {"highlights": True}})
        hits = []
        for rank, row in enumerate(payload.get("results") or []):
            if len(hits) >= limit:
                break
            snippet = row.get("highlights")
            if isinstance(snippet, list):
                snippet = " ".join(str(part) for part in snippet if part)
            if not snippet:
                snippet = row.get("text") or row.get("summary") or ""
            hit = self._hit(row.get("url"), row.get("title"), snippet, query, rank)
            if hit:
                hits.append(hit)
        return hits


class SerperProvider(HttpSearchProvider):
    """Serper.dev Google SERP API.

    POST https://google.serper.dev/search, header X-API-KEY.
    Body: q, num. Response: organic[].link/.title/.snippet.
    Free: 2,500 queries once at sign-up, no card. The ledger treats that as a
    monthly cap so a used-up balance stops instead of erroring on every query.
    """

    provider_id = "serper"
    category = "web"
    key_env = "SERPER_API_KEY"
    monthly_limit = 2500
    limit_env = "SERPER_MONTHLY_LIMIT"
    url = "https://google.serper.dev/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("POST", self.url,
                                headers={"X-API-KEY": self.api_key()},
                                json_body={"q": query, "num": limit})
        hits = []
        for rank, row in enumerate(payload.get("organic") or []):
            hit = self._hit(row.get("link"), row.get("title"), row.get("snippet"), query, rank)
            if hit:
                hits.append(hit)
        return hits


class BraveProvider(HttpSearchProvider):
    """Brave Search API -- independent index.

    GET https://api.search.brave.com/res/v1/web/search, header
    X-Subscription-Token, params q and count.
    Response: web.results[].url/.title/.description.
    Needs a card for the free monthly credit, so it is opt-in by adding a key.
    """

    provider_id = "brave"
    category = "web"
    key_env = "BRAVE_API_KEY"
    monthly_limit = 1000
    limit_env = "BRAVE_MONTHLY_LIMIT"
    url = "https://api.search.brave.com/res/v1/web/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("GET", self.url, params={"q": query, "count": limit},
                                headers={"X-Subscription-Token": self.api_key(),
                                         "Accept": "application/json"})
        rows = ((payload.get("web") or {}).get("results") or [])
        hits = []
        for rank, row in enumerate(rows):
            hit = self._hit(row.get("url"), row.get("title"), row.get("description"), query, rank)
            if hit:
                hits.append(hit)
        return hits


class SerpExProvider(HttpSearchProvider):
    """SerpEx search API, kept as a first-class provider.

    GET https://api.serpex.dev/api/search, header Authorization: Bearer KEY.
    Params: q, engine (auto|google), category (web|news).
    Response: organic_results | results | news_results.
    The engine is a managed SERP, so its hits are marked provider="serpex".
    """

    provider_id = "serpex"
    category = "web"
    key_env = "SERPEX_API_KEY"
    monthly_limit = 2000
    limit_env = "SERPEX_MONTHLY_LIMIT"
    url = "https://api.serpex.dev/api/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("GET", self.url,
                                headers={"Authorization": f"Bearer {self.api_key()}"},
                                params={"q": query, "engine": "auto", "category": "web"})
        rows = (payload.get("organic_results") or payload.get("results")
                or payload.get("news_results") or [])
        hits = []
        for rank, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            snippet = row.get("snippet") or row.get("description") or row.get("content") or ""
            title = row.get("title") or ""
            hit = self._hit(row.get("link") or row.get("url"), title, snippet, query, rank)
            if hit:
                hits.append(hit)
        return hits


class SerpApiProvider(HttpSearchProvider):
    """SerpAPI Google results, kept as a first-class provider.

    GET https://serpapi.com/search.json, params api_key, q, num, engine
    (google, or google_news under the news category).
    Response: organic_results[] or news_results[].
    Free plan: 250 searches a month.
    """

    provider_id = "serpapi"
    category = "web"
    key_env = "SERPAPI_API_KEY"
    monthly_limit = 250
    limit_env = "SERPAPI_MONTHLY_LIMIT"
    url = "https://serpapi.com/search.json"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("GET", self.url, params={
            "api_key": self.api_key(), "q": query, "num": limit,
            "engine": "google", "hl": "en"})
        rows = payload.get("organic_results") or payload.get("news_results") or []
        hits = []
        for rank, row in enumerate(rows if isinstance(rows, list) else []):
            if not isinstance(row, dict):
                continue
            hit = self._hit(row.get("link"), row.get("title"), row.get("snippet"), query, rank)
            if hit:
                hits.append(hit)
        return hits


# ─────────────────────────────────────────────────────────────────────────────
# news
# ─────────────────────────────────────────────────────────────────────────────
class GuardianProvider(HttpSearchProvider):
    """The Guardian Open Platform content API.

    GET https://content.guardianapis.com/search, params q, api-key,
    page-size, order-by=relevance, show-fields=trailText.
    Response: response.results[].webUrl/.webTitle/.fields.trailText.
    Free for non-commercial use; a key is free to register.
    """

    provider_id = "guardian"
    category = "news"
    key_env = "GUARDIAN_API_KEY"
    monthly_limit = 5000
    limit_env = "GUARDIAN_MONTHLY_LIMIT"
    url = "https://content.guardianapis.com/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("GET", self.url, params={
            "q": query, "api-key": self.api_key(), "page-size": limit,
            "order-by": "relevance", "show-fields": "trailText"})
        rows = ((payload.get("response") or {}).get("results") or [])
        hits = []
        for rank, row in enumerate(rows):
            trail = (row.get("fields") or {}).get("trailText") or ""
            hit = self._hit(row.get("webUrl"), row.get("webTitle"), trail, query, rank,
                            section=row.get("sectionName"), published=row.get("webPublicationDate"))
            if hit:
                hits.append(hit)
        return hits


# ─────────────────────────────────────────────────────────────────────────────
# papers
# ─────────────────────────────────────────────────────────────────────────────
class OpenAlexProvider(HttpSearchProvider):
    """OpenAlex works search -- no key needed.

    GET https://api.openalex.org/works, params search, per-page, mailto.
    Response: results[].id/.display_name/.doi/.primary_location.landing_page_url.
    A mailto address puts the caller in the polite pool (api.openalex.org docs).
    """

    provider_id = "openalex"
    category = "papers"
    requires_credentials = False
    key_env = "OPENALEX_EMAIL"
    monthly_limit = 0
    url = "https://api.openalex.org/works"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        params = {"search": query, "per-page": limit}
        if self.api_key():
            params["mailto"] = self.api_key()
        payload = self._request("GET", self.url, params=params)
        hits = []
        for rank, row in enumerate(payload.get("results") or []):
            if not isinstance(row, dict):
                continue
            landing = ((row.get("primary_location") or {}).get("landing_page_url"))
            url = landing or row.get("doi") or row.get("id")
            hit = self._hit(url, row.get("display_name"), row.get("display_name"), query, rank,
                            year=row.get("publication_year"), doi=row.get("doi"))
            if hit:
                hits.append(hit)
        return hits


class ArxivProvider(HttpSearchProvider):
    """arXiv Atom API -- no key needed.

    GET https://export.arxiv.org/api/query, params search_query=all:<query>,
    max_results. Response is Atom XML: entry.id/.title/.summary.
    arXiv asks callers to keep request rates low; the ledger caps the month.
    """

    provider_id = "arxiv"
    category = "papers"
    requires_credentials = False
    monthly_limit = 500
    limit_env = "ARXIV_MONTHLY_LIMIT"
    url = "https://export.arxiv.org/api/query"
    ns = {"atom": "http://www.w3.org/2005/Atom"}

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        markup = self._request_text(params={"search_query": f"all:{query}",
                                            "max_results": limit,
                                            "sortBy": "relevance"})
        try:
            root = ET.fromstring(markup)
        except ET.ParseError as exc:
            raise ProviderUnavailable(self.provider_id, "invalid_xml", str(exc)[:120]) from exc
        hits = []
        for rank, entry in enumerate(root.findall("atom:entry", self.ns)):
            link = (entry.findtext("atom:id", default="", namespaces=self.ns) or "").strip()
            title = " ".join((entry.findtext("atom:title", default="", namespaces=self.ns) or "").split())
            summary = " ".join((entry.findtext("atom:summary", default="", namespaces=self.ns) or "").split())
            hit = self._hit(link, title, summary, query, rank)
            if hit:
                hits.append(hit)
        return hits

    def _request_text(self, *, params: dict) -> str:
        """arXiv answers XML, so fetch text and let the caller parse it."""
        merged = {"User-Agent": _USER_AGENT, "Accept": "application/atom+xml"}
        try:
            response = requests.get(self.url, params=params, headers=merged, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProviderUnavailable(self.provider_id, "network_error", str(exc)[:200]) from exc
        if response.status_code == 429:
            raise ProviderUnavailable(self.provider_id, "rate_limited", "HTTP 429")
        if response.status_code >= 400:
            raise ProviderUnavailable(self.provider_id, "http_error", f"HTTP {response.status_code}")
        return response.text or ""


# ─────────────────────────────────────────────────────────────────────────────
# code
# ─────────────────────────────────────────────────────────────────────────────
class GrepAppProvider(HttpSearchProvider):
    """grep.app code search -- no key needed.

    GET https://api.grep.app/v1/search, param q.
    Response: hits.hits[].repo.raw/.path.raw/.content.snippet (snippet is HTML).
    Builds a GitHub blob URL so the acquisition pipeline can fetch the file.
    """

    provider_id = "grep_app"
    category = "code"
    requires_credentials = False
    monthly_limit = 0
    url = "https://api.grep.app/v1/search"

    def collect(self, query: str, *, limit: int) -> list[SearchHit]:
        payload = self._request("GET", self.url, params={"q": query})
        rows = ((payload.get("hits") or {}).get("hits") or [])
        hits = []
        for rank, row in enumerate(rows):
            if not isinstance(row, dict):
                continue
            repo = (row.get("repo") or {}).get("raw") or ""
            path = (row.get("path") or {}).get("raw") or ""
            snippet = (row.get("content") or {}).get("snippet") or ""
            url = f"https://github.com/{repo}/blob/HEAD/{path}" if repo and path else None
            hit = self._hit(url, f"{repo}/{path}" if repo else path, snippet, query, rank,
                            repo=repo, path=path)
            if hit:
                hits.append(hit)
        return hits


# ─────────────────────────────────────────────────────────────────────────────
# chain
# ─────────────────────────────────────────────────────────────────────────────
class CategoryChain:
    """Ordered providers for one category.

    The chain answers with the first providers that return hits, in the order
    given. A provider that is missing, over quota or failing is skipped with a
    recorded reason; the chain never raises for a single bad provider. Hits are
    de-duplicated by URL, and each hit keeps its provider rank for RRF.
    """

    def __init__(self, category: str, providers: Iterable[HttpSearchProvider], *,
                 max_providers: int = 2) -> None:
        self.category = category
        self.providers = list(providers)
        self.max_providers = max_providers
        self.last_errors: list[dict[str, str]] = []

    def search(self, query: str, *, limit: int = 5,
               objective: str | None = None) -> list[SearchHit]:
        self.last_errors = []
        hits: list[SearchHit] = []
        seen: set[str] = set()
        answered = 0
        for provider in self.providers:
            if answered >= self.max_providers:
                break
            status = provider.availability()
            if not status.get("available"):
                self.last_errors.append({"provider": provider.provider_id,
                                         "reason": str(status.get("reason") or "unavailable")})
                continue
            try:
                if _accepts_keyword(provider.search, "objective"):
                    found = provider.search(query, limit=limit, objective=objective)
                else:
                    found = provider.search(query, limit=limit)
            except ProviderUnavailable as exc:
                self.last_errors.append({"provider": provider.provider_id, "reason": exc.reason})
                continue
            except Exception as exc:  # an adapter bug must not stop the chain
                log.warning("internet providers: %s failed: %s", provider.provider_id, exc)
                self.last_errors.append({"provider": provider.provider_id,
                                         "reason": type(exc).__name__})
                continue
            if not found:
                self.last_errors.append({"provider": provider.provider_id, "reason": "no_results"})
                continue
            answered += 1
            for hit in found:
                if hit.url in seen:
                    continue
                seen.add(hit.url)
                hits.append(hit)
            if len(hits) >= limit:
                break
        return hits[:limit]

    def status(self) -> list[dict[str, Any]]:
        rows = []
        for provider in self.providers:
            try:
                rows.append(dict(provider.availability()))
            except Exception as exc:
                rows.append({"provider": getattr(provider, "provider_id", "?"),
                             "available": False, "reason": f"probe failed: {type(exc).__name__}"})
        return rows


# Order matters: a provider earlier in the list answers first.
_WEB_ORDER = (TavilyProvider, ExaProvider, SerperProvider, SerpExProvider,
              SerpApiProvider, BraveProvider)
_NEWS_ORDER = (TavilyNewsProvider, GuardianProvider, SerpExProvider, SerpApiProvider)
_PAPERS_ORDER = (OpenAlexProvider, ArxivProvider)
_CODE_ORDER = (GrepAppProvider,)

_ORDER = {"web": _WEB_ORDER, "news": _NEWS_ORDER, "papers": _PAPERS_ORDER,
          "code": _CODE_ORDER}


def build_chains(ledger: QuotaLedger | None = None) -> dict[str, CategoryChain]:
    """Build one chain per category from the providers this module declares."""
    shared = ledger or QuotaLedger()
    return {category: CategoryChain(category, [cls(shared) for cls in classes])
            for category, classes in _ORDER.items()}


def all_providers(ledger: QuotaLedger | None = None) -> list[HttpSearchProvider]:
    """Every declared provider once, in category order (for status reports)."""
    shared = ledger or QuotaLedger()
    seen: set[str] = set()
    out: list[HttpSearchProvider] = []
    for classes in _ORDER.values():
        for cls in classes:
            provider = cls(shared)
            if provider.provider_id in seen:
                continue
            seen.add(provider.provider_id)
            out.append(provider)
    return out


def provider_report(ledger: QuotaLedger | None = None) -> list[dict[str, Any]]:
    """Availability of every provider, for health output and diagnostics."""
    rows = []
    for provider in all_providers(ledger):
        try:
            rows.append(dict(provider.availability()))
        except Exception as exc:
            rows.append({"provider": provider.provider_id, "available": False,
                         "reason": f"probe failed: {type(exc).__name__}"})
    return rows


def _blocking_reasons(chain: CategoryChain) -> list[str]:
    """Plain reasons a chain cannot answer. Prefer configured-but-blocked
    providers (quota reached, cooling down) over missing-key noise."""
    rows = chain.status()
    blocked = [f"{row.get('provider')}: {row.get('reason')}"
               for row in rows if not row.get("available")
               and "is not set" not in str(row.get("reason", ""))]
    if blocked:
        return blocked
    missing = [f"{row.get('provider')}: {row.get('reason')}"
               for row in rows if not row.get("available")]
    return missing[:1] or ["no provider is configured"]


def _usable_providers(chain: CategoryChain) -> list[str]:
    try:
        return [row["provider"] for row in chain.status() if row.get("available")]
    except Exception:
        return []


def search_via_manager(query: str, *, max_results: int = 5,
                       objective: str | None = None,
                       fallback_categories: tuple[str, ...] = ("news", "papers", "code")) -> dict[str, Any]:
    """One query through the internet manager's category chains.

    This is the same provider registry and quota ledger that
    ``/internet/search/discover`` uses (``build_chains()``). The web chain is
    tried first. Only when no web provider is usable (missing key, monthly
    quota reached, cooling down) do the keyless papers/code chains, or an
    available news provider, answer as a clearly labelled fallback. Failures
    and quota limits are returned as a plain ``error`` string; results are
    never invented.
    """
    started = time.time()
    query = (query or "").strip()
    if not query:
        return {"query": query, "results": [], "count": 0,
                "error": "empty query", "duration_ms": 0.0}
    limit = max(1, min(int(max_results or 5), 10))
    chains = build_chains()

    def _rows(hits: Iterable[SearchHit], category: str) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for hit in hits:
            url = str(getattr(hit, "url", "") or "")
            if not url:
                continue
            rows.append({
                "title": str(getattr(hit, "title", "") or "")[:200],
                "url": url,
                "domain": urlparse(url).hostname or "",
                "snippet": str(getattr(hit, "snippet", "") or "")[:800],
                "provider": str(getattr(hit, "provider", "") or "unknown"),
                "category": category,
            })
        return rows[:limit]

    def _done(rows: list[dict[str, Any]], *, category: str, fallback: bool,
              warnings: list[str]) -> dict[str, Any]:
        out: dict[str, Any] = {"query": query, "results": rows, "count": len(rows),
                               "category": category, "fallback": fallback,
                               "duration_ms": round((time.time() - started) * 1000, 1)}
        if warnings:
            out["warnings"] = warnings
        return out

    web = chains.get("web")
    usable_web = _usable_providers(web) if web is not None else []
    if usable_web:
        hits = web.search(query, limit=limit, objective=objective)
        if hits:
            return _done(_rows(hits, "web"), category="web", fallback=False,
                         warnings=[])
        reasons = [f"{row.get('provider')}: {row.get('reason')}"
                   for row in web.last_errors] or ["no results"]
        return {"query": query, "results": [], "count": 0,
                "error": "web search returned no results: " + "; ".join(reasons),
                "category": "web", "fallback": False,
                "duration_ms": round((time.time() - started) * 1000, 1)}

    web_reasons = _blocking_reasons(web) if web is not None else ["web chain missing"]
    warnings = ["web search unavailable: " + "; ".join(web_reasons)]
    for category in fallback_categories:
        chain = chains.get(category)
        if chain is None:
            continue
        usable = _usable_providers(chain)
        if not usable:
            continue
        hits = chain.search(query, limit=limit, objective=objective)
        rows = _rows(hits, category) if hits else []
        if rows:
            note = (f"{warnings[0]}; used {category} fallback "
                    f"({', '.join(sorted({row['provider'] for row in rows}))})")
            return _done(rows, category=category, fallback=True, warnings=[note])
        reasons = [f"{row.get('provider')}: {row.get('reason')}"
                   for row in chain.last_errors] or ["no results"]
        warnings.append(f"{category} fallback failed: " + "; ".join(reasons))
    return {"query": query, "results": [], "count": 0,
            "error": "search failed: " + "; ".join(warnings),
            "warnings": warnings, "fallback": True,
            "duration_ms": round((time.time() - started) * 1000, 1)}


__all__ = ["ArxivProvider", "BraveProvider", "CATEGORIES", "CategoryChain", "ExaProvider",
           "GrepAppProvider", "GuardianProvider", "HttpSearchProvider", "OpenAlexProvider",
           "QuotaLedger", "SerpApiProvider", "SerpExProvider", "SerperProvider", "TavilyNewsProvider",
           "TavilyProvider", "all_providers", "build_chains", "provider_report",
           "search_via_manager"]


class CategorySearchProvider:
    """R20 ``SearchProvider`` over one category chain.

    This is the adapter that lets the governed research pipeline
    (``modules.internet.orchestrator``) use the same providers as the internet
    manager, so there is one search authority instead of two.
    """

    requires_credentials = False

    def __init__(self, chain: CategoryChain) -> None:
        self.chain = chain
        self.provider_id = f"category_{chain.category}"

    def availability(self) -> dict[str, Any]:
        statuses = self.chain.status()
        usable = [row["provider"] for row in statuses if row.get("available")]
        return {"provider": self.provider_id, "category": self.chain.category,
                "available": bool(usable), "requires_credentials": False,
                "usable_providers": usable,
                "reason": "" if usable else "no provider in this category is configured",
                "providers": statuses}

    def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        status = self.availability()
        if not status["available"]:
            raise ProviderUnavailable(self.provider_id, "no_provider_available",
                                      status["reason"])
        hits = self.chain.search(query, limit=limit)
        if not hits:
            reasons = "; ".join(f"{row['provider']}: {row['reason']}"
                                for row in self.chain.last_errors) or "no results"
            raise ProviderUnavailable(self.provider_id, "no_results", reasons[:200])
        return hits


if __name__ == "__main__":  # pragma: no cover - operator diagnostics
    import sys

    rows = provider_report()
    width = max(len(row["provider"]) for row in rows)
    for row in rows:
        mark = "ok  " if row.get("available") else "off "
        detail = row.get("reason") or f"used {row.get('used_this_month', 0)}"
        print(f"{mark}{row['provider']:<{width}}  {row.get('category', ''):<7} {detail}")
    sys.exit(0)
