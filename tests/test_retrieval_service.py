"""Integration tests for the unified retrieval surface.

These cover the reconciliation itself rather than the ranking algorithms
(``tests/test_web_retrieval.py`` covers those): that one service consults the
passage index and the fact store, that fusion preserves authority and
provenance, that a broken backend degrades instead of raising, and that chat,
``RAGPipeline`` and the tool registry all reach the same code path.

Run with::

    pytest tests/test_retrieval_service.py -v
"""

from __future__ import annotations

from typing import Any

import pytest

from modules.retrieval_service import (
    DEFAULT_SOURCES,
    RetrievalService,
    configured_sources,
    reset_retrieval_service,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class _FakePassages:
    """Minimal stand-in for ``web_retrieval.SearchEngine``."""

    def __init__(self, hits=None, *, fail=False):
        self.hits = hits or []
        self.fail = fail
        self.store = None

    def search(self, query, *, top_k=8, expand=True, diversify=True, use_graph=True):
        if self.fail:
            raise RuntimeError("index is corrupt")
        return {"hits": list(self.hits[:top_k])}


class _FakeGraph:
    """Minimal stand-in for ``graph_rag.GraphRAGPipeline``."""

    def __init__(self, tier1=(), tier2=(), prompt=""):
        self._tier1 = list(tier1)
        self._tier2 = list(tier2)
        self._prompt = prompt
        self.queries = 0

    def query(self, question, top_k=5):
        self.queries += 1
        return {
            "system_prompt": self._prompt,
            "context": "",
            "tier1_hits": list(self._tier1),
            "tier2_hits": list(self._tier2),
            "tier3_docs": [],
            "entities": [],
            "retrieval_stats": {
                "tier1": len(self._tier1),
                "tier2": len(self._tier2),
                "tier3": 0,
            },
        }

    def status(self):
        return {"tier1_count": len(self._tier1), "tier2_count": len(self._tier2), "tier3_available": False}


class _FakeVectors:
    def __init__(self, hits=None):
        self.hits = hits or []
        self.added: list[tuple[str, str]] = []

    def search(self, query, top_k=5):
        return list(self.hits[:top_k])

    def add(self, doc_id, text, topic=""):
        self.added.append((doc_id, text))
        return True


def _passage(text, url="urn:doc", score=0.5):
    return {"text": text, "url": url, "title": "Doc", "heading": "H", "score": score, "signals": {}}


def _service(**kwargs) -> RetrievalService:
    kwargs.setdefault("sources", ("passages", "facts"))
    kwargs.setdefault("passage_engine", _FakePassages())
    kwargs.setdefault("graph_pipeline", _FakeGraph())
    return RetrievalService(**kwargs)


# ---------------------------------------------------------------------------
# Source selection
# ---------------------------------------------------------------------------

class TestSourceSelection:
    def test_default_sources_are_fast_local_ones(self):
        assert DEFAULT_SOURCES == ("passages", "facts")

    def test_env_overrides_sources(self, monkeypatch):
        monkeypatch.setenv("NIBLIT_RETRIEVAL_SOURCES", "passages, graph ,bogus")
        assert configured_sources() == ("passages", "graph")

    def test_env_with_no_known_source_falls_back(self, monkeypatch):
        monkeypatch.setenv("NIBLIT_RETRIEVAL_SOURCES", "bogus")
        assert configured_sources() == DEFAULT_SOURCES

    def test_unknown_source_rejected(self):
        with pytest.raises(ValueError):
            RetrievalService(sources=("nonsense",))


# ---------------------------------------------------------------------------
# Fusion and authority
# ---------------------------------------------------------------------------

class TestFusion:
    def test_facts_precede_passages(self):
        service = _service(
            passage_engine=_FakePassages([_passage("rotary embeddings rotate keys")]),
            graph_pipeline=_FakeGraph(tier1=[("RoPE", "applies_to", "queries", "spec")]),
        )
        result = service.search("rotary")
        assert result["hits"], "expected hits"
        first = result["hits"][0]
        assert first["authoritative"] is True
        assert first["source"] == "facts"
        assert "RoPE applies to queries" in first["text"]

    def test_tier2_fact_ranks_below_tier1(self):
        service = _service(
            graph_pipeline=_FakeGraph(
                tier1=[("A", "is", "fact", "")],
                tier2=[("A", "avg", "1.5", "stats")],
            )
        )
        hits = service.search("A")["hits"]
        assert [hit["source"] for hit in hits] == ["facts", "facts"]
        assert hits[0]["score"] > hits[1]["score"]

    def test_priority_prompt_only_when_facts_match(self):
        with_fact = _service(graph_pipeline=_FakeGraph(tier1=[("A", "is", "B", "")], prompt="RULES"))
        assert with_fact.search("A")["priority_prompt"] == "RULES"
        without_fact = _service(graph_pipeline=_FakeGraph(prompt="RULES"))
        assert without_fact.search("A")["priority_prompt"] == ""

    def test_provenance_reports_each_source(self):
        service = _service(
            passage_engine=_FakePassages([_passage("one"), _passage("two")]),
            graph_pipeline=_FakeGraph(tier1=[("A", "is", "B", "")]),
        )
        result = service.search("q")
        assert result["provenance"]["passages"] == 2
        assert result["provenance"]["facts"] == 1
        assert result["method"]["fusion"] == "rrf"

    def test_duplicate_text_is_fused_not_repeated(self):
        shared = "identical passage text about retrieval"
        service = _service(
            sources=("passages", "vectors"),
            passage_engine=_FakePassages([_passage(shared)]),
            vector_store=_FakeVectors([{"id": "vec-1", "text": shared, "score": 0.9}]),
        )
        hits = service.search("retrieval")["hits"]
        matching = [h for h in hits if h["text"] == shared]
        assert len(matching) == 1
        assert set(matching[0]["sources"]) == {"passages", "vectors"}

    def test_scores_are_rank_based_not_scale_dependent(self):
        # A source with wildly larger raw scores must not dominate the fusion.
        service = _service(
            sources=("passages", "vectors"),
            passage_engine=_FakePassages([_passage("small score passage", score=0.01)]),
            vector_store=_FakeVectors([{"id": "v", "text": "huge score passage", "score": 10000.0}]),
        )
        hits = service.search("passage")["hits"]
        # Both are rank 1 in their own list, so both receive 1/(k+1).
        assert hits[0]["score"] == pytest.approx(hits[1]["score"])


# ---------------------------------------------------------------------------
# Degradation and validation
# ---------------------------------------------------------------------------

class TestDegradation:
    def test_broken_source_is_recorded_not_raised(self):
        service = _service(
            passage_engine=_FakePassages(fail=True),
            graph_pipeline=_FakeGraph(tier1=[("A", "is", "B", "")]),
        )
        result = service.search("q")
        assert "passages" in result["degraded"]
        assert result["hits"], "facts must still be returned"

    def test_missing_index_reports_clear_reason(self, tmp_path):
        service = RetrievalService(store_path=tmp_path / "absent.sqlite3", graph_pipeline=_FakeGraph())
        result = service.search("q")
        assert "passages" in result["degraded"]
        assert "not built" in result["degraded"]["passages"]

    def test_empty_query_rejected(self):
        with pytest.raises(ValueError):
            _service().search("   ")

    def test_top_k_bounds_enforced(self):
        with pytest.raises(ValueError):
            _service().search("q", top_k=0)


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

class TestRendering:
    def test_render_labels_sources(self):
        service = _service(graph_pipeline=_FakeGraph(tier1=[("A", "is", "B", "")]))
        block = service.render(service.search("A")["hits"])
        assert "[fact]" in block
        assert "A is B" in block

    def test_render_respects_char_cap(self):
        service = _service(
            passage_engine=_FakePassages([_passage(f"passage number {i} " + "word " * 60) for i in range(10)]),
            max_chars=400,
        )
        block = service.render(service.search("passage")["hits"])
        assert len(block) <= 400

    def test_empty_when_nothing_matched(self):
        assert _service().render([]) == ""


# ---------------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------------

class TestIngestion:
    def test_ingest_then_search_finds_document(self, tmp_path):
        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            sources=("passages", "facts"),
            graph_pipeline=_FakeGraph(),
        )
        report = service.ingest(
            "The stop-loss policy closes a position at two percent drawdown.",
            url="urn:notes:stoploss",
            title="Stoploss notes",
        )
        assert report["targets"]["passages"]["ok"] is True
        assert report["index"]["documents"] == 1

        hits = service.search("stop-loss drawdown")["hits"]
        assert hits, "ingested document must be retrievable"
        assert hits[0]["url"] == "urn:notes:stoploss"

    def test_ingest_reports_skipped_target_with_reason(self, tmp_path):
        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            sources=("passages", "facts"),
            graph_pipeline=_FakeGraph(),
        )
        report = service.ingest("text", url="urn:x:1")
        assert report["targets"]["facts"]["ok"] is False
        assert "add_fact" in report["targets"]["facts"]["reason"]

    def test_ingest_requires_text_and_url(self):
        with pytest.raises(ValueError):
            _service().ingest("", url="urn:x")
        with pytest.raises(ValueError):
            _service().ingest("text", url="")

    def test_vectors_target_written_when_enabled(self, tmp_path):
        vectors = _FakeVectors()
        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            sources=("passages", "vectors"),
            graph_pipeline=_FakeGraph(),
            vector_store=vectors,
        )
        report = service.ingest("vector mirrored text", url="urn:v:1")
        assert report["targets"]["vectors"]["ok"] is True
        assert vectors.added and vectors.added[0][0] == "urn:v:1"


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

class TestStatus:
    def test_status_reports_sources_and_index(self, tmp_path):
        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            graph_pipeline=_FakeGraph(),
        )
        service.ingest("indexed body", url="urn:s:1")
        status = service.status()
        assert status["sources"] == ["passages", "facts"]
        assert status["available"]["passages"] is True
        assert status["available"]["index"]["documents"] == 1

    def test_singleton_is_reset(self):
        from modules.retrieval_service import get_retrieval_service

        reset_retrieval_service()
        assert get_retrieval_service() is get_retrieval_service()
        reset_retrieval_service()


# ---------------------------------------------------------------------------
# RAGPipeline integration
# ---------------------------------------------------------------------------

class TestRAGPipelineIntegration:
    def _pipeline(self, service):
        from modules.rag_pipeline import RAGPipeline

        return RAGPipeline(retrieval=service)

    def test_federated_query_returns_context_and_stats(self):
        service = _service(
            passage_engine=_FakePassages([_passage("rotary embeddings explained")]),
            graph_pipeline=_FakeGraph(tier1=[("RoPE", "applies_to", "keys", "")]),
        )
        result = self._pipeline(service).query("rotary")
        assert result["sources"], "expected fused sources"
        assert result["retrieval_stats"]["retrieval"] == len(result["sources"])
        assert result["context"].startswith("Relevant context (RAG retrieval):")

    def test_priority_prompt_surfaces_for_callers(self):
        service = _service(graph_pipeline=_FakeGraph(tier1=[("A", "is", "B", "")], prompt="RULES"))
        assert self._pipeline(service).query("A")["priority_prompt"] == "RULES"

    def test_add_document_writes_to_shared_index(self, tmp_path):
        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            sources=("passages", "facts"),
            graph_pipeline=_FakeGraph(),
        )
        pipeline = self._pipeline(service)
        assert pipeline.add_document("urn:doc:1", "Diversification uses maximal marginal relevance.") is True
        assert service.search("maximal marginal relevance")["hits"]


# ---------------------------------------------------------------------------
# Chat integration
# ---------------------------------------------------------------------------

class TestChatIntegration:
    def test_passages_are_added_to_the_prompt(self, tmp_path):
        from unittest.mock import MagicMock

        from modules.chat_completions import ChatCompletions

        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            sources=("passages", "facts"),
            graph_pipeline=_FakeGraph(),
        )
        service.ingest("Hybrid retrieval fuses BM25 with dense vectors.", url="urn:doc:hybrid")

        graph = MagicMock()
        graph.query.return_value = {
            "system_prompt": "",
            "context": "",
            "tier1_hits": [],
            "tier2_hits": [],
            "tier3_docs": [],
            "entities": [],
            "retrieval_stats": {"tier1": 0, "tier2": 0, "tier3": 0},
        }
        memory = MagicMock()
        memory.load_messages.return_value = []
        provider = MagicMock()
        provider.ask.return_value = "answer"

        cc = ChatCompletions(
            llm_provider_manager=provider,
            llm_chat_memory=memory,
            graph_rag_pipeline=graph,
            retrieval=service,
        )
        captured: list[str] = []
        cc._call_llm = lambda prompt, system="": captured.append(prompt) or "answer"  # type: ignore[method-assign]

        result = cc.complete("How does hybrid retrieval work?", persist=False)
        assert captured, "LLM should have been called"
        assert "Retrieved passages" in captured[0]
        assert result.retrieval_stats.get("passages", 0) >= 1

    def test_no_retrieval_service_leaves_prompt_unchanged(self):
        from unittest.mock import MagicMock

        from modules.chat_completions import ChatCompletions

        graph = MagicMock()
        graph.query.return_value = {
            "system_prompt": "",
            "context": "",
            "tier1_hits": [],
            "tier2_hits": [],
            "tier3_docs": [],
            "entities": [],
            "retrieval_stats": {"tier1": 0, "tier2": 0, "tier3": 0},
        }
        memory = MagicMock()
        memory.load_messages.return_value = []
        provider = MagicMock()
        provider.ask.return_value = "answer"

        cc = ChatCompletions(
            llm_provider_manager=provider, llm_chat_memory=memory, graph_rag_pipeline=graph
        )
        captured: list[str] = []
        cc._call_llm = lambda prompt, system="": captured.append(prompt) or "answer"  # type: ignore[method-assign]

        result = cc.complete("plain question", persist=False)
        assert captured and "Retrieved passages" not in captured[0]
        assert result.retrieval_stats == {}


# ---------------------------------------------------------------------------
# Agent tool surface
# ---------------------------------------------------------------------------

class TestAgentTools:
    def test_tools_are_registered(self):
        from niblit_tools import get_registry

        registry = get_registry()
        assert "knowledge_search" in registry
        assert "knowledge_ingest" in registry
        schema = registry.get_schema("knowledge_search")
        assert schema is not None
        # Built-in tools use the OpenAI envelope; the registry also stores flat
        # definitions, so accept either shape.
        definition = schema.get("function", schema)
        assert definition["parameters"]["required"] == ["query"]

    def test_knowledge_search_formats_hits(self, monkeypatch):
        import modules.retrieval_service as retrieval_module
        from niblit_tools.builtin_tools import knowledge_search

        service = _service(
            passage_engine=_FakePassages([_passage("BM25 saturates term frequency", url="urn:doc:bm25")]),
            graph_pipeline=_FakeGraph(tier1=[("BM25", "uses", "k1", "")]),
        )
        monkeypatch.setattr(retrieval_module, "get_retrieval_service", lambda **kw: service)

        output = knowledge_search("bm25", max_results=3)
        assert "BM25 uses k1" in output
        assert "urn:doc:bm25" in output

    def test_knowledge_search_reports_unavailable(self, monkeypatch):
        import modules.retrieval_service as retrieval_module
        from niblit_tools.builtin_tools import knowledge_search

        def boom(**kwargs):
            raise RuntimeError("no index")

        monkeypatch.setattr(retrieval_module, "get_retrieval_service", boom)
        assert "retrieval unavailable" in knowledge_search("anything")

    def test_knowledge_ingest_reports_targets(self, monkeypatch, tmp_path):
        import modules.retrieval_service as retrieval_module
        from niblit_tools.builtin_tools import knowledge_ingest

        service = RetrievalService(
            store_path=tmp_path / "index.sqlite3",
            sources=("passages", "facts"),
            graph_pipeline=_FakeGraph(),
        )
        monkeypatch.setattr(retrieval_module, "get_retrieval_service", lambda **kw: service)

        output = knowledge_ingest("Some durable note about retrieval.", url="urn:note:1", title="Note")
        assert "Ingested urn:note:1" in output
        assert "passages: indexed" in output
