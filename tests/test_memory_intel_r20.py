"""R20 Memory Intelligence tests: units, idempotence, versioning, deletion."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from modules.memory_intel.engine import (MemoryEngine, MemoryValidationError,
                                         normalise_quantity)
from modules.memory_intel.store import MemoryStore

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"


def research_document(*, value: float, unit: str = "W/(m.K)", condition: str = "at 20 °C",
                      research_id: str = "research-aaaaaaaaaaaaaaaa") -> dict:
    claim_text = (f"The thermal conductivity of 304 stainless steel is {value:g} {unit} "
                  f"{condition}, measured on an annealed sample.")
    return {
        "contract": "niblit.internet-research/1",
        "research_id": research_id,
        "status": "completed",
        "request": {"objective": "thermal properties of 304 stainless steel",
                    "subjects": ["304 stainless steel"]},
        "claims": [{
            "claim_id": "claim-bbbbbbbbbbbbbbbb",
            "text": claim_text,
            "claim_type": "quantitative",
            "verification_status": "supported",
            "evidence": [{
                "evidence_id": "evidence-cccccccccccccccc",
                "source_id": "source-dddddddddddddddd",
                "document_id": "document-eeeeeeeeeeeeeeee",
                "passage_id": "passage-ffffffffffffffff",
                "relationship": "supports",
                "quote": claim_text,
                "content_sha256": "0" * 64,
            }],
        }],
        "provenance": {"request_id": research_id, "trace_id": "trace-test", "contract":
                       "niblit.internet-research/1"},
    }


@pytest.fixture()
def engine(tmp_path):
    return MemoryEngine(MemoryStore(tmp_path / "memory.sqlite3"))


def test_units_are_normalised_or_refused():
    value, unit, dimension = normalise_quantity(16.0, "W/mK")
    assert (value, unit, dimension) == (16.0, "W/(m.K)", "thermal_conductivity")
    value, unit, _ = normalise_quantity(500.0, "um")
    assert (value, unit) == (0.5, "mm")
    with pytest.raises(MemoryValidationError) as exc:
        normalise_quantity(3.0, "furlongs")
    assert exc.value.code == "unknown_unit"


def test_source_supported_memory_requires_evidence(engine):
    with pytest.raises(MemoryValidationError) as exc:
        engine.create(memory_type="semantic", subject={"name": "304 stainless steel"},
                      predicate="has_thermal_property",
                      object_value={"property": "thermal_conductivity", "value": 16.0,
                                    "unit": "W/(m.K)"})
    assert exc.value.code == "evidence_required"


def test_working_memory_requires_an_expiry(engine):
    with pytest.raises(MemoryValidationError) as exc:
        engine.create(memory_type="working", subject={"name": "research task 7"},
                      predicate="has_state", object_value={"text": "in progress"},
                      epistemic={"classification": "system_observed"})
    assert exc.value.code == "lifecycle_time_required"


def test_ingestion_is_idempotent(engine):
    research = research_document(value=16.0)
    first = engine.ingest_research(research)
    assert first["created"] == 1, first
    second = engine.ingest_research(research)
    assert second["created"] == 0
    assert second["duplicates"] == 1
    with engine.store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) AS n FROM records").fetchone()["n"] == 1


def test_contradiction_creates_new_version_and_preserves_history(engine):
    first = engine.ingest_research(research_document(value=16.0,
                                                     research_id="research-1111111111111111"))
    memory_id = first["records"][0]["memory_id"]
    second = engine.ingest_research(research_document(value=18.0,
                                                      research_id="research-2222222222222222"))
    assert second["superseded"] == 1, second["outcomes"]
    history = engine.store.history(memory_id)
    assert [record["version"] for record in history] == [1, 2]
    assert history[0]["object"]["value"] == 16.0
    assert history[0]["lifecycle"]["status"] == "superseded"
    assert history[1]["object"]["value"] == 18.0
    assert history[1]["lifecycle"]["supersedes"] == 1
    assert history[0]["evidence"] and history[1]["evidence"]
    relations = engine.store.relations(memory_id)
    assert any(relation["relation"] == "supersedes" for relation in relations)


def test_condition_specific_values_coexist_and_contradict(engine):
    engine.ingest_research(research_document(value=16.0, condition="at 20 °C",
                                             research_id="research-3333333333333333"))
    engine.ingest_research(research_document(value=18.0, condition="at 400 °C",
                                             research_id="research-4444444444444444"))
    records = [engine.store.get(row["memory_id"]) for row in
               engine.store._connect().execute("SELECT memory_id FROM current").fetchall()]
    assert len(records) == 2
    assert {round(record["object"]["value"]) for record in records} == {16, 18}
    assert all(record["object"].get("condition") for record in records)


def test_retrieval_filters_and_reports_superseded_as_excluded(engine):
    engine.ingest_research(research_document(value=16.0,
                                             research_id="research-5555555555555555"))
    engine.ingest_research(research_document(value=18.0,
                                             research_id="research-6666666666666666"))
    active = engine.retrieve("thermal conductivity 304 stainless steel")
    assert active["count"] == 1
    assert active["results"][0]["object"]["value"] == 18.0
    assert any(item["reason"] == "lifecycle_superseded" for item in active["excluded"])
    historical = engine.retrieve("thermal conductivity", filters={"lifecycle_status": ["superseded"]})
    assert historical["count"] == 1
    assert historical["results"][0]["object"]["value"] == 16.0
    filtered = engine.retrieve("thermal conductivity", filters={"memory_types": ["episodic"]})
    assert filtered["count"] == 0


def test_record_matches_draft_2020_12_schema(engine):
    engine.ingest_research(research_document(value=16.0))
    record = engine.retrieve("thermal conductivity")["results"][0]
    schema = json.loads((CONTRACTS / "niblit.memory-record-1.schema.json").read_text())
    Draft202012Validator(schema).validate(record)


def test_deletion_purges_records_links_and_index(engine):
    created = engine.ingest_research(research_document(value=16.0))
    memory_id = created["records"][0]["memory_id"]
    manifest = engine.store.purge(memory_id)
    assert manifest["versions_removed"] == 1
    assert manifest["evidence_links_removed"] >= 1
    assert engine.store.get(memory_id) is None
    assert engine.store.search("thermal conductivity") == []
    with engine.store._connect() as connection:
        assert connection.execute("SELECT COUNT(*) AS n FROM memory_evidence").fetchone()["n"] == 0
        assert connection.execute("SELECT COUNT(*) AS n FROM records").fetchone()["n"] == 0


def test_prospective_memory_is_queryable_but_not_scheduled_here(engine):
    engine.create(memory_type="prospective", subject={"name": "inspect zinc coating"},
                  predicate="scheduled_for", object_value={"text": "review coating mass"},
                  validity={"due_at": 1.0},
                  epistemic={"classification": "system_observed"})
    due = engine.store.due(before=2.0)
    assert len(due) == 1
    assert due[0]["memory_type"] == "prospective"
    assert engine.capabilities()["scheduler"]["owned_by"] == "core.existing_scheduler"
