"""Tests for the category-routed internet providers.

No network is used. HTTP calls are replaced at the module boundary, so the
parsing, quota, cooldown and chain logic under test is the production code.
"""

from __future__ import annotations

import json

import pytest

from modules.internet.plan import ProviderUnavailable, SearchHit
from modules.internet.providers import (ArxivProvider, CategoryChain, CategorySearchProvider,
                                        GrepAppProvider, OpenAlexProvider, QuotaLedger,
                                        SerperProvider, TavilyProvider, build_chains,
                                        provider_report, search_via_manager)


class FakeResponse:
    def __init__(self, payload=None, *, status=200, text=None):
        self._payload = payload if payload is not None else {}
        self.status_code = status
        self.text = text if text is not None else json.dumps(self._payload)

    def json(self):
        if isinstance(self.text, str) and self.text.startswith("<"):
            raise ValueError("not json")
        return self._payload


@pytest.fixture()
def ledger(tmp_path):
    return QuotaLedger(str(tmp_path / "provider_usage.json"))


def test_missing_key_reports_the_env_name(monkeypatch, ledger):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)
    status = TavilyProvider(ledger).availability()
    assert status["available"] is False
    assert "TAVILY_API_KEY" in status["reason"]
    assert status["category"] == "web"


def test_monthly_quota_stops_the_provider(monkeypatch, ledger):
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    monkeypatch.setenv("TAVILY_MONTHLY_LIMIT", "1")
    provider = TavilyProvider(ledger)
    ledger.record_use("tavily")
    status = provider.availability()
    assert status["available"] is False
    assert "monthly quota" in status["reason"]


def test_ledger_resets_on_a_new_month(tmp_path):
    path = tmp_path / "usage.json"
    path.write_text(json.dumps({"month": "1999-01", "counts": {"tavily": 99}}),
                    encoding="utf-8")
    assert QuotaLedger(str(path)).usage("tavily") == 0


def test_provider_failure_sets_a_cooldown(monkeypatch, ledger):
    monkeypatch.setenv("TAVILY_API_KEY", "k")

    class Failing(TavilyProvider):
        def collect(self, query, *, limit):
            raise ProviderUnavailable("tavily", "auth_failed", "HTTP 401")

    provider = Failing(ledger)
    with pytest.raises(ProviderUnavailable):
        provider.search("q", limit=3)
    status = provider.availability()
    assert status["available"] is False
    assert "cooling down" in status["reason"]


def test_tavily_parses_results_into_hits(monkeypatch, ledger):
    monkeypatch.setenv("TAVILY_API_KEY", "k")
    payload = {"results": [{"url": "https://a.example/x", "title": "A",
                            "content": "<b>body</b> text"},
                           {"url": None, "title": "no url", "content": "skip"}]}
    monkeypatch.setattr("modules.internet.providers.requests.request",
                        lambda *a, **k: FakeResponse(payload))
    hits = TavilyProvider(ledger).search("q", limit=5)
    assert [hit.url for hit in hits] == ["https://a.example/x"]
    assert hits[0].provider == "tavily"
    assert hits[0].snippet == "body text"
    assert ledger.usage("tavily") == 1


def test_serper_parses_organic_results(monkeypatch, ledger):
    monkeypatch.setenv("SERPER_API_KEY", "k")
    payload = {"organic": [{"link": "https://b.example/y", "title": "B", "snippet": "snip"}]}
    monkeypatch.setattr("modules.internet.providers.requests.request",
                        lambda *a, **k: FakeResponse(payload))
    hits = SerperProvider(ledger).search("q", limit=5)
    assert hits[0].url == "https://b.example/y"
    assert hits[0].snippet == "snip"


def test_openalex_falls_back_to_the_doi(monkeypatch, ledger):
    payload = {"results": [{"id": "https://openalex.org/W1", "display_name": "Paper",
                             "doi": "https://doi.org/10.1/x",
                             "primary_location": {"landing_page_url": None}}]}
    monkeypatch.setattr("modules.internet.providers.requests.request",
                        lambda *a, **k: FakeResponse(payload))
    hits = OpenAlexProvider(ledger).search("steel", limit=5)
    assert hits[0].url == "https://doi.org/10.1/x"
    assert hits[0].provider == "openalex"


def test_arxiv_parses_atom_xml(monkeypatch, ledger):
    xml = ("<feed xmlns='http://www.w3.org/2005/Atom'>"
           "<entry><id>http://arxiv.org/abs/1</id><title>Title</title>"
           "<summary>Summary text</summary></entry></feed>")
    monkeypatch.setattr("modules.internet.providers.requests.get",
                        lambda *a, **k: FakeResponse(text=xml))
    hits = ArxivProvider(ledger).search("steel", limit=5)
    assert hits[0].url == "http://arxiv.org/abs/1"
    assert hits[0].title == "Title"


def test_grep_app_builds_a_github_url(monkeypatch, ledger):
    payload = {"hits": {"hits": [{"repo": {"raw": "o/r"}, "path": {"raw": "a.py"},
                                   "content": {"snippet": "<mark>x</mark> = 1"}}]}}
    monkeypatch.setattr("modules.internet.providers.requests.request",
                        lambda *a, **k: FakeResponse(payload))
    hits = GrepAppProvider(ledger).search("x", limit=5)
    assert hits[0].url == "https://github.com/o/r/blob/HEAD/a.py"
    assert hits[0].snippet == "x = 1"


def test_chain_skips_an_unready_provider_and_uses_the_next(monkeypatch, ledger):
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    class Ready:
        provider_id = "ready"
        requires_credentials = False

        def availability(self):
            return {"provider": "ready", "available": True}

        def search(self, query, *, limit=5):
            return [SearchHit("https://r.example/1", "R", "text", "ready", 0)]

    chain = CategoryChain("web", [TavilyProvider(ledger), Ready()])
    hits = chain.search("q", limit=3)
    assert [hit.url for hit in hits] == ["https://r.example/1"]
    assert any(row["provider"] == "tavily" for row in chain.last_errors)


def test_chain_never_raises_for_a_broken_provider(ledger):
    class Broken:
        provider_id = "broken"
        requires_credentials = False

        def availability(self):
            return {"provider": "broken", "available": True}

        def search(self, query, *, limit=5):
            raise RuntimeError("adapter bug")

    chain = CategoryChain("web", [Broken()])
    assert chain.search("q", limit=3) == []
    assert chain.last_errors[0]["reason"] == "RuntimeError"


def test_category_provider_matches_the_r20_contract(ledger):
    class Ready:
        provider_id = "ready"
        requires_credentials = False

        def availability(self):
            return {"provider": "ready", "available": True}

        def search(self, query, *, limit=5):
            return [SearchHit("https://r.example/2", "R", "t", "ready", 0)]

    provider = CategorySearchProvider(CategoryChain("web", [Ready()]))
    assert provider.availability()["available"] is True
    assert provider.search("q", limit=2)[0].url == "https://r.example/2"

    empty = CategorySearchProvider(CategoryChain("web", []))
    assert empty.availability()["available"] is False
    with pytest.raises(ProviderUnavailable):
        empty.search("q", limit=2)


class StubProvider:
    def __init__(self, provider_id, hits=None, *, available=True, reason=""):
        self.provider_id = provider_id
        self.requires_credentials = False
        self._hits = hits or []
        self._available = available
        self._reason = reason
        self.calls = 0

    def availability(self):
        return {"provider": self.provider_id, "available": self._available,
                "reason": self._reason}

    def search(self, query, *, limit=5):
        self.calls += 1
        return list(self._hits)[:limit]


def _chains_with(monkeypatch, web, others=None):
    chains = {"web": CategoryChain("web", web)}
    for category, providers in (others or {}).items():
        chains[category] = CategoryChain(category, providers)
    monkeypatch.setattr("modules.internet.providers.build_chains", lambda ledger=None: chains)
    return chains


def test_manager_search_passes_objective_only_to_providers_that_accept_it(monkeypatch):
    seen = {}

    class ObjectiveProvider:
        provider_id = "objective_provider"
        requires_credentials = False

        def availability(self):
            return {"provider": self.provider_id, "available": True}

        def search(self, query, *, limit=5, objective=None):
            seen["objective"] = objective
            return [SearchHit("https://obj.example/1", "O", "t", self.provider_id, 0)]

    _chains_with(monkeypatch, [ObjectiveProvider()])
    objective = "Rank official notices first; exclude forums; pull dates."
    out = search_via_manager("eskom", max_results=3, objective=objective)
    assert seen["objective"] == objective
    assert out["results"][0]["provider"] == "objective_provider"


def test_manager_search_drops_objective_for_provider_without_support(monkeypatch):
    web = StubProvider("tavily", [SearchHit("https://news.example/a", "A", "recent item",
                                           "tavily", 0)])
    _chains_with(monkeypatch, [web])
    out = search_via_manager("eskom", max_results=3,
                             objective="Rank primary sources first; exclude forums.")
    assert out["count"] == 1 and out["results"][0]["provider"] == "tavily"


def test_manager_search_uses_web_chain_first(monkeypatch):
    web = StubProvider("tavily", [SearchHit("https://news.example/a", "A", "recent item",
                                           "tavily", 0)])
    papers = StubProvider("openalex", [SearchHit("https://paper.example/p", "P", "paper",
                                               "openalex", 0)])
    _chains_with(monkeypatch, [web], {"papers": [papers]})
    out = search_via_manager("load shedding news", max_results=3)
    assert out["count"] == 1
    assert out["category"] == "web" and out["fallback"] is False
    assert out["results"][0]["provider"] == "tavily"
    assert out["results"][0]["url"] == "https://news.example/a"
    assert out["results"][0]["domain"] == "news.example"
    assert out["results"][0]["snippet"] == "recent item"
    assert papers.calls == 0


def test_manager_search_falls_back_only_when_web_unusable(monkeypatch):
    web = StubProvider("tavily", available=False,
                       reason="monthly quota reached (1000/1000)")
    papers = StubProvider("openalex", [SearchHit("https://paper.example/p", "P", "paper",
                                               "openalex", 0)])
    _chains_with(monkeypatch, [web], {"papers": [papers]})
    out = search_via_manager("steel", max_results=3)
    assert web.calls == 0
    assert out["fallback"] is True and out["category"] == "papers"
    assert out["results"][0]["provider"] == "openalex"
    assert "monthly quota reached" in out["warnings"][0]
    assert "papers" in out["warnings"][0]


def test_manager_search_reports_quota_failure_plainly(monkeypatch):
    web = StubProvider("tavily", available=False,
                       reason="monthly quota reached (1000/1000)")
    papers = StubProvider("openalex", available=False, reason="down")
    _chains_with(monkeypatch, [web], {"papers": [papers], "code": []})
    out = search_via_manager("eskom", max_results=3)
    assert out["results"] == [] and out["count"] == 0
    assert "monthly quota reached" in out["error"]


def test_manager_search_does_not_fall_back_when_web_returned_nothing(monkeypatch):
    web = StubProvider("tavily", [])
    papers = StubProvider("openalex", [SearchHit("https://paper.example/p", "P", "paper",
                                               "openalex", 0)])
    _chains_with(monkeypatch, [web], {"papers": [papers]})
    out = search_via_manager("eskom", max_results=3)
    assert out["results"] == [] and "error" in out
    assert papers.calls == 0


def test_build_chains_covers_every_category(monkeypatch, ledger):
    for name in ("TAVILY_API_KEY", "EXA_API_KEY", "SERPER_API_KEY",
                 "GUARDIAN_API_KEY", "SERPEX_API_KEY", "SERPAPI_API_KEY", "BRAVE_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    chains = build_chains(ledger)
    assert set(chains) == {"web", "news", "papers", "code"}
    rows = provider_report(ledger)
    by_id = {row["provider"]: row for row in rows}
    assert by_id["openalex"]["available"] is True  # no key needed
    assert by_id["grep_app"]["available"] is True  # no key needed
    assert by_id["tavily"]["available"] is False
