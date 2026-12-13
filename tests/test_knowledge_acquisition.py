"""Contract tests for Stage 1 knowledge acquisition. No live network."""

from __future__ import annotations

import json

import pytest

from modules.knowledge_acquisition import contracts, registry, retrieval, sparse
from modules.knowledge_acquisition.contracts import (APPROVED_PROVIDERS,
                                                     PROVENANCE_FIELDS,
                                                     KnowledgeRecord, build_record)
from modules.knowledge_acquisition.transport import Response


# ── fake transport ───────────────────────────────────────────────────────────
class FakeTransport:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []
        self.closed = False

    def get(self, url, *, params=None, headers=None):
        self.calls.append(url)
        query = url + "?" + "&".join(f"{key}={value}" for key, value in (params or {}).items())
        for fragment, value in self.routes.items():
            if fragment in query:
                if isinstance(value, Exception):
                    raise value
                if isinstance(value, Response):
                    return value
                return Response(status_code=200, url=url,
                                body=json.dumps(value).encode(), content_type="application/json")
        return Response(status_code=404, url=url, body=b"{}")

    def close(self):
        self.closed = True


def wiki_payload():
    return {
        "query": {"pages": {"7": {"pageid": 7, "title": "SQLite", "fullurl": "https://en.wikipedia.org/wiki/SQLite",
                                  "extract": "SQLite is a database engine. " * 20,
                                  "lastrevid": 99, "revisions": [{"revid": 99, "timestamp": "2026-01-02T00:00:00Z"}]}}}
    }


def wiki_routes():
    return {
        "list=search": {"query": {"search": [{"title": "SQLite"}]}},
        "action=query": wiki_payload(),
    }


# ── record contract ──────────────────────────────────────────────────────────
def test_record_keeps_every_provenance_field():
    record = build_record(provider="wikipedia", source_url="https://en.wikipedia.org/wiki/SQLite",
                          title="SQLite", text="SQLite is a database engine with a durable outbox.",
                          published_at="2026-01-02T00:00:00Z", document_id="7",
                          document_version="99", licence="CC BY-SA 4.0", confidence=0.6,
                          keywords=["sqlite", "outbox"], entities=["SQLite"])
    provenance = record.provenance()
    for field in PROVENANCE_FIELDS:
        assert field in provenance, field
    assert provenance["verification"] == "unverified"
    assert provenance["licence"] == "CC BY-SA 4.0"
    assert provenance["document_id"] == "7"
    assert provenance["document_version"] == "99"
    assert record.ingested_at and record.last_verified_at
    assert record.content_hash and record.citation == record.source_url


def test_imported_text_can_never_be_marked_verified():
    with pytest.raises(ValueError):
        KnowledgeRecord(provider="wikipedia", source_url="https://example.org/a", title="t",
                        text="x", published_at="", document_id="1", document_version="1",
                        licence="l", confidence=0.5, verification="verified")


def test_unapproved_provider_and_bad_url_are_rejected():
    with pytest.raises(ValueError):
        build_record(provider="random_site", source_url="https://example.org/a", title="t",
                     text="body", licence="l")
    with pytest.raises(ValueError):
        build_record(provider="wikipedia", source_url="ftp://example.org/a", title="t",
                     text="body", licence="l")


def test_missing_identifiers_are_derived_not_guessed():
    record = build_record(provider="arxiv", source_url="https://arxiv.org/abs/2401.00001",
                          title="t", text="bounded abstract", licence="arXiv")
    assert record.document_id.startswith("sha256:")
    assert record.document_version
    assert record.published_at == ""  # never invented


def test_chunks_keep_source_identity():
    record = build_record(provider="wikipedia", source_url="https://example.org/x",
                          title="t", text=("word " * 600), licence="CC BY-SA")
    chunks = record.chunks(max_chars=900)
    assert len(chunks) > 1
    assert all(text and location.startswith("https://example.org/x#chunk=")
               for text, location in chunks)


# ── adapters and registry ────────────────────────────────────────────────────
def test_wikipedia_adapter_returns_a_normalised_record():
    from modules.knowledge_acquisition.wikipedia import WikipediaAdapter
    records = WikipediaAdapter().acquire("SQLite", FakeTransport(wiki_routes()))
    assert len(records) == 1
    record = records[0]
    assert record.provider == "wikipedia"
    assert record.source_url == "https://en.wikipedia.org/wiki/SQLite"
    assert record.published_at.startswith("2026-01-02")
    assert record.verification == "unverified"


def test_registry_records_one_provider_failure_and_uses_the_rest(monkeypatch):
    from modules.knowledge_acquisition import wikipedia
    monkeypatch.setattr(wikipedia.WikipediaAdapter, "acquire", lambda self, topic, transport, limit=2: [])
    transport = FakeTransport({"api.github.com/search": RuntimeError("boom")})
    result = registry.acquire("durable SQLite outbox", providers=["wikipedia", "github"],
                              transport=transport)
    status = {entry["provider"]: entry for entry in result["providers"]}
    assert status["wikipedia"]["status"] == "empty"
    assert status["github"]["status"] == "failed"
    assert status["github"]["reason"] == "RuntimeError"
    assert any(error.startswith("github:") for error in result["errors"])
    assert result["records"] == []


def test_every_approved_provider_has_one_adapter():
    assert registry.approved_providers() == APPROVED_PROVIDERS
    assert len(APPROVED_PROVIDERS) == 7


def test_unapproved_provider_cannot_be_requested():
    with pytest.raises(ValueError):
        registry.acquire("durable SQLite outbox", providers=["bing"], transport=FakeTransport({}))


# ── sparse index ─────────────────────────────────────────────────────────────
def test_sparse_index_finds_exact_identifier(tmp_path):
    index = sparse.SparseKeywordIndex(tmp_path / "terms.sqlite3")
    index.index("a", namespace="desktop", principal="desktop_operator",
                text="outbox table uses request_id 3f2a9c11", keywords=["sqlite"])
    index.index("b", namespace="desktop", principal="desktop_operator",
                text="unrelated vector memory note")
    hits = index.search("3f2a9c11", namespace="desktop", principal="desktop_operator")
    assert list(hits) == ["a"]
    assert index.search("sqlite", namespace="other", principal="desktop_operator") == {}


# ── hybrid retrieval and rerank ──────────────────────────────────────────────
class FakeGateway:
    def __init__(self, path, hits):
        self.path = path
        self._hits = hits

    def retrieve(self, query, *, namespace, principal, limit=5):
        return {"results": self._hits[:limit], "issues": [], "mode": "hybrid"}

    def db(self):
        raise AssertionError("payload read should not be needed for these hits")


def hit(ident, content, provider, confidence=0.5):
    return {"id": ident, "content": content, "citation": f"https://example.org/{ident}",
            "confidence": confidence, "verification": "unverified",
            "provenance": {"provider": provider, "title": provider,
                           "source_url": f"https://example.org/{ident}"}}


def test_hybrid_retrieval_merges_words_and_meaning_and_cites(tmp_path):
    gateway = FakeGateway(tmp_path / "ledger.sqlite3", [
        hit("a", "SQLite uses a write-ahead log for durability.", "wikipedia"),
        hit("b", "A queue drains in order.", "crossref"),
    ])
    index = sparse.SparseKeywordIndex(gateway.path)
    index.index("a", namespace="desktop", principal="desktop_operator",
                text="SQLite write-ahead log durability", keywords=["sqlite"])
    index.index("b", namespace="desktop", principal="desktop_operator",
                text="queue drains in order")
    result = retrieval.KnowledgeRetriever(gateway, index=index).retrieve(
        "SQLite durability write-ahead log", namespace="desktop",
        principal="desktop_operator", limit=2)
    assert [passage["id"] for passage in result["passages"]] == ["a", "b"]
    first = result["passages"][0]
    assert first["citation"] == "https://example.org/a"
    assert first["verification"] == "unverified"
    assert first["provider"] == "wikipedia"
    assert first["dense_rank"] == 0 and first["sparse_rank"] == 0
    assert result["citations"] == ["https://example.org/a", "https://example.org/b"]


def test_retrieval_drops_records_from_unapproved_providers(tmp_path):
    gateway = FakeGateway(tmp_path / "ledger.sqlite3", [
        hit("a", "internal model synthesis", "local_brain"),
        hit("b", "SQLite durability note.", "arxiv"),
    ])
    index = sparse.SparseKeywordIndex(gateway.path)
    result = retrieval.KnowledgeRetriever(gateway, index=index).retrieve(
        "SQLite durability", namespace="desktop", principal="desktop_operator", limit=3)
    assert [passage["id"] for passage in result["passages"]] == ["b"]


# ── pipeline with a fake gateway (no Qdrant, no network) ─────────────────────
class FakeMemory:
    def __init__(self, path):
        self.path = path
        self.ingested = []

        class Config:
            model = "intfloat/multilingual-e5-small"
            revision = "614241f622f53c4eeff9890bdc4f31cfecc418b3"

        self.config = Config()

    def ingest(self, segments, *, source, namespace, principal, category, metadata):
        self.ingested.append({"source": source, "segments": segments,
                              "metadata": metadata, "namespace": namespace})
        return {"verified": True, "ids": [f"id-{len(self.ingested)}-{i}"
                                          for i in range(len(segments))]}

    def retrieve(self, query, *, namespace, principal, limit=5):
        return {"results": [], "issues": [], "mode": "hybrid"}


def test_store_keeps_provenance_and_uses_the_pinned_embedding(tmp_path):
    from modules.knowledge_acquisition.store import KnowledgeStore
    memory = FakeMemory(tmp_path / "ledger.sqlite3")
    record = build_record(provider="crossref", source_url="https://doi.org/10.1/x",
                          title="Durable queues", text="A durable queue keeps its source.",
                          published_at="2025-05-01", document_id="10.1/x",
                          document_version="v1", licence="CC BY 4.0",
                          keywords=["durable", "queue"], entities=["queue"])
    receipt = KnowledgeStore(memory).store([record], namespace="desktop",
                                           principal="desktop_operator")
    assert receipt["stored"] == 1
    assert receipt["embedding_model"] == "intfloat/multilingual-e5-small"
    stored = receipt["records"][0]
    assert stored["provenance"]["provider"] == "crossref"
    assert stored["provenance"]["document_version"] == "v1"
    assert stored["provenance"]["licence"] == "CC BY 4.0"
    assert stored["provenance"]["verification"] == "unverified"
    sent = memory.ingested[0]
    assert sent["metadata"]["provenance"]["provider"] == "crossref"
    assert sent["metadata"]["provenance"]["truth_verified"] is False
    assert sent["metadata"]["confidence"] == 0.5
