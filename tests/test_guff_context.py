"""GUFF context: typed provenance labels over the existing memory adapter."""

from __future__ import annotations

from modules.guff_context import CONTRACT, assemble, classify, refs


class _Store:
    def __init__(self, hits):
        self.hits = hits
        self.calls = []

    def query(self, query, **kwargs):
        self.calls.append((query, kwargs))
        return self.hits


def test_items_are_typed_and_carry_provenance():
    store = _Store([
        {"id": "m1", "score": 0.9, "payload": {"kind": "verified_fact", "doc_id": "f1",
                                               "text": "Core owns execution authority."}},
        {"id": "m2", "score": 0.7, "payload": {"kind": "chat_turn", "doc_id": "c1",
                                               "text": "The model suggested a retry."}},
        {"id": "m3", "score": 0.5, "payload": {"kind": "unknown-kind", "doc_id": "u1",
                                               "text": "Something unverified."}},
    ])
    context = assemble("Who owns execution?", store=store, top_k=3)
    assert context["contract"] == CONTRACT
    assert context["unavailable"] is None
    kinds = [item["kind"] for item in context["items"]]
    assert kinds == ["verified_fact", "model_suggestion", "unverified_assumption"]
    for item in context["items"]:
        assert len(item["provenance"]) == 16
        assert item["source"]["collection"] == "episodic_memory"
        assert item["source"]["doc_id"]
    assert store.calls[0][1]["top_k"] == 3


def test_missing_store_reports_unavailable_not_fabricated():
    def boom():
        raise ConnectionError("qdrant offline")

    import modules.guff_context as gc

    original = gc._default_store
    gc._default_store = boom
    try:
        context = assemble("anything")
    finally:
        gc._default_store = original
    assert context["items"] == []
    assert context["unavailable"] == "ConnectionError"
    assert any("memory unavailable" in p for p in context["problems"])


def test_empty_goal_returns_nothing():
    context = assemble("   ")
    assert context["items"] == []
    assert context["unavailable"] == "empty goal"


def test_unknown_kind_is_never_promoted():
    assert classify({"kind": "reasoning_transcript"}) == "unverified_assumption"
    assert classify({}) == "unverified_assumption"
    assert classify({"kind": "verified_fact"}) == "verified_fact"


def test_refs_are_compact_and_bounded():
    store = _Store([
        {"id": f"m{i}", "payload": {"kind": "verified_fact", "doc_id": f"d{i}",
                                    "text": "text " * 50}}
        for i in range(25)
    ])
    context = assemble("goal", store=store)
    compact = refs(context, limit=5)
    assert len(compact) == 5
    assert set(compact[0]) == {"kind", "provenance", "collection", "doc_id"}
    assert refs(None) == []
