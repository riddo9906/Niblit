from __future__ import annotations

import json

import pytest

from modules.internet.plan import SearchHit
from modules.internet.store import InternetStore
from modules.internet.webz import (
    WebzConfigurationError,
    WebzSearchProvider,
    WebzSettings,
    validate_cursor,
)
from modules.internet.orchestrator import ResearchOrchestrator


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload
        self.content = json.dumps(payload).encode()

    def json(self):
        return self._payload


def test_cursor_is_confined_to_official_origin_and_endpoint():
    assert validate_cursor("https://api.webz.io", "/api/news?cursor=next") == (
        "https://api.webz.io/api/news?cursor=next"
    )
    assert validate_cursor("https://api.webz.io", "api/news?cursor=next") == (
        "https://api.webz.io/api/news?cursor=next"
    )
    for cursor in (
        "//attacker.invalid/collect",
        "https://attacker.invalid/api/news",
        "/other/path",
        "http://api.webz.io/api/news",
    ):
        with pytest.raises(WebzConfigurationError):
            validate_cursor("https://api.webz.io", cursor)


def test_provider_uses_bearer_header_and_never_puts_token_in_url():
    observed = []
    payload = {
        "posts": [{
            "uuid": "article-1",
            "url": "https://example.org/news/1",
            "title": "Microsoft announces cloud results",
            "text": "Microsoft reported cloud revenue growth in its latest earnings release.",
            "summary": "Cloud revenue grew.",
            "published": "2026-11-29T10:00:00Z",
            "trust": {"bias": "unknown", "categories": ["business"]},
            "syndication": {"syndicated": True, "syndicated_id": "wire-42"},
            "thread": {"site": "example.org"},
        }],
        "requests_left": 99,
        "more_results_available": 0,
    }

    def transport(**kwargs):
        observed.append(kwargs)
        return FakeResponse(payload)

    provider = WebzSearchProvider(
        max_credits=2, token="test-secret",
        settings=WebzSettings(), transport=transport,
    )
    hits = provider.search("Microsoft cloud earnings", limit=3)

    assert len(hits) == 1
    assert provider.credits_used == 1
    assert observed[0]["headers"]["Authorization"] == "Bearer test-secret"
    assert "test-secret" not in observed[0]["url"]
    assert observed[0]["url"] == "https://api.webz.io/api/news"
    assert hits[0].extra["webz"]["syndication_group"] == "wire-42"
    assert hits[0].extra["webz"]["article_text_sha256"]
    assert "test-secret" not in repr(provider.availability())


def test_provider_enforces_credit_budget_before_second_request():
    calls = []

    def transport(**kwargs):
        calls.append(kwargs)
        return FakeResponse({"posts": [], "more_results_available": 0})

    provider = WebzSearchProvider(
        max_credits=1, token="test-secret",
        settings=WebzSettings(), transport=transport,
    )
    assert provider.search("first query") == []
    with pytest.raises(Exception) as exc:
        provider.search("second query")
    assert "budget" in str(exc.value).lower()
    assert len(calls) == 1
    assert provider.credits_used == 1


def test_webz_is_not_registered_by_default():
    from modules.internet.plan import build_registry

    assert "webz.io" not in {provider.provider_id for provider in build_registry()}


def test_webz_article_body_and_provenance_enter_native_internet_store(tmp_path, monkeypatch):
    monkeypatch.setenv("WEBZ_API_TOKEN", "test-secret")
    monkeypatch.setattr("modules.governed_research._url_allowed", lambda _url: (True, "allowed"))

    article_text = (
        "Microsoft reported that cloud revenue increased during the latest quarter. "
        "The company attributed growth to demand for artificial intelligence services. "
        "Management also described infrastructure investment and enterprise adoption."
    )
    metadata = {
        "provider": "webz.io",
        "article_id": "webz-uuid-1",
        "published": "2026-11-29T10:00:00Z",
        "crawled": "2026-11-29T11:00:00Z",
        "trust": {"bias": "unknown", "categories": ["business"]},
        "syndication": {"syndicated": True, "syndicated_id": "wire-42"},
        "syndication_group": "wire-42",
        "provider_query": "Microsoft cloud earnings",
        "article_text": article_text,
        "article_text_sha256": __import__("hashlib").sha256(article_text.encode()).hexdigest(),
    }

    def fake_search(self, query, *, limit=5):
        self.credits_used += 1
        return [SearchHit(
            url="https://example.org/news/microsoft",
            title="Microsoft cloud earnings",
            snippet=article_text[:200],
            provider="webz.io",
            rank=0,
            extra={"webz": metadata},
        )]

    monkeypatch.setattr(WebzSearchProvider, "search", fake_search)
    store = InternetStore(tmp_path / "internet.sqlite3")
    orchestrator = ResearchOrchestrator(store=store, providers=[])
    record = orchestrator.submit(
        objective="Research Microsoft cloud earnings and artificial intelligence revenue.",
        request={
            "objective": "Research Microsoft cloud earnings and artificial intelligence revenue.",
            "provider_ids": ["webz.io"],
        },
        budget={"max_queries": 1, "max_sources": 2, "webz_credits": 1},
    )
    result = orchestrator.run(record["research_id"])

    assert result["sources"]
    assert result["documents"]
    document = store.document_for_source(result["sources"][0]["source_id"])
    assert document is not None
    assert "Microsoft reported that cloud revenue increased" in document["text"]
    source_detail = json.loads(result["sources"][0]["detail"])
    provider_metadata = source_detail["provider_metadata"]
    assert provider_metadata["article_id"] == "webz-uuid-1"
    assert provider_metadata["syndication_group"] == "wire-42"
    assert provider_metadata["article_text_sha256"] == metadata["article_text_sha256"]
    usage_events = [event for event in store.events(record["research_id"])
                    if event.get("stage") == "provider_usage"]
    assert usage_events
    assert usage_events[-1]["detail"]["providers"][0]["credits_used"] == 1


def test_research_api_accepts_explicit_provider_selection_and_budget():
    from modules.internet.api import ResearchRequestIn

    request = ResearchRequestIn(
        objective="Research Microsoft cloud earnings and revenue",
        provider_ids=["webz.io"],
        budget={"webz_credits": 2},
    )
    assert request.provider_ids == ["webz.io"]
    assert request.budget["webz_credits"] == 2

def test_unsafe_next_cursor_is_rejected_before_bearer_token_is_sent():
    calls = []

    def transport(**kwargs):
        calls.append(kwargs)
        return FakeResponse({
            "posts": [],
            "more_results_available": 1,
            "next": "//attacker.invalid/collect",
        })

    provider = WebzSearchProvider(
        max_credits=2, token="test-secret",
        settings=WebzSettings(), transport=transport,
    )
    with pytest.raises(Exception) as exc:
        provider.search("market news", limit=5)
    assert "unsafe_cursor" in str(exc.value)
    assert len(calls) == 1
    assert calls[0]["url"] == "https://api.webz.io/api/news"


def test_provider_refuses_non_official_api_origin(monkeypatch):
    monkeypatch.setenv("WEBZ_BASE_URL", "https://attacker.invalid")
    with pytest.raises(WebzConfigurationError):
        WebzSettings.from_env()


def test_credit_budget_must_be_an_integer():
    with pytest.raises(WebzConfigurationError):
        WebzSearchProvider(max_credits=1.5, token="test-secret", settings=WebzSettings())
