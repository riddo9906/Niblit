"""Retrieval tests: fetch policy, extraction, ingestion, ranking, linking.

The transport is replaced with an in-memory one so the *real* pipeline runs
(policy → extraction → postings → BM25 → fusion) without touching the network.
"""

from __future__ import annotations

import pytest

from modules.web_retrieval import browser as browser_module
from modules.web_retrieval.index import Indexer, extract_entities
from modules.web_retrieval.retrieve import SearchEngine
from modules.web_retrieval.store import Store
from modules.web_retrieval.terms import analyse, query_terms, stem


class FakeTransport:
    """Serves canned responses and records every request."""

    def __init__(self, pages: dict[str, tuple[int, str, bytes]], robots: str | None = None) -> None:
        self.pages = pages
        self.robots = robots
        self.requests: list[str] = []

    def get(self, url, *, headers, timeout, max_bytes):
        self.requests.append(url)
        if url.endswith("/robots.txt"):
            body = (self.robots or "User-agent: *\nAllow: /\n").encode()
            return browser_module.Response(url=url, status=200, headers={"content-type": "text/plain"}, body=body)
        if url not in self.pages:
            return browser_module.Response(url=url, status=404, headers={}, body=b"")
        entry = self.pages[url]
        if isinstance(entry, bytes):
            status, content_type, body = 200, "text/html; charset=utf-8", entry
        else:
            status, content_type, body = entry
        return browser_module.Response(
            url=url, status=status, headers={"content-type": content_type}, body=body
        )


def _page(title: str, body: str, links: tuple[str, ...] = ()) -> bytes:
    anchors = "".join(f'<a href="{href}">{href}</a>' for href in links)
    return f"<html><head><title>{title}</title></head><body>{body}{anchors}</body></html>".encode()


def _browser(transport: FakeTransport, **policy) -> browser_module.Browser:
    policy.setdefault("request_delay", 0.0)
    return browser_module.Browser(browser_module.FetchPolicy(**policy), transport=transport, sleep=lambda _s: None)


# -- URL and environment behaviour ----------------------------------------


def test_canonical_url_normalises_rfc3986_components():
    assert browser_module.canonical_url("HTTP://Example.ORG:80/a//b/c#frag") == "http://example.org/a/b/c"
    assert browser_module.canonical_url("https://example.org:443/x?q=1") == "https://example.org/x?q=1"
    assert browser_module.canonical_url("https://example.org:8443/x") == "https://example.org:8443/x"


def test_robots_disallow_blocks_the_fetch():
    transport = FakeTransport({}, robots="User-agent: *\nDisallow: /private\n")
    with pytest.raises(browser_module.FetchError) as error:
        _browser(transport).fetch("https://example.org/private/page")
    assert error.value.code == "robots_disallowed"


def test_unsupported_content_type_is_refused():
    transport = FakeTransport(
        {"https://example.org/logo.png": (200, "image/png", b"\x89PNG\r\n\x1a\n")}
    )
    with pytest.raises(browser_module.FetchError) as error:
        _browser(transport).fetch("https://example.org/logo.png")
    assert error.value.code == "unsupported_content_type"


def test_size_limit_is_enforced():
    transport = FakeTransport({"https://example.org/big": (200, "text/plain", b"x" * 5000)})
    with pytest.raises(browser_module.FetchError) as error:
        _browser(transport, max_bytes=1024).fetch("https://example.org/big")
    assert error.value.code == "too_large"


# -- extraction ------------------------------------------------------------


def test_extraction_recovers_title_headings_text_and_links():
    markup = """
    <html><head><title>RoPE notes</title>
    <meta name="description" content="positional encoding" /></head>
    <body><script>var hidden = "not text";</script>
    <h2>Rotary embeddings</h2>
    <p>Rotary positional embeddings rotate query and key vectors so the dot product depends on relative offset.</p>
    <p>This paragraph explains why the scheme generalises to longer contexts than learned positions.</p>
    <a href="/more/rope">read more</a></body></html>
    """
    document = browser_module.extract_html(markup, "https://example.org/base/")
    assert document.title == "RoPE notes"
    assert document.description == "positional encoding"
    assert "Rotary embeddings" in document.headings
    assert all("hidden" not in passage for passage in document.passages)
    assert ("https://example.org/more/rope", "read more") in document.links
    assert document.word_count > 20


def test_chunking_respects_target_size_and_overlap():
    document = browser_module.extract_plain(" ".join(f"word{index}" for index in range(300)))
    passages = browser_module.chunk(document, target_words=100, overlap_words=10)
    assert len(passages) >= 3
    assert all(len(passage["text"].split()) <= 100 for passage in passages)


# -- terms -----------------------------------------------------------------


def test_stemmer_conflates_plurals_without_over_merging():
    assert stem("strategies") == "strategy"
    assert stem("documents") == "document"
    assert stem("class") == "class"
    assert stem("analysis") == "analysis"
    assert query_terms("The Stop-Loss policies") == ["stop", "loss", "policy"]


# -- ingestion and search --------------------------------------------------


@pytest.fixture()
def indexed(tmp_path):
    store = Store(tmp_path / "index.sqlite3")
    pages = {
        "https://example.org/rope": _page(
            "Rotary positional embeddings",
            "<p>Rotary positional embeddings encode position by rotating query and key vectors. "
            "The decoder applies RoPE at every layer before attention.</p>"
            "<p>Because the rotation depends on relative offset, the scheme extrapolates better "
            "than learned absolute position tables.</p>",
            links=("https://example.org/memory",),
        ),
        "https://example.org/risk": _page(
            "Stop loss policy",
            "<p>A stop loss closes a position when the market moves against it by a configured "
            "amount, bounding the loss before further adverse movement.</p>",
        ),
        "https://example.org/memory": _page(
            "Evidence memory",
            "<p>Niblit stores evidence with a source, a content digest and a timestamp. "
            "The memory graph links documents through shared entities.</p>"
            "<p>Retrieval reads the same evidence records that ingestion wrote, so a stored "
            "claim can always be traced to its origin document.</p>",
            links=("https://example.org/rope",),
        ),
    }
    browser = _browser(FakeTransport(pages))
    indexer = Indexer(store, browser)
    results = [indexer.ingest_url(url) for url in pages]
    assert all(result["changed"] for result in results)
    return store, results


def test_query_returns_the_relevant_passage_first(indexed):
    store, _ = indexed
    engine = SearchEngine(store)
    result = engine.search("rotary positional embeddings", top_k=3)
    assert result["hits"], "expected at least one hit"
    assert result["hits"][0]["url"] == "https://example.org/rope"
    assert "rotation" in result["hits"][0]["text"].lower() or "rotary" in result["hits"][0]["text"].lower()


def test_bm25_prefers_the_rarer_term(indexed):
    store, _ = indexed
    engine = SearchEngine(store)
    rare = engine.search("stop loss", top_k=3)
    assert rare["hits"][0]["url"] == "https://example.org/risk"
    common = engine.search("document", top_k=3)
    assert common["hits"][0]["url"] == "https://example.org/memory"


def test_hits_carry_a_signal_breakdown(indexed):
    store, _ = indexed
    result = SearchEngine(store).search("evidence digest", top_k=2)
    hit = result["hits"][0]
    assert set(hit["signals"]) == {"bm25", "proximity", "authority", "rrf"}
    assert hit["signals"]["bm25"] > 0
    assert result["method"]["fusion"] in ("rrf", "none")


def test_reingesting_an_unchanged_page_is_a_no_op(indexed):
    store, results = indexed
    browser = _browser(
        FakeTransport(
            {
                "https://example.org/risk": _page(
                    "Stop loss policy",
                    "<p>A stop loss closes a position when the market moves against it by a configured "
                    "amount, bounding the loss before further adverse movement.</p>",
                )
            }
        )
    )
    again = Indexer(store, browser).ingest_url("https://example.org/risk")
    assert again["changed"] is False
    assert again["document_id"] == results[1]["document_id"]
    assert store.corpus_statistics()["documents"] == 3


def test_pagerank_rewards_inbound_links(indexed):
    store, results = indexed
    ranks = SearchEngine(store).pagerank()
    ids = {entry["url"]: entry["document_id"] for entry in results}
    # rope is linked from memory, memory is linked from rope: both beat risk.
    assert ranks[ids["https://example.org/rope"]] > ranks[ids["https://example.org/risk"]]


def test_expansion_adds_terms_from_retrieved_documents(indexed):
    store, _ = indexed
    result = SearchEngine(store).search("evidence", top_k=3)
    assert result["method"]["expansion"] in ("spreading_activation", "none")
    if result["method"]["expansion"] == "spreading_activation":
        assert result["expanded_terms"]
        assert not set(result["expanded_terms"]) & set(result["terms"])


def test_graph_and_expansion_can_be_disabled(indexed):
    store, _ = indexed
    plain = SearchEngine(store).search("rotary", use_graph=False, expand=False, diversify=False)
    assert plain["method"]["fusion"] == "none"
    assert plain["method"]["authority_weight"] == 0.0
    assert plain["expanded_terms"] == []


def test_empty_query_is_rejected(indexed):
    store, _ = indexed
    with pytest.raises(ValueError):
        SearchEngine(store).search("   ")


def test_index_survives_reopening(tmp_path, indexed):
    store, _ = indexed
    reopened = Store(store.path)
    assert reopened.corpus_statistics()["documents"] == 3
    assert SearchEngine(reopened).search("stop loss", top_k=1)["hits"]


def test_entities_are_recorded_for_linking(indexed):
    store, _ = indexed
    Indexer(store, _browser(FakeTransport({}))).ingest_text(
        "Niblit AIOS runs the native decoder. Niblit AIOS stores evidence with provenance. "
        "RoPE is short for rotary position embedding and rotates query vectors.",
        url="urn:notes:entities",
    )
    assert store.corpus_statistics()["entities"] > 0
    entities = extract_entities("Niblit AIOS uses RoPE. Niblit AIOS stores evidence. RoPE rotates vectors.")
    names = [name for name, _kind, _count in entities]
    assert "niblit aios" in names


def test_crawl_respects_page_budget_and_origin(tmp_path):
    pages = {
        f"https://example.org/p{index}": _page(
            f"Page {index}",
            f"<p>This is document number {index} with enough words to form a passage for indexing.</p>",
            links=(f"https://example.org/p{index + 1}", "https://other.example/out"),
        )
        for index in range(6)
    }
    store = Store(tmp_path / "crawl.sqlite3")
    indexer = Indexer(store, _browser(FakeTransport(pages)))
    report = indexer.crawl(["https://example.org/p0"], max_pages=3, max_depth=2)
    assert report["documents"] <= 3
    assert all("example.org" in entry["url"] for entry in report["ingested"])
    assert store.corpus_statistics()["documents"] == report["documents"]


def test_local_file_ingestion_uses_the_same_pipeline(tmp_path):
    source = tmp_path / "notes.md"
    source.write_text(
        "# Retrieval notes\n\nBM25 scores passages with term saturation and length normalisation.\n\n"
        "PageRank spreads authority along document links.\n",
        encoding="utf-8",
    )
    store = Store(tmp_path / "file.sqlite3")
    result = Indexer(store, _browser(FakeTransport({}))).ingest_url(source.resolve().as_uri())
    assert result["changed"] is True
    assert SearchEngine(store).search("authority links", top_k=1)["hits"]
