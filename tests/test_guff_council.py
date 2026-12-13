"""Tests for unified GUFF Council, Native Code Review, Vision, Routing & Telemetry."""

from __future__ import annotations

import json
import struct

from core.event_bus import EventBus
from core.orchestrator import Orchestrator
from core.task_queue import TaskQueue
from modules.evaluation_engine import EvaluationEngine
from modules.guff_council import CouncilCoordinator, GuffCodeReviewer
from modules.model_orchestrator import ModelOrchestrator
from modules.multimodal_intelligence import MultimodalIntelligence
from modules.niblit_tool_executor import NiblitToolExecutor


def _make_1x1_png() -> bytes:
    # Minimal valid PNG header + IHDR chunk (1x1)
    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + ihdr + b"\x00\x00\x00\x00"


def test_guff_code_review_approves_clean_verified_code():
    reviewer = GuffCodeReviewer()
    report = reviewer.review(
        target=".",
        code_snippets={"sample.py": '"""Clean."""\n\ndef add(a: int, b: int) -> int:\n    return a + b\n'},
        verification_result={"passed": True, "summary": "2/2 passed"},
    )
    assert report.approved is True
    assert report.risk_level == "low"
    assert report.score >= 95


def test_guff_code_review_blocks_failed_verification_and_flags_bare_except():
    reviewer = GuffCodeReviewer()
    report = reviewer.review(
        target=".",
        code_snippets={"bad.py": "def f():\n    return eval('1+1')\n"},
        diff_text="+except:\n+    pass\n",
        verification_result={"passed": False, "error": "1 test failed"},
    )
    assert report.approved is False
    assert any(c.severity == "blocker" for c in report.challenges)
    assert any(f.rule == "no-eval" or "eval" in f.message.lower() for f in report.findings)


def test_council_coordinator_and_orchestrator_shared_state():
    bus = EventBus()
    orch = Orchestrator(bus, TaskQueue())
    session = orch.run_guff_council(
        "Review and verify GUFF integration",
        repo_roots=["D:\\NiblitAIOS\\repositories\\Niblit"],
        code_snippets={"ok.py": '"""Doc."""\n\ndef ok() -> bool:\n    return True\n'},
        visual_inputs=[{"frame_bytes": _make_1x1_png(), "monitor": 0}],
        verification_result={"passed": True},
    )
    assert session.verdict == "approved"
    assert session.consensus is True
    roles = [c.role for c in session.contributions]
    assert {"planner", "vision", "analyst", "developer", "reviewer", "council"} <= set(roles)
    assert len(session.visual_evidence) == 1
    assert session.visual_evidence[0]["metadata"]["width"] == 1
    assert orch.get_guff_session(session.session_id) is session


def test_niblit_tool_executor_dispatches_guff_tools():
    executor = NiblitToolExecutor()
    calls = [
        {
            "function": {
                "name": "guff_code_review",
                "arguments": json.dumps({"target": ".", "verification_result": {"passed": True}}),
            }
        },
        {
            "function": {
                "name": "guff_council_run",
                "arguments": json.dumps({"goal": "Check readiness", "verification_result": {"passed": True}}),
            }
        },
    ]
    results = executor.execute_tool_calls(calls)
    assert len(results) == 2
    assert results[0]["result"]["approved"] is True
    assert results[1]["result"]["verdict"] == "approved"


def test_model_orchestrator_select_for_guff_role():
    orch = ModelOrchestrator()
    for role in ("developer", "reasoner", "analyst", "planner", "vision", "reviewer", "council"):
        sel = orch.select_for_guff_role(role)
        assert sel.model_id


def test_multimodal_image_and_evaluation_specialist_metrics():
    mm = MultimodalIntelligence()
    res = mm.process(_make_1x1_png())
    assert res.modality == "image"
    assert res.metadata["format"] == "png"
    assert res.metadata["width"] == 1
    assert res.metadata["height"] == 1

    ev = EvaluationEngine()
    ev.record_specialist_outcome("reviewer", True, defects_caught=2, latency_ms=12.5)
    ev.record_specialist_outcome("reviewer", False, defects_caught=1, latency_ms=7.5, overridden=True)
    metrics = ev.get_specialist_metrics()["reviewer"]
    assert metrics["calls"] == 2
    assert metrics["pass_rate"] == 0.5
    assert metrics["defects_caught"] == 3
    assert metrics["override_rate"] == 0.5
    assert "specialists" in ev.status()


def test_council_live_llm_caller_preserves_reasoner_blocker_dissent():
    called_roles = []

    def fake_caller(role, model_id, messages, max_tokens):
        called_roles.append((role, model_id))
        if role == "reasoner":
            return "BLOCKER: Missing error boundary on external call."
        return f"{role} synthesis ok"

    coord = CouncilCoordinator()
    session = coord.run_council(
        "Audit new endpoint",
        verification_result={"passed": True},
        llm_caller=fake_caller,
    )
    assert [r for r, _ in called_roles] == ["analyst", "reasoner", "council"]
    assert session.verdict == "blocked"
    assert session.consensus is False
    assert any("Missing error boundary" in d for d in session.dissent)


def test_server_guff_endpoints():
    from fastapi.testclient import TestClient
    import server

    client = TestClient(server.app)
    rev = client.post("/api/guff/review", json={
        "target": ".",
        "code_snippets": {"ok.py": '"""Doc."""\n\ndef ok() -> int:\n    return 1\n'},
        "verification_result": {"passed": True},
    })
    assert rev.status_code == 200
    assert rev.json()["approved"] is True

    council = client.post("/api/guff/council", json={
        "goal": "Verify GUFF API",
        "verification_result": {"passed": True},
    })
    assert council.status_code == 200
    assert council.json()["verdict"] == "approved"

    metrics = client.get("/api/guff/metrics")
    assert metrics.status_code == 200
    assert "roles" in metrics.json()
    assert "registry" in metrics.json()
    assert "specialists" in metrics.json()


def test_council_vision_live_llm_caller_receives_image_url():
    seen = []

    def fake_caller(role, model_id, messages, max_tokens):
        seen.append((role, messages))
        if role == "vision":
            return "Screenshot shows 1x1 PNG test frame."
        return f"{role} ok"

    coord = CouncilCoordinator()
    session = coord.run_council(
        "Inspect UI frame",
        visual_inputs=[_make_1x1_png()],
        verification_result={"passed": True},
        llm_caller=fake_caller,
    )
    assert [r for r, _ in seen] == ["vision", "analyst", "reasoner", "council"]
    vision_user_msg = seen[0][1][1]["content"]
    assert isinstance(vision_user_msg, list)
    assert any(part.get("type") == "image_url" for part in vision_user_msg)
    assert session.visual_evidence[0]["vision_note"] == "Screenshot shows 1x1 PNG test frame."


def test_guff_mcp_gateway_and_core_governed_registration():
    from modules.core_tool_runtime import GOVERNED_COMMAND_METADATA
    from modules.guff_council import register_guff_capabilities
    from modules.mcp_servers import niblit_gateway_server

    assert GOVERNED_COMMAND_METADATA["guff_code_review"]["side_effect_level"] == "read_only"
    assert GOVERNED_COMMAND_METADATA["guff_council_run"]["side_effect_level"] == "read_only"

    registered = {}

    class DummyLoop:
        def register_capability(self, name, fn, schema):
            registered[name] = (fn, schema)

    names = register_guff_capabilities(DummyLoop())
    assert names == ["guff_code_review", "guff_council_run"]
    assert set(registered) == {"guff_code_review", "guff_council_run"}

    server = niblit_gateway_server.build_server(
        require_http_auth=False,
        include_desktop_tools=True,
        client_profile_id="freebuff.engineering_operator",
    )
    published = set(niblit_gateway_server.tool_names(server))
    assert "guff_code_review" in published
    assert "guff_council_run" in published


def test_code_review_ci_failure_blocks_and_missing_ci_warns():
    clean = {"sample.py": '"""Clean."""\n\ndef add(a: int, b: int) -> int:\n    return a + b\n'}
    reviewer = GuffCodeReviewer()

    blocked = reviewer.review(
        target=".",
        code_snippets=clean,
        verification_result={"passed": True},
        github_evidence={"pr": 7, "ci_status": "failure"},
    )
    assert blocked.approved is False
    assert any(c.challenger == "ci" and c.severity == "blocker" for c in blocked.challenges)
    assert blocked.evidence["pr"] == 7

    warned = reviewer.review(
        target=".",
        code_snippets=clean,
        verification_result={"passed": True},
        github_evidence={"pr": 7},
    )
    assert warned.approved is True
    assert any("No CI result" in c.claim for c in warned.challenges)


def test_self_reported_verification_cannot_approve_findings():
    """The author's own passed flag cannot turn a finding into an approval."""
    report = GuffCodeReviewer().review(
        target=".",
        code_snippets={"broken.py": "def f(:\n    return 1\n"},
        verification_result={"passed": True, "self_reported": True},
    )
    assert any("self-reported" in c.claim for c in report.challenges)
    assert any(f.severity == "error" for f in report.findings)
    assert report.approved is False


def test_council_records_context_refs_without_writing_memory():
    coordinator = CouncilCoordinator()
    refs = [{
        "kind": "verified_fact",
        "provenance": "abc123",
        "collection": "episodic_memory",
        "doc_id": "d1",
    }]
    session = coordinator.run_council(
        "Use project facts", verification_result={"passed": True}, context_refs=refs
    )
    recorded = [item for item in session.evidence if item.get("type") == "context_refs"]
    assert recorded and recorded[0]["items"][0]["provenance"] == "abc123"


def test_server_guff_metrics_expose_identity_source():
    from fastapi.testclient import TestClient
    import server

    data = TestClient(server.app).get("/api/guff/metrics").json()
    assert data["registry"]["contract"] == "niblit.model-capability/1"
    assert data["identity_source"] in {
        "static-aliases", "cloud:/v1/runtime/models", "cloud-unavailable"
    }
    # The payload cannot name a canonical id that no identity source supplied.
    if data["registry"]["verified"] is False:
        assert all(model["canonical_id"] is None for model in data["registry"]["models"])
        assert all(role["preferred_canonical_id"] is None for role in data["registry"]["roles"].values())


def test_server_guff_council_as_task_refuses_inputs_it_cannot_carry():
    from fastapi.testclient import TestClient
    import server

    response = TestClient(server.app).post("/api/guff/council", json={
        "goal": "Durable run with an input the step cannot carry",
        "as_task": True,
        "verification_result": {"passed": True},
    })
    assert response.status_code == 400
    assert "verification_result" in response.json()["detail"]


def test_server_guff_council_include_live_frame(monkeypatch):
    import base64
    from fastapi.testclient import TestClient
    import server
    from modules import ndc_live_proxy

    png_b64 = base64.b64encode(_make_1x1_png()).decode("ascii")
    monkeypatch.setattr(
        ndc_live_proxy,
        "capture_live_frame_payload",
        lambda monitor=0, max_width=1280, quality=75: {
            "base64": png_b64,
            "monitor": monitor,
            "mime_type": "image/png",
            "source": "ndc_live_frame",
        },
    )
    client = TestClient(server.app, client=("127.0.0.1", 50000))
    resp = client.post("/api/guff/council", json={
        "goal": "Inspect live desktop state",
        "include_live_frame": True,
        "live_monitor": 0,
        "verification_result": {"passed": True},
    })
    assert resp.status_code == 200
    data = resp.json()
    assert data["verdict"] == "approved"
    assert len(data["visual_evidence"]) == 1
    assert data["visual_evidence"][0]["modality"] == "image"
    assert any(c["role"] == "vision" for c in data["contributions"])


def test_server_guff_live_frame_rejects_non_loopback_call(monkeypatch):
    from fastapi.testclient import TestClient
    import server

    client = TestClient(server.app, client=("192.0.2.10", 50000))
    resp = client.post("/api/guff/council", json={
        "goal": "Attempt remote desktop observation",
        "include_live_frame": True,
    })
    assert resp.status_code == 403


def test_council_assembles_typed_memory_context_with_provenance():
    class FakeStore:
        """Read-only fake: any write method raises instead of touching memory."""

        def __init__(self):
            self.queries = []
            self.writes = []

        def query(self, goal, collection="episodic_memory", top_k=5, models=None):
            self.queries.append({"goal": goal, "collection": collection, "top_k": top_k})
            return [
                {
                    "id": "doc-42",
                    "score": 0.92,
                    "payload": {
                        "kind": "verified_fact",
                        "doc_id": "doc-42",
                        "text": "Core owns canonical memory admission.",
                    },
                }
            ]

        def store(self, *args, **kwargs):
            self.writes.append((args, kwargs))
            raise AssertionError("GUFF context must never write memory")

        add = upsert = delete = store

    store = FakeStore()
    seen_prompts = []

    def fake_caller(role, model_id, messages, max_tokens):
        seen_prompts.append((role, messages[1]["content"]))
        return f"{role} ok"

    coord = CouncilCoordinator()
    session = coord.run_council(
        "Check memory authority",
        use_memory_context=True,
        memory_store=store,
        verification_result={"passed": True},
        llm_caller=fake_caller,
    )
    ctx_entries = [e for e in session.evidence if e.get("type") == "context_refs"]
    assert len(ctx_entries) == 1
    assert ctx_entries[0]["items"][0]["kind"] == "verified_fact"
    assert ctx_entries[0]["items"][0]["doc_id"] == "doc-42"
    analyst_prompt = dict(seen_prompts)["analyst"]
    assert "[verified_fact |" in analyst_prompt
    assert "Core owns canonical memory admission." in analyst_prompt

    # The run read the store exactly once and wrote nothing.
    assert len(store.queries) == 1
    assert store.queries[0]["collection"] == "episodic_memory"
    assert store.writes == []


def test_memory_context_is_opt_in():
    class ExplodingStore:
        def query(self, *args, **kwargs):
            raise AssertionError("memory must not be read without use_memory_context")

    session = CouncilCoordinator().run_council(
        "No memory context requested",
        memory_store=ExplodingStore(),
        verification_result={"passed": True},
    )
    assert not [
        e for e in session.evidence if e.get("type") in ("context_refs", "context_status")
    ]


def test_council_body_exposes_the_explicit_memory_context_flag():
    import server

    body = server.GuffCouncilBody(goal="Check the API flag")
    assert body.use_memory_context is False
    assert not hasattr(body, "include_memory_context")


def test_session_ref_carries_verdict_and_counts_not_the_payload():
    coord = CouncilCoordinator()
    session = coord.run_council(
        "Reference shape",
        verification_result={"passed": True},
        retain_session=False,
    )
    ref = session.to_ref()
    assert ref["session_id"] == session.session_id
    assert ref["verdict"] == "approved"
    assert ref["consensus"] is True
    assert ref["dissent"] == []
    assert ref["review_approved"] is True
    assert ref["evidence_counts"]["contributions"] == len(session.contributions)
    assert ref["evidence_counts"]["findings"] == len(session.review_report.findings)
    for heavy in ("contributions", "evidence", "visual_evidence", "review_report", "plan"):
        assert heavy not in ref
    # No retention means no unbounded cache entry either.
    assert coord.get_session(session.session_id) is None


def test_retained_sessions_are_bounded_oldest_first():
    coord = CouncilCoordinator(max_sessions=2)
    ids = [
        coord.run_council(f"bounded {i}", verification_result={"passed": True}).session_id
        for i in range(3)
    ]
    assert coord.get_session(ids[0]) is None
    assert coord.get_session(ids[1]) is not None
    assert coord.get_session(ids[2]) is not None
