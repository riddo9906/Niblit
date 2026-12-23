import json

import pytest

from modules.memory_laboratory.gateway import MemoryGateway
from modules.memory_laboratory.setup import Config


class Backend:
    def __init__(self):
        self.points = {}
        self.embedder = self
        self.offline = False

    def embed(self, text, **kwargs):
        return [0.5, 0.4, 0.3]

    def close(self):
        pass

    def request(self, method, path, **kwargs):
        if self.offline:
            raise ConnectionError("offline")
        body = kwargs.get("json", {})
        if method == "PUT":
            self.points.update({p["id"]: p for p in body["points"]})
            return True
        if path.endswith("/points"):
            return [self.points[key] for key in body["ids"]]
        if "/payload" in path:
            for key in body["points"]:
                self.points[key]["payload"].update(body["payload"])
            return True
        if "/delete" in path:
            for key in body["points"]:
                self.points.pop(key, None)
            return True
        return {"points": list(self.points.values())}


def gateway(tmp_path, backend, allow=True, revision=None):
    config = Config(url="http://127.0.0.1:6333", **({"revision": revision} if revision else {}))
    return MemoryGateway(config, tmp_path / "ledger.sqlite3", setup=backend,
                         authorize=lambda *args: allow)


def ingest(g, text="The Aurora test code is amber-72.", scope="test", actor="operator"):
    return g.ingest([(text, "fixture.txt:1")], source="fixture.txt",
                    namespace=scope, principal=actor)


def recall(g, scope="test", actor="operator"):
    return g.retrieve("Aurora amber", namespace=scope, principal=actor)


def test_restart_and_idempotence(tmp_path):
    backend = Backend()
    g = gateway(tmp_path, backend)
    first = ingest(g)
    assert first == ingest(g)
    assert len(backend.points) == 1
    reopened = gateway(tmp_path, backend)
    assert recall(reopened)["results"][0]["citation"] == "fixture.txt:1"
    with reopened.db() as db:
        assert db.execute("SELECT count(*) FROM records").fetchone()[0] == 1
        assert db.execute("SELECT count(*) FROM audit").fetchone()[0] >= 2


def test_namespace_and_principal_isolation_even_if_backend_ignores_filter(tmp_path):
    g = gateway(tmp_path, Backend())
    ingest(g)
    assert not recall(g, scope="other")["results"]
    assert not recall(g, actor="stranger")["results"]


def test_governance_denies_read_and_write(tmp_path):
    g = gateway(tmp_path, Backend(), allow=False)
    with pytest.raises(PermissionError):
        ingest(g)
    with pytest.raises(PermissionError):
        recall(g)


def test_outage_preserves_evidence_and_reports_lexical_degradation(tmp_path):
    backend = Backend()
    g = gateway(tmp_path, backend)
    ingest(g)
    backend.offline = True
    result = recall(g)
    assert result["results"] and result["mode"] == "lexical_degraded"
    with pytest.raises(ConnectionError):
        ingest(g, "A new Aurora source version.")
    assert "amber-72" in recall(g)["results"][0]["content"]
    with g.db() as db:
        assert db.execute("SELECT count(*) FROM records WHERE projection='pending'").fetchone()[0] == 1


def test_correction_and_deletion_keep_original_evidence(tmp_path):
    backend = Backend()
    g = gateway(tmp_path, backend)
    ingest(g)
    ingest(g, "Correction: Aurora test code is amber-73.")
    assert any(p["payload"]["lifecycle"] == "superseded" for p in backend.points.values())
    assert len(recall(g)["results"]) == 1
    assert "amber-73" in recall(g)["results"][0]["content"]
    g.delete_source("fixture.txt", namespace="test", principal="operator")
    assert not recall(g)["results"]
    assert not backend.points
    with g.db() as db:
        rows = db.execute("SELECT payload FROM records").fetchall()
        assert len(rows) == 2
        assert all(json.loads(r[0])["lifecycle"] == "deleted" for r in rows)


def test_delete_during_outage_revokes_retrieval_immediately(tmp_path):
    backend = Backend()
    g = gateway(tmp_path, backend)
    ingest(g)
    backend.offline = True
    with pytest.raises(ConnectionError):
        g.delete_source("fixture.txt", namespace="test", principal="operator")
    assert not recall(g)["results"]


def test_same_dimension_model_change_needs_migration(tmp_path):
    backend = Backend()
    ingest(gateway(tmp_path, backend))
    changed = gateway(tmp_path, backend, revision="b" * 40)
    result = recall(changed)
    assert "embedding_migration_required" in result["issues"]
    assert result["results"]  # only authoritative lexical fallback


def test_credentials_never_ingested(tmp_path):
    backend = Backend()
    with pytest.raises(PermissionError):
        ingest(gateway(tmp_path, backend), "secret hf_" + "A" * 32)
    assert not backend.points


def test_partial_readback_is_not_success(tmp_path):
    backend = Backend()
    original = backend.request
    backend.request = lambda method, path, **kwargs: ([] if method == "POST" and path.endswith("/points")
                                                       else original(method, path, **kwargs))
    g = gateway(tmp_path, backend)
    with pytest.raises(ValueError):
        ingest(g)
    assert not recall(g)["results"]


def test_hybrid_quality_prefers_lexical_evidence_over_dense_distractor(tmp_path):
    g = gateway(tmp_path, Backend())
    g.ingest([("Weather forecasts predict rain tomorrow.", "weather.txt:1")],
             source="weather.txt", namespace="test", principal="operator")
    # Fake dense backend orders the distractor first; lexical fusion must
    # recover the exact relevant evidence rather than simply keep that order.
    g.ingest([("Aurora calibration code is amber-72.", "calibration.txt:1")],
             source="calibration.txt", namespace="test", principal="operator")
    result = g.retrieve("Aurora calibration", namespace="test", principal="operator")
    assert result["mode"] == "hybrid"
    assert result["results"][0]["citation"] == "calibration.txt:1"


def test_duplicate_sources_do_not_fill_retrieval_budget(tmp_path):
    g = gateway(tmp_path, Backend())
    for source in ["first.txt", "second.txt"]:
        g.ingest([("Aurora calibration amber-72.", source + ":1")], source=source,
                 namespace="test", principal="operator")
    assert len(recall(g)["results"]) == 1


def test_retrieval_reports_bounded_candidate_work(tmp_path):
    g = gateway(tmp_path, Backend())
    ingest(g)
    result = recall(g)
    timings = result["timings_ms"]
    assert timings["ledger_scan_and_decode_ms"] >= 0
    assert timings["candidate_record_fetch_and_decode_ms"] >= 0
    assert timings["lexical_and_exact_match_ms"] >= 0
    assert timings["dense_embedding_ms"] >= 0
    assert timings["qdrant_query_ms"] >= 0
    assert result["stats"]["candidate_pool_limit"] == 80
    assert result["stats"]["candidate_rows_fetched"] <= result["stats"]["candidate_pool_limit"]
    assert result["results"]


def test_common_token_query_does_not_return_unrelated_counting_records(tmp_path):
    g = gateway(tmp_path, Backend())
    for index in range(3):
        g.ingest([(
            f"Summary {index}: the live cognition layer brief on counting numbers. "
            "Live recordings and counting worksheets cover natural numbers.",
            f"feed-{index}.txt:1",
        )], source=f"feed-{index}.txt", namespace="test", principal="operator")
    result = g.retrieve("live order caps", namespace="test", principal="operator")
    assert result["results"] == []

    g.ingest([("Live order caps are 100 units per symbol.", "risk.txt:1")],
             source="risk.txt", namespace="test", principal="operator")
    relevant = g.retrieve("live order caps", namespace="test", principal="operator")
    assert [item["citation"] for item in relevant["results"]] == ["risk.txt:1"]
    assert all("counting numbers" not in item["content"] for item in relevant["results"])


def test_metatrader_port_query_keeps_the_matching_record(tmp_path):
    g = gateway(tmp_path, Backend())
    g.ingest([("MetaTrader port 443 demo account configuration for Exness.", "mt5.txt:1")],
             source="mt5.txt", namespace="test", principal="operator")
    g.ingest([("Unrelated report about counting numbers.", "other.txt:1")],
             source="other.txt", namespace="test", principal="operator")
    result = g.retrieve("MetaTrader port", namespace="test", principal="operator")
    assert [item["citation"] for item in result["results"]] == ["mt5.txt:1"]


def test_exact_identifier_retrieval_preserves_split_chunk_anchor(tmp_path):
    g = gateway(tmp_path, Backend())
    identifier = "12345678-1234-1234-1234-123456789abc"
    content = "Record ID: " + identifier + " is attached to this evidence."
    split_at = len("Record ID: ") + 17
    g.ingest([
        (content[:split_at], "fixture.txt#offset=0"),
        (content[split_at:], f"fixture.txt#offset={split_at}"),
    ], source="fixture.txt", namespace="test", principal="operator")
    result = g.retrieve(identifier, namespace="test", principal="operator")
    assert result["results"]
    assert all(item["matched_identifiers"] == [identifier] for item in result["results"])
    assert {item["citation"] for item in result["results"]} == {
        "fixture.txt#offset=0", f"fixture.txt#offset={split_at}"
    }


def test_ledger_waits_up_to_sixty_seconds_for_a_busy_writer(tmp_path):
    # A boot-time WAL checkpoint can hold the ledger write lock for more than
    # the old 15 s wait. A chat-turn write must wait long enough to finish so
    # the turn's memory record is not lost.
    g = gateway(tmp_path, Backend())
    with g.db() as db:
        assert db.execute("PRAGMA busy_timeout").fetchone()[0] == 60000
