"""R20 Internet Manager tests.

The end-to-end test runs the real pipeline (planning → acquisition → extraction →
claims → citation validation → persistence) against an injected provider and an
injected fetch result. Only the network boundary is replaced; storage,
extraction, ranking, evidence and citation logic are the production code.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from modules.governed_research import _url_allowed
from modules.internet.acquire import FetchedResource
from modules.internet.plan import (SearchHit, build_registry, plan_queries,
                                   reciprocal_rank_fusion, registry_status)
from modules.internet.orchestrator import ResearchOrchestrator
from modules.internet.store import InternetStore, canonical_url

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"

HTML = b"""<html lang="en"><head><title>Galvanised steel and 304 stainless</title></head>
<body><main>
<h1>Material comparison</h1>
<p>Galvanised mild steel has a zinc coating that provides barrier protection for outdoor
fabrication, while 304 stainless steel relies on a passive chromium oxide film.</p>
<p>The thermal conductivity of 304 stainless steel is 16 W/(m.K) at room temperature,
whereas galvanised mild steel is approximately 50 W/(m.K), so heat transfer differs
substantially between the two materials in welded assemblies.</p>
<p>For outdoor fabrication, galvanised mild steel is lower cost but its zinc coating is
consumed in aggressive chloride environments, which limits service life compared with
304 stainless steel in coastal conditions.</p>
<p>Corrosion resistance of 304 stainless steel is higher than galvanised mild steel in
most atmospheric exposures, although both are limited by chlorides and elevated temperature.</p>
</main></body></html>"""


class StaticProvider:
    provider_id = "test_static"
    requires_credentials = False

    def availability(self):
        return {"provider": self.provider_id, "available": True, "requires_credentials": False}

    def search(self, query, *, limit=5):
        return [SearchHit(url="https://example.org/materials", title="Material comparison",
                          snippet="galvanised mild steel 304 stainless", provider=self.provider_id,
                          rank=0, extra={"query": query})][:limit]


@pytest.fixture()
def store(tmp_path):
    return InternetStore(tmp_path / "internet.sqlite3")


def test_url_guard_blocks_private_and_non_http():
    assert _url_allowed("http://127.0.0.1:8799/control/models")[0] is False
    assert _url_allowed("http://169.254.169.254/latest/meta-data/")[0] is False
    assert _url_allowed("http://10.0.0.5/")[0] is False
    assert _url_allowed("file:///etc/passwd")[0] is False
    assert _url_allowed("https://[::1]/")[0] is False


def test_canonical_url_normalises_but_keeps_identity():
    assert canonical_url("HTTPS://Example.org:443/a/?b=2&a=1#frag") == "https://example.org/a?a=1&b=2"
    assert canonical_url("https://example.org/a/") == "https://example.org/a"
    assert canonical_url("https://example.org/A") != canonical_url("https://example.org/a")


def test_query_planning_decomposes_the_demo_objective():
    plan = plan_queries(
        "Research the physical, thermal and corrosion properties of galvanised mild steel "
        "and 304 stainless steel. Compare the materials for outdoor fabrication and explain "
        "the limitations of the comparison.", max_queries=10)
    subjects = " ".join(plan.subjects).lower()
    assert "galvanised mild steel" in subjects
    assert "304 stainless steel" in subjects
    assert {"thermal", "corrosion", "application", "limitations"}.issubset(set(plan.facets))
    assert 0 < len(plan.queries) <= 10
    assert len({q.text.lower() for q in plan.queries}) == len(plan.queries)
    assert plan.constraints  # the "for outdoor fabrication" clause is captured
    assert all(q.subject and q.rationale for q in plan.queries)


def test_registry_reports_unavailable_providers_without_pretending(monkeypatch):
    monkeypatch.delenv("SERPEX_API_KEY", raising=False)
    monkeypatch.delenv("SERPAPI_API_KEY", raising=False)
    statuses = {item["provider"]: item for item in registry_status(build_registry())}
    assert statuses["wikipedia"]["available"] is True
    assert statuses["internet_manager"]["available"] is False
    assert "SERPEX_API_KEY" in statuses["internet_manager"]["reason"]


def test_rrf_prefers_consensus_and_keeps_provenance():
    a = [SearchHit("https://x/1", "1", "", "p1", 0), SearchHit("https://x/2", "2", "", "p1", 1)]
    b = [SearchHit("https://x/2", "2", "", "p2", 0), SearchHit("https://x/3", "3", "", "p2", 1)]
    fused = reciprocal_rank_fusion([a, b])
    assert fused[0].url == "https://x/2"
    assert fused[0].extra["fused_rank"] == 0


def test_store_lexical_index_and_delete(store):
    research = store.create_research(objective="thermal conductivity of steel",
                                     request={"objective": "x"}, budget={})
    source = store.add_source(research_id=research["research_id"], url="https://e.org/a",
                              canonical_url="https://e.org/a", domain="e.org", status="extracted")
    document = store.add_document(source_id=source["source_id"], mime="text/html", parser="test",
                                  parser_version="1", title="t", language="en", text="body",
                                  warnings=[])
    store.add_passages(document["document_id"],
                       [{"text": "Austenitic stainless steel has low thermal conductivity."},
                        {"text": "Zinc coatings protect steel from corrosion outdoors."}])
    hits = store.search_passages("thermal conductivity", research_id=research["research_id"])
    assert hits and "thermal conductivity" in hits[0]["text"]
    assert store.search_passages("unrelatedterm") == []
    manifest = store.delete_research(research["research_id"])
    assert manifest["passages_unindexed"] == 2
    assert store.search_passages("thermal conductivity") == []


def _run_pipeline(store, monkeypatch):
    monkeypatch.setattr("modules.internet.orchestrator.fetch_resource",
                        lambda url, **kwargs: FetchedResource(
                            url=url, final_url=url, status=200, content_type="text/html",
                            body=HTML, sha256="a" * 64, fetched_at=1_700_000_000.0))
    orchestrator = ResearchOrchestrator(store=store, providers=[StaticProvider()])
    record = orchestrator.submit(
        objective="Research thermal and corrosion properties of galvanised mild steel and "
                  "304 stainless steel for outdoor fabrication.")
    return orchestrator, record


def test_pipeline_produces_validated_citations_and_valid_contract(store, monkeypatch):
    orchestrator, record = _run_pipeline(store, monkeypatch)
    result = orchestrator.run(record["research_id"])

    assert result["status"] == "completed", result.get("incomplete_stages")
    assert result["sources"][0]["sha256"] == "a" * 64
    assert result["documents"][0]["parser"] == "lxml.html"
    assert result["claims"], "expected extracted claims"
    supported = [claim for claim in result["claims"]
                 if claim["verification_status"] == "supported"]
    assert supported, "expected citation-validated claims"
    for claim in supported:
        for evidence in claim["evidence"]:
            assert evidence["quote"] in store.passage(evidence["passage_id"])["text"]
    assert all(citation["resolved"] for citation in result["citations"])
    assert result["synthesis"]["method"] == "extractive.evidence_only"
    assert result["retrieval_evaluation"]["status"] == "computed"

    schema = json.loads((CONTRACTS / "niblit.internet-research-1.schema.json").read_text())
    Draft202012Validator(schema).validate(result)

    # Persistence: a second orchestrator (fresh process view) returns the stored result.
    reread = ResearchOrchestrator(store=InternetStore(store.path), providers=[StaticProvider()])
    assert reread.result(record["research_id"])["research_id"] == record["research_id"]


def test_tampered_quote_is_reported_unresolved(store, monkeypatch):
    orchestrator, record = _run_pipeline(store, monkeypatch)
    result = orchestrator.run(record["research_id"])
    evidence = result["claims"][0]["evidence"][0]
    claim_id = result["claims"][0]["claim_id"]
    with store._connect() as connection:
        connection.execute("UPDATE evidence SET quote=? WHERE evidence_id=?",
                           ("A sentence that is not in the passage.", evidence["evidence_id"]))
    citation = orchestrator.validate_citation(record["research_id"], claim_id,
                                              evidence["evidence_id"])
    assert citation["resolved"] is False
    checks = {item["check"]: item["ok"] for item in citation["detail"]["checks"]}
    assert checks["quote_in_passage"] is False


def test_partial_result_names_failed_stage(store, monkeypatch):
    from modules.internet.acquire import AcquisitionError

    def refuse(url, **kwargs):
        raise AcquisitionError("blocked_destination", "host resolves to loopback")

    monkeypatch.setattr("modules.internet.orchestrator.fetch_resource", refuse)
    orchestrator = ResearchOrchestrator(store=store, providers=[StaticProvider()])
    record = orchestrator.submit(objective="Research thermal properties of 304 stainless steel.")
    result = orchestrator.run(record["research_id"])
    assert result["status"] == "partial"
    assert any(stage["stage"] == "retrieval" for stage in result["incomplete_stages"])
    assert result["sources"][0]["status"] == "failed:blocked_destination"
    assert result["claims"] == []
