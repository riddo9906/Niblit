"""Opt-in Webz.io provider for the native Internet Manager.

Webz is credit-metered. This adapter is never registered by default; callers
must explicitly select it and provide a per-research credit budget.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.parse
from dataclasses import dataclass
from typing import Any, Callable, Mapping

import httpx

from modules.internet.plan import ProviderUnavailable, SearchHit

DEFAULT_BASE_URL = "https://api.webz.io"
TOKEN_ENV = "WEBZ_API_TOKEN"
ENDPOINT = "/api/news"


class WebzConfigurationError(ValueError):
    pass


def validate_cursor(base_url: str, cursor: str) -> str:
    """Resolve a provider cursor without allowing an origin or endpoint change.

    The bearer token is only ever sent to the configured HTTPS origin and the
    documented News API path. Absolute and scheme-relative cursors are refused.
    """
    base = urllib.parse.urlsplit(base_url)
    candidate = urllib.parse.urlsplit(cursor)
    if candidate.scheme or candidate.netloc or cursor.startswith("//"):
        raise WebzConfigurationError("Webz pagination cursor must be relative")
    if candidate.fragment or candidate.username or candidate.password:
        raise WebzConfigurationError("Webz pagination cursor contains forbidden URL parts")
    resolved = urllib.parse.urljoin(base_url.rstrip("/") + "/", cursor)
    target = urllib.parse.urlsplit(resolved)
    base_port = base.port or 443
    target_port = target.port or 443
    if (base.scheme != "https" or target.scheme != "https"
            or (target.hostname or "").lower() != (base.hostname or "").lower()
            or target_port != base_port
            or target.path.rstrip("/") != ENDPOINT):
        raise WebzConfigurationError("Webz pagination cursor changed origin or endpoint")
    return resolved


@dataclass(frozen=True)
class WebzSettings:
    base_url: str = DEFAULT_BASE_URL
    timeout_seconds: float = 12.0
    page_size: int = 50

    @classmethod
    def from_env(cls) -> "WebzSettings":
        base_url = (os.environ.get("WEBZ_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")
        parsed = urllib.parse.urlsplit(base_url)
        if (parsed.scheme != "https" or (parsed.hostname or "").lower() != "api.webz.io"
                or parsed.port not in (None, 443) or parsed.username or parsed.password
                or parsed.path not in ("", "/")):
            raise WebzConfigurationError("WEBZ_BASE_URL must be the official https://api.webz.io origin")
        try:
            timeout = float(os.environ.get("WEBZ_TIMEOUT", "12"))
            page_size = int(os.environ.get("WEBZ_PAGE_SIZE", "50"))
        except (TypeError, ValueError) as exc:
            raise WebzConfigurationError("invalid Webz timeout or page size") from exc
        if not 1 <= timeout <= 60 or not 1 <= page_size <= 100:
            raise WebzConfigurationError("Webz timeout/page size is outside safe bounds")
        return cls(base_url=base_url, timeout_seconds=timeout, page_size=page_size)


class WebzSearchProvider:
    """Credit-bounded, explicit Webz provider returning native SearchHits."""

    provider_id = "webz.io"
    requires_credentials = True

    def __init__(self, *, max_credits: int, token: str | None = None,
                 settings: WebzSettings | None = None,
                 transport: Callable[..., Any] | None = None) -> None:
        if isinstance(max_credits, bool) or not isinstance(max_credits, int) or not 1 <= max_credits <= 20:
            raise WebzConfigurationError("webz_credits must be an integer between 1 and 20")
        self.max_credits = max_credits
        self.token = (token if token is not None else os.environ.get(TOKEN_ENV, "")).strip()
        self.settings = settings or WebzSettings.from_env()
        self._transport = transport
        self.credits_used = 0
        self.requests_left: int | None = None

    def availability(self) -> dict[str, Any]:
        configured = bool(self.token)
        within_budget = self.credits_used < self.max_credits
        return {
            "provider": self.provider_id,
            "available": configured and within_budget,
            "requires_credentials": True,
            "configured": configured,
            "credits_budget": self.max_credits,
            "credits_used": self.credits_used,
            "credits_remaining": max(0, self.max_credits - self.credits_used),
            "reason": ("WEBZ_API_TOKEN is not configured" if not configured else
                       "per-research Webz credit budget exhausted" if not within_budget else ""),
        }

    def _get(self, url: str, params: Mapping[str, Any] | None) -> dict[str, Any]:
        try:
            if self._transport is not None:
                response = self._transport(url=url, params=params,
                                           headers={"Authorization": f"Bearer {self.token}",
                                                    "Accept": "application/json"},
                                           timeout=self.settings.timeout_seconds)
            else:
                with httpx.Client(timeout=self.settings.timeout_seconds, trust_env=False,
                                  follow_redirects=False) as client:
                    response = client.get(url, params=params,
                                          headers={"Authorization": f"Bearer {self.token}",
                                                   "Accept": "application/json"})
        except httpx.RequestError as exc:
            raise ProviderUnavailable(self.provider_id, "transport_error",
                                       type(exc).__name__) from exc
        status = int(response.status_code)
        if len(getattr(response, "content", b"")) > 5_000_000:
            raise ProviderUnavailable(self.provider_id, "response_too_large",
                                       "Webz response exceeded the 5 MB page limit")
        if status in (301, 302, 303, 307, 308):
            raise ProviderUnavailable(self.provider_id, "redirect_refused",
                                       "Webz API redirects are not followed")
        if status in (401, 403):
            raise ProviderUnavailable(self.provider_id, "authentication_failed",
                                       "Webz rejected the configured credentials")
        if status == 429:
            raise ProviderUnavailable(self.provider_id, "rate_limited",
                                       "Webz rate limit reached")
        if status < 200 or status >= 300:
            raise ProviderUnavailable(self.provider_id, "provider_http_error",
                                       f"Webz returned HTTP {status}")
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise ProviderUnavailable(self.provider_id, "invalid_json",
                                       "Webz returned invalid JSON") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("posts"), list):
            raise ProviderUnavailable(self.provider_id, "invalid_response",
                                       "Webz response must contain a posts array")
        return payload

    def search(self, query: str, *, limit: int = 5) -> list[SearchHit]:
        status = self.availability()
        if not status["available"]:
            raise ProviderUnavailable(self.provider_id, "unavailable", status["reason"])
        q = str(query or "").strip()
        if not q or any(ord(char) < 32 for char in q):
            raise ProviderUnavailable(self.provider_id, "invalid_query",
                                       "Webz query must be non-empty and contain no control characters")
        remaining = self.max_credits - self.credits_used
        page_size = min(max(1, int(limit)), self.settings.page_size, 100)
        url = self.settings.base_url + ENDPOINT
        params: dict[str, Any] | None = {"q": q, "size": page_size, "sort": "crawled"}
        hits: list[SearchHit] = []
        pages = 0
        while remaining > 0:
            # Count attempts conservatively: a transport failure may occur after
            # the provider has received and billed the request.
            self.credits_used += 1
            remaining -= 1
            payload = self._get(url, params)
            pages += 1
            try:
                self.requests_left = int(payload.get("requests_left"))
            except (TypeError, ValueError):
                self.requests_left = None
            posts = payload["posts"]
            for index, post in enumerate(posts):
                if not isinstance(post, Mapping):
                    continue
                article_url = str(post.get("url") or "").strip()
                title = str(post.get("title") or "").strip()
                article_text = str(post.get("text") or post.get("summary") or "").strip()
                if not article_url or not title or not article_text:
                    continue
                parsed = urllib.parse.urlsplit(article_url)
                if parsed.scheme != "https" or not parsed.hostname:
                    continue
                from modules.governed_research import _url_allowed

                allowed, _reason = _url_allowed(article_url)
                if not allowed:
                    continue
                trust = post.get("trust") if isinstance(post.get("trust"), Mapping) else {}
                syndication = post.get("syndication") if isinstance(post.get("syndication"), Mapping) else {}
                thread = post.get("thread") if isinstance(post.get("thread"), Mapping) else {}
                entities = post.get("entities") if isinstance(post.get("entities"), Mapping) else {}
                orgs = entities.get("organizations") if isinstance(entities.get("organizations"), list) else []
                tickers = sorted({str(t.get("ticker")).upper()
                                  for org in orgs if isinstance(org, Mapping)
                                  for t in (org.get("tickers") or [])
                                  if isinstance(t, Mapping) and t.get("ticker")})
                metadata = {
                    "provider": self.provider_id,
                    "article_id": str(post.get("uuid") or ""),
                    "published": str(post.get("published") or ""),
                    "crawled": str(post.get("crawled") or ""),
                    "language": str(post.get("language") or ""),
                    "sentiment": str(post.get("sentiment") or ""),
                    "topics": list(post.get("topics") or [])[:20],
                    "categories": list(post.get("categories") or [])[:20],
                    "tickers": tickers[:30],
                    "trust": dict(trust),
                    "syndication": dict(syndication),
                    "syndication_group": str(syndication.get("syndicated_id") or ""),
                    "provider_query": q,
                    "page": pages,
                    "provider_requests_left": self.requests_left,
                    "article_text_sha256": hashlib.sha256(article_text.encode("utf-8")).hexdigest(),
                    "article_text": article_text[:100_000],
                    "article_text_truncated": len(article_text) > 100_000,
                    "provider_domain": str(thread.get("site") or parsed.hostname),
                }
                hits.append(SearchHit(
                    url=article_url, title=title, snippet=(str(post.get("summary") or article_text))[:500],
                    provider=self.provider_id, rank=len(hits), extra={"webz": metadata},
                ))
                if len(hits) >= limit:
                    break
            if len(hits) >= limit or remaining <= 0:
                break
            cursor = payload.get("next")
            if not cursor or not payload.get("more_results_available"):
                break
            try:
                url = validate_cursor(self.settings.base_url, str(cursor))
            except WebzConfigurationError as exc:
                raise ProviderUnavailable(self.provider_id, "unsafe_cursor", str(exc)) from exc
            params = None
        return hits


__all__ = ["WebzSearchProvider", "WebzSettings", "WebzConfigurationError", "validate_cursor"]
