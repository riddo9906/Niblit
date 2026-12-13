"""Tests for Niblit Native LLM Architecture (Phases 4-6)."""
from __future__ import annotations

from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.gguf_validator import inspect_gguf_file
from modules.guff_council import CouncilCoordinator
from modules.inference_resource_manager import check_model_fit, estimate_model_memory_mb
from modules.native_llm_api import router as native_llm_router
from modules.native_llm_registry import NativeModelRegistry, RegistryError
from modules.native_memory_service import MemoryGovernanceError, NativeMemoryService


class _FakeEmbeddingRouter:
    """Deterministic 384-d vectors: no ONNX load, no network."""

    def embed(self, texts, *, input_type="passage"):
        return [[0.1] * 384 for _ in texts], {
            "provider": "local_onnx",
            "local": True,
            "fallback_used": False,
        }

    def availability(self):
        return {"active_provider": "local_onnx", "local": {"available": True}}


def test_gguf_validator_rejects_bad_magic_and_missing(tmp_path):
    missing = inspect_gguf_file(tmp_path / "missing.gguf", compute_hash=False)
    assert not missing.valid and missing.error == "file_not_found"

    bad = tmp_path / "bad.gguf"
    bad.write_bytes(b"NOPE" + b"\x00" * 64)
    res = inspect_gguf_file(bad, compute_hash=False)
    assert not res.valid and res.error == "invalid_gguf_magic"


def test_gguf_validator_real_model_if_present():
    p = Path(r"D:\models\qwen2.5-0.5b-instruct-q4_k_m.gguf")
    if not p.is_file():
        pytest.skip("Local GGUF model not present")
    res = inspect_gguf_file(p, compute_hash=False)
    assert res.valid
    assert res.architecture == "qwen2"
    assert res.context_length == 32768
    assert res.vocab_size == 151936


def test_registry_blocks_unverified_activation_and_supports_rollback(tmp_path):
    reg = NativeModelRegistry(store_path=tmp_path / "reg.json")
    p = Path(r"D:\models\qwen2.5-0.5b-instruct-q4_k_m.gguf")
    if not p.is_file():
        pytest.skip("Local GGUF model not present")

    rec = reg.register_model(
        model_id="qwen2.5-0.5b",
        name="Qwen 2.5 0.5B",
        file_path=str(p),
        capabilities=["chat", "code_generation"],
        validate_now=False,
    )
    assert rec["validation_status"] == "unverified"
    with pytest.raises(RegistryError, match="cannot_activate_unverified_model"):
        reg.activate_model("qwen2.5-0.5b")

    val = reg.validate_model("qwen2.5-0.5b", compute_hash=False)
    assert val["valid"]
    p2 = reg.create_profile("qwen2.5-0.5b", ctx_size=8192, kv_cache_k="q8_0", kv_cache_v="q8_0")
    act = reg.activate_model("qwen2.5-0.5b", profile_id=p2["profile_id"])
    assert act["active"] and act["active_profile_id"] == p2["profile_id"]

    rolled = reg.rollback_profile("qwen2.5-0.5b")
    assert rolled["active_profile_id"] != p2["profile_id"]

    deact = reg.deactivate_model("qwen2.5-0.5b")
    assert not deact["active"]


def test_resource_manager_blocks_oom_and_enforces_explicit_cpu_fallback(monkeypatch):
    monkeypatch.setattr(
        "modules.inference_resource_manager.probe_llama_devices",
        lambda *a, **kw: [{"device_id": "Vulkan0", "name": "Radeon RX 580", "total_vram_mb": 8192, "free_vram_mb": 2000, "backend": "vulkan"}],
    )
    est = estimate_model_memory_mb(5 * 1024**3, ctx_size=8192, kv_cache_type="q8_0")
    assert est["vram_estimated_mb"] > 5000

    denied = check_model_fit(
        file_size_bytes=5 * 1024**3,
        ctx_size=8192,
        active_loaded_models=["qwen2.5-coder-3b"],
    )
    assert not denied.allowed and "Insufficient free VRAM" in denied.reason

    cpu_ok = check_model_fit(
        file_size_bytes=512 * 1024**2,
        ctx_size=2048,
        n_gpu_layers=0,
    )
    assert cpu_ok.allowed and cpu_ok.explicit_cpu_fallback and cpu_ok.backend == "cpu"


def test_native_memory_dimension_guard_and_provenance():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/embeddings":
            return httpx.Response(200, json={"data": [{"embedding": [0.1] * 384}]})
        if request.url.path.endswith("/points"):
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path.endswith("/points/search"):
            return httpx.Response(200, json={"result": [{"id": "1", "score": 0.99, "payload": {"text": "hello"}}]})
        if request.url.path.startswith("/collections/"):
            return httpx.Response(200, json={"result": {"config": {"params": {"vectors": {"size": 384}}}}})
        return httpx.Response(200, json={})

    svc = NativeMemoryService(
        qdrant_url="http://127.0.0.1:6333",
        cloud_url="http://127.0.0.1:8791",
        embedding_router=_FakeEmbeddingRouter(),
    )
    transport = httpx.MockTransport(handler)
    up = svc.upsert_document(
        domain="knowledge",
        text="Niblit Core is the single governance authority.",
        source_ref="doc://arch",
        transport=transport,
    )
    assert up["dimensions"] == 384 and up["embedding_profile_id"] == "e5-small-onnx-384"

    res = svc.search_documents(domain="knowledge", query="governance authority", transport=transport)
    assert res["results"][0]["payload"]["untrusted_content"] is True

    with pytest.raises(MemoryGovernanceError, match="invalid_memory_domain"):
        svc.collection_name("rogue_domain")


def test_guff_selects_local_verified_specialist(monkeypatch, tmp_path):
    reg = NativeModelRegistry(store_path=tmp_path / "reg.json")
    p = Path(r"D:\models\qwen2.5-0.5b-instruct-q4_k_m.gguf")
    if p.is_file():
        reg.register_model(
            model_id="qwen2.5-0.5b",
            name="Qwen 2.5 0.5B",
            file_path=str(p),
            source_provenance="local_disk",
            capabilities=["chat", "code_generation"],
            validate_now=False,
        )
        reg.validate_model("qwen2.5-0.5b", compute_hash=False)
        reg.activate_model("qwen2.5-0.5b")
        monkeypatch.setattr("modules.native_llm_api.get_native_registry", lambda: reg)
        coord = CouncilCoordinator()
        assert coord._select_model("developer", local_only=True) == "qwen2.5-0.5b"
        route = coord._route("developer", local_only=True)
        assert route["model_id"] == "qwen2.5-0.5b"
        assert route["provider"] == "local_llama_cpp"
        assert route["local_only"] is True

    with pytest.raises(ValueError, match="invalid_inference_policy"):
        CouncilCoordinator().run_council("goal", inference_policy="anything_goes")


def test_guff_live_caller_is_gateway_only_and_records_correlation(monkeypatch):
    import modules.guff_council as gc
    from modules.native_inference_gateway import InferenceError

    calls: list[dict] = []

    class _FakeGateway:
        def chat(self, messages, *, max_tokens=256, expected_model_id=None, **kwargs):
            calls.append({"messages": messages, "model": expected_model_id,
                          "max_tokens": max_tokens})
            return {"correlation_id": "cid-123", "text": "  specialist note  "}

    monkeypatch.setattr(
        "modules.native_inference_gateway.get_native_inference_gateway",
        lambda: _FakeGateway(),
    )
    caller = gc.GovernedInferenceCaller(local_only=True)
    note = caller("analyst", "qwen2.5-0.5b", [{"role": "user", "content": "hi"}], 128)
    assert note == "specialist note"
    assert caller.correlation_ids == {"analyst": "cid-123"}
    assert calls == [{
        "messages": [{"role": "user", "content": "hi"}],
        "model": "qwen2.5-0.5b",
        "max_tokens": 128,
    }]

    class _RefusingGateway:
        def chat(self, *args, **kwargs):
            raise InferenceError("model_not_active", "nope", status_code=409,
                                 correlation_id="cid-x")

    monkeypatch.setattr(
        "modules.native_inference_gateway.get_native_inference_gateway",
        lambda: _RefusingGateway(),
    )
    refusing = gc.GovernedInferenceCaller()
    assert refusing("developer", "other-model", [{"role": "user", "content": "hi"}]) == ""
    assert refusing.correlation_ids == {}


def test_run_council_stamps_correlation_id_on_contributions(monkeypatch, tmp_path):
    import modules.guff_council as gc

    class _Caller:
        correlation_ids = {"analyst": "cid-a"}

        def __call__(self, role, model_id, messages, max_tokens=512):
            return "note"

    coord = gc.CouncilCoordinator()
    monkeypatch.setattr(coord, "_select_model", lambda role, **kw: "qwen2.5-0.5b")
    monkeypatch.setattr(
        coord._reviewer,
        "review",
        lambda **kwargs: gc.CodeReviewReport(
            target=str(kwargs.get("target", str(tmp_path))),
            approved=True,
            risk_level="low",
            score=100,
        ),
    )
    session = coord.run_council(
        "add a docstring",
        target=str(tmp_path),
        files=[],
        llm_caller=_Caller(),
        retain_session=False,
    )
    by_role = {c.role: c for c in session.contributions}
    assert by_role["analyst"].correlation_id == "cid-a"
    assert by_role["developer"].correlation_id == ""
    assert session.to_dict()["contributions"][0]["correlation_id"] in {"", "cid-a"}


def test_native_llm_api_routes(monkeypatch, tmp_path):
    reg = NativeModelRegistry(store_path=tmp_path / "reg.json")
    monkeypatch.setattr("modules.native_llm_api.get_native_registry", lambda: reg)
    monkeypatch.setattr("modules.native_llm_api.guard", lambda *a, **kw: None)
    app = FastAPI()
    app.include_router(native_llm_router)
    client = TestClient(app)

    assert client.get("/api/v1/models").status_code == 200
    assert client.get("/api/v1/inference/resources").status_code == 200
    assert client.get("/api/v1/memory/health").status_code == 200

    class _FakeGateway:
        def health(self):
            return {"contract": "niblit.native-inference/1", "ready": True}

        def chat(self, messages, **kwargs):
            return {"contract": "niblit.native-inference/1", "text": "ready",
                    "model_id": "fake", "provider": "local_llama_cpp"}

    monkeypatch.setattr("modules.native_llm_api.get_native_inference_gateway", lambda: _FakeGateway())
    assert client.get("/api/v1/inference/health").json()["ready"] is True
    chat = client.post(
        "/api/v1/inference/chat",
        json={"messages": [{"role": "user", "content": "ping"}], "stream": False},
    )
    assert chat.status_code == 200 and chat.json()["text"] == "ready"

    # No local reranker is registered, so rerank must declare unavailability.
    rerank = client.post("/api/v1/inference/rerank", json={"query": "q", "documents": ["a"]})
    assert rerank.status_code == 503
    assert rerank.json()["detail"]["code"] == "rerank_unavailable"


def test_memory_dedup_scope_and_reembed_guards():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/points/scroll"):
            return httpx.Response(200, json={"result": {"points": [{"id": "existing-point"}]}})
        return httpx.Response(200, json={"result": {"config": {"params": {"vectors": {"size": 384}}}}})

    svc = NativeMemoryService(embedding_router=_FakeEmbeddingRouter())
    transport = httpx.MockTransport(handler)

    deduped = svc.upsert_document(
        domain="knowledge", text="Core is the authority.", source_ref="doc://a", transport=transport,
    )
    assert deduped["deduplicated"] is True
    assert deduped["point_id"] == "existing-point"

    with pytest.raises(MemoryGovernanceError, match="invalid_memory_scope"):
        svc.upsert_document(
            domain="knowledge", text="x", source_ref="r", scope="world", transport=transport,
        )
    with pytest.raises(MemoryGovernanceError, match="invalid_memory_scope"):
        svc.search_documents(domain="knowledge", query="q", scope="world", transport=transport)
    with pytest.raises(MemoryGovernanceError, match="reembed_requires_distinct_profiles"):
        svc.reembed_domain(
            domain="knowledge", source_profile_id="a", target_profile_id="a", transport=transport,
        )


def test_reembed_batches_one_embed_and_one_write_with_deterministic_ids():
    import hashlib
    import json
    import uuid

    from modules.native_memory_service import EmbeddingProfile

    class _CountingRouter:
        def __init__(self) -> None:
            self.calls: list[tuple[list[str], str]] = []

        def embed(self, texts, *, input_type="passage"):
            self.calls.append((list(texts), input_type))
            return [[0.25] * 384 for _ in texts], {
                "provider": "local_onnx", "local": True, "fallback_used": False,
            }

        def availability(self):
            return {"active_provider": "local_onnx", "local": {"available": True}}

    docs = [
        ("Niblit Core is the single governance authority.", "doc://core", {"run": "r1"}),
        ("Qdrant collections are scoped per domain and profile.", "doc://qdrant", {}),
    ]
    writes: list[dict] = []
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(f"{request.method} {request.url.path}")
        if request.url.path.endswith("/points/scroll"):
            return httpx.Response(200, json={"result": {"points": [
                {"id": str(i), "payload": {
                    "text": text,
                    "source_ref": ref,
                    "scope": "workspace",
                    "domain": "architecture",
                    "content_hash": hashlib.sha256(text.encode()).hexdigest(),
                    "untrusted_content": True,
                    **meta,
                }}
                for i, (text, ref, meta) in enumerate(docs)
            ]}})
        if request.method == "PUT" and request.url.path.endswith("/points"):
            writes.append(json.loads(request.content))
            return httpx.Response(200, json={"result": {"status": "ok"}})
        if request.method == "PUT":
            return httpx.Response(200, json={"result": True})  # collection create
        return httpx.Response(404, json={"status": {"error": "not_found"}})

    router = _CountingRouter()
    svc = NativeMemoryService(embedding_router=router)
    svc.profiles.register(EmbeddingProfile(
        profile_id="e5-small-onnx-384-v2",
        model_id="intfloat/multilingual-e5-small",
        dimensions=384,
        preprocessing_version="niblit.e5-prefix/2",
    ))
    result = svc.reembed_domain(
        domain="architecture",
        source_profile_id="e5-small-onnx-384",
        target_profile_id="e5-small-onnx-384-v2",
        transport=httpx.MockTransport(handler),
    )

    assert result["written"] == result["scanned"] == len(docs)
    assert result["target_collection"].endswith("architecture_e5_small_onnx_384_v2")

    # One embedding batch for the whole domain, one Qdrant write.
    assert len(router.calls) == 1
    assert router.calls[0][0] == [text for text, _, _ in docs]
    assert router.calls[0][1] == "passage"
    assert len(writes) == 1 and len(writes[0]["points"]) == len(docs)

    expected_ids = {
        str(uuid.uuid5(uuid.NAMESPACE_URL,
                       f"architecture:{hashlib.sha256(text.encode()).hexdigest()}"))
        for text, _, _ in docs
    }
    assert {point["id"] for point in writes[0]["points"]} == expected_ids

    by_text = {point["payload"]["text"]: point for point in writes[0]["points"]}
    for text, ref, meta in docs:
        point = by_text[text]
        payload = point["payload"]
        assert len(point["vector"]) == 384
        assert payload["text"] == text
        assert payload["domain"] == "architecture"
        assert payload["source_ref"] == ref
        assert payload["scope"] == "workspace"
        assert payload["content_hash"] == hashlib.sha256(text.encode()).hexdigest()
        assert payload["embedding_profile_id"] == "e5-small-onnx-384-v2"
        assert payload["preprocessing_version"] == "niblit.e5-prefix/2"
        assert payload["untrusted_content"] is True
        for key, value in meta.items():
            assert payload[key] == value

    before = len(requests)
    with pytest.raises(MemoryGovernanceError,
                       match="unknown_embedding_profile:no-such-profile"):
        svc.reembed_domain(
            domain="architecture",
            source_profile_id="e5-small-onnx-384",
            target_profile_id="no-such-profile",
            transport=httpx.MockTransport(handler),
        )
    assert len(requests) == before, "an unknown target must be rejected before any I/O"
