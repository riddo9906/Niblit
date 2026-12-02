"""R22 Search workspace regression tests.

These cover the two defects found while wiring the Search workspace: a provider
answering a different question, and an empty lexical match hiding stored
passages. They are deterministic and use the real store schema.
"""

from __future__ import annotations

from pathlib import Path

from modules.internet.orchestrator import _relevant_hits
from modules.internet.plan import SearchHit
from modules.internet.store import InternetStore


def hit(url: str, title: str, snippet: str = "", provider: str = "test") -> SearchHit:
    return SearchHit(url=url, title=title, snippet=snippet, provider=provider, rank=0)


def test_unrelated_provider_hits_are_dropped():
    hits = [
        hit("https://sqlite.org/fts5.html", "SQLite FTS5 Extension", "Full-text search with BM25"),
        hit("https://example.com/gazebo", "Steel gazebo 3D model", "Outdoor steel shelter"),
    ]
    kept, dropped = _relevant_hits(hits, "SQLite FTS5 BM25 ranking documentation")
    assert [item.url for item in kept] == ["https://sqlite.org/fts5.html"]
    assert [item.url for item in dropped] == ["https://example.com/gazebo"]


def test_url_is_used_when_title_and_snippet_are_empty():
    kept, dropped = _relevant_hits([hit("https://sqlite.org/fts5.html", "", "")],
                                   "SQLite FTS5")
    assert len(kept) == 1 and dropped == []
    kept_none, dropped = _relevant_hits([hit("https://example.com/x", "", "")], "SQLite FTS5")
    assert kept_none == [] and len(dropped) == 1


def test_store_returns_stored_passages_in_document_order(tmp_path: Path):
    store = InternetStore(tmp_path / "internet.sqlite3")
    record = store.create_research(objective="order check",
                                   request={"objective": "order check"}, budget={})
    research_id = record["research_id"]
    source = store.add_source(research_id=research_id, url="https://example.com/a",
                              canonical_url="https://example.com/a", domain="example.com",
                              status="extracted")
    document = store.add_document(source_id=source["source_id"], mime="text/plain",
                                  parser="test", parser_version="1", title="A", language="en",
                                  text="first second third", warnings=[], retrieved_at=None)
    store.add_passages(document["document_id"], [{"text": "first passage"},
                                                 {"text": "second passage"}])
    rows = store.passages_for_documents([document["document_id"]], limit=10)
    assert [row["text"] for row in rows] == ["first passage", "second passage"]
    assert rows[0]["ordinal"] == 0 and rows[1]["ordinal"] == 1
    assert store.passages_for_documents([], limit=10) == []


def test_planner_queries_the_objective_verbatim_before_any_expansion():
    from modules.internet.plan import plan_queries
    plan = plan_queries("latest official documentation for Tauri v2 WebView capabilities",
                        max_queries=3)
    assert plan.queries[0].text == "latest official documentation for Tauri v2 WebView capabilities"
    assert plan.facets == []  # no domain facet is invented for a software question
    assert len(plan.queries) == 1


def test_planner_still_expands_a_domain_objective():
    from modules.internet.plan import plan_queries
    plan = plan_queries("Compare the thermal and corrosion properties of 304 stainless steel")
    assert plan.queries[0].facet == "open"
    assert {"thermal", "corrosion"}.issubset(set(plan.facets))
    assert all(entry.subject for entry in plan.queries)


def test_seed_provider_does_not_replace_shared_registry():
    """A seeded request must not mutate the orchestrator's provider list."""
    from modules.internet.orchestrator import ResearchOrchestrator

    orchestrator = ResearchOrchestrator(providers=[])
    before = orchestrator.providers
    orchestrator.submit(objective="a seeded objective", request={
        "objective": "a seeded objective", "seed_urls": ["https://example.com/seed"]})
    assert orchestrator.providers is before
    assert all(provider.provider_id != "seed_urls" for provider in orchestrator.providers)
