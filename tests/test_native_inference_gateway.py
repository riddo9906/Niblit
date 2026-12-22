"""Tests for the Core-owned inference gateway and embedding providers."""
from __future__ import annotations

import hashlib
import json
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest

from modules.native_embedding_provider import (
    EmbeddingRouter,
    EmbeddingUnavailable,
    LocalOnnxEmbeddingProvider,
    RerankerRegistry,
)
from modules.native_inference_gateway import InferenceError, NativeInferenceGateway

MODEL_PATH = "D:/models/qwen2.5-0.5b-instruct-q4_k_m.gguf"
MODEL_SHA = hashlib.sha256(b"niblit-test-model").hexdigest()
LOADED_ID = "qwen2.5-0.5b-instruct-q4_k_m"


@pytest.fixture(autouse=True)
def _verified_model_file(tmp_path_factory, monkeypatch):
    """Every non-mock gateway call verifies a real 64-hex digest."""
    folder = tmp_path_factory.mktemp("native-model")
    path = folder / "qwen2.5-0.5b-instruct-q4_k_m.gguf"
    path.write_bytes(b"niblit-test-model")
    expert_path = folder / "qwen2.5-coder-3b-instruct-q4_k_m.gguf"
    expert_path.write_bytes(b"niblit-test-model")
    module = sys.modules[__name__]
    monkeypatch.setattr(module, "MODEL_PATH", str(path))
    monkeypatch.setattr(module, "EXPERT_PATH", str(expert_path))
    monkeypatch.setattr(module, "MODEL_SHA", hashlib.sha256(b"niblit-test-model").hexdigest())
    monkeypatch.delenv("NIBLIT_NATIVE_VERIFY_CHECKSUM", raising=False)


def _record(*, active=True, verified=True, validated=True, profile_id="p1"):
    return {
        "model_id": "qwen2.5-0.5b",
        "active": active,
        "validation_status": "verified" if verified else "unverified",
        "active_profile_id": profile_id,
        "file_path": MODEL_PATH,
        "context_window": 32768,
        "capabilities": ["chat"],
        "profiles": [{
            "profile_id": profile_id,
            "validated": validated,
            "model_path": MODEL_PATH,
            "model_hash": MODEL_SHA,
            "ctx_size": 4096,
            "runtime_version": "9205 (dd7cad719)",
        }],
    }


class _Registry:
    def __init__(self, records):
        self._records = records

    def list_models(self):
        return self._records


def _runtime(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/health":
        return httpx.Response(200, json={"status": "ok"})
    if path == "/v1/models":
        return httpx.Response(200, json={"data": [{"id": LOADED_ID}]})
    return httpx.Response(404, json={"error": "not_found"})


def _gateway(handler, *, records=None, auditor=None, **kwargs):
    return NativeInferenceGateway(
        registry=_Registry(records or [_record()]),
        transport=httpx.MockTransport(handler),
        server_url="http://127.0.0.1:8123",
        auditor=auditor,
        **kwargs,
    )


def test_chat_refuses_a_model_other_than_the_active_one():
    paths: list[str] = []
    rows: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        return _runtime(request)

    gw = _gateway(handler, auditor=lambda **row: rows.append(row))
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "hi"}], expected_model_id="some-other-model")

    err = excinfo.value
    assert err.code == "model_not_active" and err.status_code == 409
    assert err.correlation_id
    assert "/v1/chat/completions" not in paths
    assert len(rows) == 1
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["detail"]["code"] == "model_not_active"
    assert rows[0]["detail"]["expected_model_id"] == "some-other-model"
    assert rows[0]["detail"]["active_model_id"] == "qwen2.5-0.5b"
    assert rows[0]["detail"]["correlation_id"] == err.correlation_id


def test_chat_uses_active_profile_and_audits():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            seen["body"] = json.loads(request.content)
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ready"}}],
                "usage": {"completion_tokens": 1},
            })
        return _runtime(request)

    audits: list[dict] = []
    gw = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    res = gw.chat([{"role": "user", "content": "ping"}], max_tokens=99999, correlation_id="cid-1")

    assert res["text"] == "ready"
    assert res["provider"] == "local_llama_cpp"
    assert res["profile_id"] == "p1"
    assert res["correlation_id"] == "cid-1"
    assert res["agent_tools_enabled"] is False
    assert seen["body"]["max_tokens"] == 1024, "token bound must be enforced, not trusted"
    assert seen["body"]["stream"] is False
    assert audits[-1]["outcome"] == "ok"
    assert audits[-1]["detail"]["correlation_id"] == "cid-1"


def test_chat_refuses_when_runtime_contradicts_active_profile():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "llama3.2-1b-instruct-q4_k_m"}]})
        return _runtime(request)

    audits: list[dict] = []
    gw = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "ping"}], correlation_id="cid-2")

    assert excinfo.value.code == "model_profile_mismatch"
    assert excinfo.value.status_code == 409
    assert audits[-1]["outcome"] == "failed"
    assert audits[-1]["detail"]["code"] == "model_profile_mismatch"


def test_chat_requires_active_verified_profile():
    gw = _gateway(_runtime, records=[_record(active=False)])
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "ping"}])
    assert excinfo.value.code == "no_active_model"

    gw = _gateway(_runtime, records=[_record(validated=False)])
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "ping"}])
    assert excinfo.value.code == "active_profile_not_validated"

    gw = _gateway(_runtime, records=[_record(verified=False)])
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "ping"}])
    assert excinfo.value.code == "model_not_verified"


def test_chat_rejects_unbounded_or_invalid_messages():
    gw = _gateway(_runtime)
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "root", "content": "ping"}])
    assert excinfo.value.code == "invalid_message_role"
    assert excinfo.value.status_code == 400

    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "x" * 33_000}])
    assert excinfo.value.code == "message_too_large"


def test_chat_timeout_is_reported_as_gateway_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            raise httpx.ConnectTimeout("too slow")
        return _runtime(request)

    audits: list[dict] = []
    gw = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "ping"}])
    assert excinfo.value.code == "inference_timeout"
    assert excinfo.value.status_code == 504
    assert audits[-1]["outcome"] == "timeout"


def test_stream_emits_deltas_and_a_done_event():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            body = (
                'data: {"choices":[{"delta":{"content":"he"}}]}\n\n'
                'data: {"choices":[{"delta":{"content":"llo"}}]}\n\n'
                'data: [DONE]\n\n'
            )
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return _runtime(request)

    audits: list[dict] = []
    gw = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    events = list(gw.stream_chat([{"role": "user", "content": "ping"}], correlation_id="cid-3"))

    assert events[0]["event"] == "start"
    assert [e["text"] for e in events if e["event"] == "delta"] == ["he", "llo"]
    assert events[-1]["event"] == "done"
    assert events[-1]["text"] == "hello"
    assert audits[-1]["outcome"] == "ok"
    assert audits[-1]["detail"]["stream"] is True


def test_stream_cancel_records_cancellation():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            body = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
            return httpx.Response(200, text=body, headers={"content-type": "text/event-stream"})
        return _runtime(request)

    audits: list[dict] = []
    gw = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    cancel = threading.Event()
    cancel.set()
    events = list(gw.stream_chat(
        [{"role": "user", "content": "ping"}], correlation_id="cid-4", cancel_event=cancel,
    ))

    assert events[0]["event"] == "start"
    assert events[-1]["event"] == "cancelled"
    assert audits[-1]["outcome"] == "cancelled"


def test_embedding_unavailable_is_reported_not_faked():
    class _MissingLocal:
        provider = "local_onnx"

        def availability(self):
            return {"available": False, "code": "local_embedding_model_missing"}

        def embed(self, texts, *, input_type="passage"):
            raise EmbeddingUnavailable("local_embedding_model_missing")

    class _Remote:
        provider = "cloud_embeddings"
        model_id = "cloud-e5"

        def availability(self):
            return {"available": True}

        def embed(self, texts, *, input_type="passage"):
            return [[0.0] * 384 for _ in texts]

    denied = EmbeddingRouter(local=_MissingLocal(), remote=_Remote(), allow_remote=False)
    with pytest.raises(EmbeddingUnavailable, match="local_embedding_unavailable"):
        denied.embed(["hello"])

    allowed = EmbeddingRouter(local=_MissingLocal(), remote=_Remote(), allow_remote=True)
    vectors, disclosure = allowed.embed(["hello"])
    assert len(vectors) == 1
    assert disclosure["provider"] == "cloud_embeddings"
    assert disclosure["fallback_used"] is True
    assert disclosure["local"] is False


def test_rerank_without_local_model_is_explicitly_unavailable():
    registry = RerankerRegistry()
    assert registry.availability() == {
        "provider": "local_only",
        "available": False,
        "registered": [],
        "remote_fallback": False,
    }
    with pytest.raises(EmbeddingUnavailable, match="rerank_unavailable"):
        registry.resolve()
    with pytest.raises(EmbeddingUnavailable, match="rerank_unavailable"):
        registry.resolve("missing-model")


class _TrackingStream(httpx.SyncByteStream):
    """An upstream body that reports whether it was closed early."""

    def __init__(self, chunks, on_close):
        self._chunks = list(chunks)
        self._on_close = on_close
        self.closed = False

    def __iter__(self):
        for chunk in self._chunks:
            yield chunk

    def close(self):
        self.closed = True
        self._on_close()


def _route_client(monkeypatch, gateway):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import native_llm_api

    monkeypatch.setattr(native_llm_api, "get_native_inference_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(native_llm_api.router)
    return TestClient(app, base_url="http://127.0.0.1:8765")


def _sse(chunks):
    return [f'data: {json.dumps(chunk)}\n\n'.encode() for chunk in chunks]


def test_route_stream_disconnect_closes_upstream_and_audits_cancelled(monkeypatch):
    closed: list[bool] = []
    body = _sse([
        {"choices": [{"delta": {"content": "one"}}]},
        {"choices": [{"delta": {"content": "two"}}]},
        {"choices": [{"delta": {"content": "three"}}]},
    ]) + [b"data: [DONE]\n\n"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                stream=_TrackingStream(body, lambda: closed.append(True)),
                headers={"content-type": "text/event-stream"},
            )
        return _runtime(request)

    audits: list[dict] = []
    gateway = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    client = _route_client(monkeypatch, gateway)

    with client.stream(
        "POST",
        "/api/v1/inference/chat",
        json={"messages": [{"role": "user", "content": "count"}], "stream": True},
    ) as response:
        assert response.status_code == 200
        first = next(response.iter_lines())
        assert first.startswith("data:")
        # Leaving the block mid-stream is the client hanging up.

    assert closed == [True], "the upstream stream must be closed on disconnect"
    assert len(audits) == 1, f"expected exactly one audit row, got {audits}"
    assert audits[0]["outcome"] == "cancelled"
    assert audits[0]["detail"]["stream"] is True


class _SlowTrackingStream(httpx.SyncByteStream):
    """Upstream SSE body that is still being written when the client leaves."""

    def __init__(self, chunks, on_close, delay=0.05):
        self._chunks = chunks
        self._on_close = on_close
        self._delay = delay

    def __iter__(self):
        for chunk in self._chunks:
            time.sleep(self._delay)
            yield chunk

    def close(self):
        self._on_close()


def test_route_asgi_disconnect_mid_stream_closes_upstream_and_audits(monkeypatch):
    """Drive the real ASGI app and send http.disconnect, as uvicorn does.

    TestClient closing the generator is a weaker signal: this cancels the
    response task while the upstream body is still producing, which only
    records `cancelled` because the route's async generator closes the gateway
    stream in its finally block.
    """
    import asyncio

    from fastapi import FastAPI

    from modules import native_llm_api

    closed: list[bool] = []
    body = _sse([
        {"choices": [{"delta": {"content": "one"}}]},
        {"choices": [{"delta": {"content": "two"}}]},
        {"choices": [{"delta": {"content": "three"}}]},
    ]) + [b"data: [DONE]\n\n"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(
                200,
                stream=_SlowTrackingStream(body, lambda: closed.append(True)),
                headers={"content-type": "text/event-stream"},
            )
        return _runtime(request)

    audits: list[dict] = []
    gateway = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    monkeypatch.setattr(native_llm_api, "get_native_inference_gateway", lambda: gateway)
    app = FastAPI()
    app.include_router(native_llm_api.router)

    payload = json.dumps({
        "messages": [{"role": "user", "content": "count"}], "stream": True,
    }).encode()

    async def drive() -> list[dict]:
        messages: list[dict] = []
        first_chunk = asyncio.Event()
        request_served = False

        async def receive() -> dict:
            nonlocal request_served
            if not request_served:
                request_served = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await first_chunk.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict) -> None:
            messages.append(message)
            if message["type"] == "http.response.body" and message.get("body"):
                first_chunk.set()

        scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/api/v1/inference/chat", "raw_path": b"/api/v1/inference/chat",
            "query_string": b"", "root_path": "",
            "headers": [(b"host", b"127.0.0.1:8765"),
                        (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 54321), "server": ("127.0.0.1", 8765),
        }
        await app(scope, receive, send)
        return messages

    messages = asyncio.run(drive())

    assert any(m["type"] == "http.response.start" for m in messages)
    assert closed == [True], "the upstream stream must be closed on disconnect"
    assert len(audits) == 1, f"expected exactly one audit row, got {audits}"
    assert audits[0]["outcome"] == "cancelled"
    assert audits[0]["detail"]["stream"] is True

    frames = [
        json.loads(message["body"].decode().removeprefix("data: ").strip())
        for message in messages
        if message["type"] == "http.response.body" and message.get("body")
    ]
    assert frames and frames[0]["event"] == "start"
    assert audits[0]["detail"]["correlation_id"] == frames[0]["correlation_id"]


def test_default_gateway_persists_streamed_audit_rows(monkeypatch, tmp_path):
    """The production factory must write to the append-only ledger, not a no-op."""
    import modules.native_inference_gateway as gw_mod
    from modules.control_api import AuditLog

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gw_mod, "_GATEWAY", None)
    monkeypatch.setattr(
        "modules.native_llm_api.get_native_registry", lambda: _Registry([_record()])
    )

    closed: list[bool] = []
    body = _sse([
        {"choices": [{"delta": {"content": "one"}}]},
        {"choices": [{"delta": {"content": "two"}}]},
    ]) + [b"data: [DONE]\n\n"]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            if json.loads(request.content).get("stream"):
                return httpx.Response(
                    200,
                    stream=_TrackingStream(body, lambda: closed.append(True)),
                    headers={"content-type": "text/event-stream"},
                )
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ready"}}],
                "usage": {"completion_tokens": 1},
            })
        return _runtime(request)

    gateway = gw_mod.get_native_inference_gateway()
    gateway.server_url = "http://127.0.0.1:8123"
    gateway._transport = httpx.MockTransport(handler)

    log = AuditLog()
    assert log.path == tmp_path / "control_audit.jsonl"

    events = list(gateway.stream_chat(
        [{"role": "user", "content": "count"}],
        max_tokens=16,
        correlation_id="prod-audit-stream",
    ))
    assert [event["event"] for event in events] == ["start", "delta", "delta", "done"]
    assert closed == [True]

    rows = log.entries(limit=10)
    assert len(rows) == 1, f"expected one persisted row, got {rows}"
    row = rows[0]
    assert row["actor"] == "native-inference"
    assert row["action"] == "native_inference.chat"
    assert row["target"] == "qwen2.5-0.5b"
    assert row["outcome"] == "ok"
    assert row["detail"]["correlation_id"] == "prod-audit-stream"
    assert row["detail"]["stream"] is True

    # The same factory must persist non-streamed calls too, one row each.
    chat = gateway.chat(
        [{"role": "user", "content": "hello"}], max_tokens=8,
        correlation_id="prod-audit-chat",
    )
    assert chat["text"] == "ready"
    rows = log.entries(limit=10)
    assert len(rows) == 2, f"expected two persisted rows, got {rows}"
    by_cid = {row["detail"]["correlation_id"]: row for row in rows}
    assert set(by_cid) == {"prod-audit-stream", "prod-audit-chat"}
    assert by_cid["prod-audit-chat"]["actor"] == "native-inference"
    assert by_cid["prod-audit-chat"]["outcome"] == "ok"
    assert by_cid["prod-audit-chat"]["detail"]["stream"] is False
    assert by_cid["prod-audit-chat"]["detail"]["tokens"] == 1


def test_default_gateway_persists_one_row_per_chat_call(monkeypatch, tmp_path):
    """Two non-streamed chat calls through the factory leave two ledger rows."""
    import modules.native_inference_gateway as gw_mod
    from modules.control_api import AuditLog

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gw_mod, "_GATEWAY", None)
    monkeypatch.setattr(
        "modules.native_llm_api.get_native_registry", lambda: _Registry([_record()])
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ready"}}],
                "usage": {"completion_tokens": 2},
            })
        return _runtime(request)

    gateway = gw_mod.get_native_inference_gateway()
    gateway.server_url = "http://127.0.0.1:8123"
    gateway._transport = httpx.MockTransport(handler)

    for correlation_id in ("row-one", "row-two"):
        response = gateway.chat(
            [{"role": "user", "content": "hi"}], correlation_id=correlation_id,
        )
        assert response["text"] == "ready"

    rows = AuditLog().entries(limit=10)
    assert len(rows) == 2, f"expected one row per call, got {rows}"
    assert {row["detail"]["correlation_id"] for row in rows} == {"row-one", "row-two"}
    for row in rows:
        assert row["actor"] == "native-inference"
        assert row["action"] == "native_inference.chat"
        assert row["target"] == "qwen2.5-0.5b"
        assert row["outcome"] == "ok"
        assert row["detail"]["stream"] is False
        assert row["detail"]["tokens"] == 2


def test_council_reasoner_contribution_matches_its_audit_row(monkeypatch, tmp_path):
    """A live reasoner answer must be a contribution whose cid has one row."""
    import modules.native_inference_gateway as gw_mod
    from modules.control_api import AuditLog
    from modules.guff_council import CodeReviewReport, CouncilCoordinator

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(gw_mod, "_GATEWAY", None)
    # GUFF's selector only accepts local provenance, and every role must resolve
    # to the active model so no orchestrator fallback is needed.
    local_record = {
        **_record(),
        "source_provenance": "local_disk",
        "capabilities": ["chat", "code_generation", "tool_planning", "vision"],
    }
    monkeypatch.setattr(
        "modules.native_llm_api.get_native_registry", lambda: _Registry([local_record])
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "reasoner says no blocker"}}],
                "usage": {"completion_tokens": 3},
            })
        return _runtime(request)

    gateway = gw_mod.get_native_inference_gateway()
    gateway.server_url = "http://127.0.0.1:8123"
    gateway._transport = httpx.MockTransport(handler)

    target = tmp_path / "target"
    target.mkdir()
    (target / "example.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    coordinator = CouncilCoordinator()
    # Metrics import the evaluation engine (heavy torch stack); this test is
    # about audit rows, not metrics.
    monkeypatch.setattr(coordinator, "_record_metric", lambda *a, **k: None)
    monkeypatch.setattr(
        coordinator._reviewer,
        "review",
        lambda **kwargs: CodeReviewReport(
            target=str(kwargs.get("target", target)),
            approved=True,
            risk_level="low",
            score=100,
        ),
    )
    session = coordinator.run_council(
        "Add a one-line docstring.",
        target=str(target),
        files=[str(target / "example.py")],
        use_live_llm=True,
        retain_session=False,
    )

    reasoner = next(c for c in session.contributions if c.role == "reasoner")
    assert reasoner.correlation_id, "the reasoner answer needs a contribution cid"
    assert reasoner.summary.startswith("reasoner says no blocker")

    rows = AuditLog().entries(limit=10)
    matched = [
        row for row in rows
        if (row.get("detail") or {}).get("correlation_id") == reasoner.correlation_id
    ]
    assert len(matched) == 1, f"expected one row for the reasoner, got {matched}"
    assert matched[0]["action"] == "native_inference.chat"
    assert matched[0]["target"] == "qwen2.5-0.5b"
    assert matched[0]["outcome"] == "ok"
    assert matched[0]["detail"]["stream"] is False

    answered = [c for c in session.contributions if c.correlation_id]
    assert len(rows) == len(answered), "every live answer gets exactly one row"


def test_live_role_without_capable_active_model_is_refused_and_audited(monkeypatch, tmp_path):
    """A role with no active capable model is refused, disclosed and audited."""
    import modules.native_inference_gateway as gw_mod
    from modules.control_api import AuditLog
    from modules.guff_council import CouncilCoordinator, GovernedInferenceCaller

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(gw_mod, "_GATEWAY", None)
    record = {**_record(), "source_provenance": "local_disk"}  # capabilities: ["chat"]
    monkeypatch.setattr(
        "modules.native_llm_api.get_native_registry", lambda: _Registry([record])
    )

    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "should not run"}}],
            })
        return _runtime(request)

    gateway = gw_mod.get_native_inference_gateway()
    gateway.server_url = "http://127.0.0.1:8123"
    gateway._transport = httpx.MockTransport(handler)

    caller = GovernedInferenceCaller()
    answer = caller("vision", "gemma-3-4b-it-q4_k_m", [
        {"role": "user", "content": "describe this image"},
    ])

    assert answer == "", "a non-active selected model must not be substituted"
    assert "/v1/chat/completions" not in requests
    assert caller.failures["vision"]["code"] == "model_not_active"

    rows = AuditLog().entries(limit=10)
    assert len(rows) == 1, f"expected one refusal row, got {rows}"
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["detail"]["code"] == "model_not_active"
    assert rows[0]["detail"]["correlation_id"] == caller.failures["vision"]["correlation_id"]

    coordinator = CouncilCoordinator()
    route = coordinator._route("vision", local_only=True)
    assert route["runnable"] is False
    assert route["reason"] == "model_not_active"
    assert coordinator._route("analyst", local_only=True)["runnable"] is True


def test_council_discloses_a_refused_role_as_skipped(monkeypatch, tmp_path):
    from modules.guff_council import CodeReviewReport, CouncilCoordinator

    class _Caller:
        correlation_ids = {"analyst": "cid-a", "reasoner": "cid-r", "council": "cid-c"}
        failures = {"vision": {"code": "model_not_active", "correlation_id": "cid-v"}}

        def __call__(self, role, model_id, messages, max_tokens=512):
            return "note"

    coordinator = CouncilCoordinator()
    monkeypatch.setattr(coordinator, "_record_metric", lambda *a, **k: None)
    monkeypatch.setattr(coordinator, "_select_model", lambda role, **kw: "qwen2.5-0.5b")
    monkeypatch.setattr(
        coordinator._reviewer,
        "review",
        lambda **kwargs: CodeReviewReport(
            target=str(kwargs.get("target", tmp_path)),
            approved=True,
            risk_level="low",
            score=100,
        ),
    )
    session = coordinator.run_council(
        "goal", target=str(tmp_path), files=[],
        llm_caller=_Caller(), retain_session=False,
    )

    skipped = next(c for c in session.contributions if c.role == "vision")
    assert skipped.summary.startswith("Skipped: model_not_active")
    assert skipped.artifacts["skipped"] is True
    assert skipped.artifacts["code"] == "model_not_active"
    assert skipped.correlation_id == "cid-v"
    assert skipped.passed is False

    analyst = next(c for c in session.contributions if c.role == "analyst")
    assert analyst.correlation_id == "cid-a"
    assert analyst.artifacts.get("skipped") is None


def test_route_non_stream_failure_audits_exactly_once(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(500, text="boom")
        return _runtime(request)

    audits: list[dict] = []
    gateway = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    client = _route_client(monkeypatch, gateway)

    response = client.post(
        "/api/v1/inference/chat",
        json={"messages": [{"role": "user", "content": "x"}]},
    )

    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "runtime_rejected_request"
    assert len(audits) == 1, f"route and gateway must not both audit, got {audits}"
    assert audits[0]["outcome"] == "failed"


def test_route_stream_prepare_failure_still_delivers_an_error_event(monkeypatch):
    audits: list[dict] = []
    gateway = _gateway(_runtime, records=[_record(active=False)],
                       auditor=lambda **kw: audits.append(kw))
    client = _route_client(monkeypatch, gateway)

    response = client.post(
        "/api/v1/inference/chat",
        json={"messages": [{"role": "user", "content": "x"}], "stream": True},
    )
    events = [json.loads(line[5:].strip()) for line in response.text.splitlines()
              if line.startswith("data:")]

    assert events, "a failed stream must not be an empty 200 body"
    assert events[0]["event"] == "error"
    assert events[0]["code"] == "no_active_model"
    assert len(audits) == 1
    assert audits[0]["outcome"] == "failed"


def test_route_stream_error_is_one_event_and_one_audit_row(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(500, text="upstream exploded")
        return _runtime(request)

    audits: list[dict] = []
    gateway = _gateway(handler, auditor=lambda **kw: audits.append(kw))
    client = _route_client(monkeypatch, gateway)

    response = client.post(
        "/api/v1/inference/chat",
        json={"messages": [{"role": "user", "content": "x"}], "stream": True},
    )
    events = [json.loads(line[5:].strip()) for line in response.text.splitlines()
              if line.startswith("data:")]

    assert [e["event"] for e in events] == ["error"], f"unexpected events: {events}"
    assert events[0]["code"] == "runtime_rejected_request"
    assert len(audits) == 1, f"expected exactly one audit row, got {audits}"
    assert audits[0]["outcome"] == "failed"
    assert audits[0]["detail"]["error"] == "runtime_rejected_request"


def test_local_onnx_embedding_provider_real_model():
    model = Path("D:/models/onnx/e5-small/model.onnx")
    if not model.is_file():
        pytest.skip("Local ONNX e5-small model not present")
    provider = LocalOnnxEmbeddingProvider()
    assert provider.availability()["available"] is True

    vectors = provider.embed(
        ["Niblit Core governs native inference.", "Retrieval keeps provenance."],
        input_type="passage",
    )
    assert len(vectors) == 2
    assert all(len(vec) == 384 for vec in vectors)
    norm = sum(value * value for value in vectors[0]) ** 0.5
    assert abs(norm - 1.0) < 1e-4, "vectors must be unit-normalized for Cosine distance"

    query = provider.embed(["governance"], input_type="query")[0]
    assert len(query) == 384


EXPERT_PATH = "D:/models/qwen2.5-coder-3b-instruct-q4_k_m.gguf"


def _expert_record(*, role="expert", active=False):
    return {
        "model_id": "qwen2.5-coder-3b",
        "active": active,
        "role": role,
        "validation_status": "verified",
        "active_profile_id": "p-expert",
        "file_path": EXPERT_PATH,
        "context_window": 4096,
        "capabilities": ["chat", "code_generation"],
        "profiles": [{
            "profile_id": "p-expert",
            "validated": True,
            "model_path": EXPERT_PATH,
            "model_hash": MODEL_SHA,
            "ctx_size": 4096,
            "endpoint": "http://127.0.0.1:8124",
            "runtime_version": "9205 (dd7cad719)",
        }],
    }


def test_expert_is_served_from_its_own_endpoint_and_named_in_the_payload():
    seen: list[tuple[str, dict]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        seen.append((str(request.url), body))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "qwen2.5-coder-3b"}]})
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "delegated answer"}}],
                "usage": {"completion_tokens": 2},
            })
        return httpx.Response(404)

    gw = NativeInferenceGateway(
        registry=_Registry([_record(), _expert_record()]),
        transport=httpx.MockTransport(handler),
        server_url="http://127.0.0.1:8123",
    )
    res = gw.chat([{"role": "user", "content": "prove it"}],
                  expected_model_id="qwen2.5-coder-3b", max_tokens=512)

    assert res["model_id"] == "qwen2.5-coder-3b"
    assert res["text"] == "delegated answer"
    assert res["profile_id"] == "p-expert"
    assert seen, "the expert endpoint must actually be called"
    assert all(url.startswith("http://127.0.0.1:8124") for url, _ in seen), \
        "an expert call must not be sent to the primary's endpoint"
    chat_bodies = [body for url, body in seen if url.endswith("/v1/chat/completions")]
    assert chat_bodies and chat_bodies[0]["model"] == "qwen2.5-coder-3b"


def test_checksum_env_bypass_is_removed_and_bad_hash_fails_closed(tmp_path, monkeypatch):
    model_file = tmp_path / "model.gguf"
    model_file.write_bytes(b"niblit-test-model")
    monkeypatch.setenv("NIBLIT_NATIVE_VERIFY_CHECKSUM", "0")
    for bad_hash in ("deadbeef", "", "0" * 64):
        record = _record()
        record["file_path"] = str(model_file)
        record["profiles"][0]["model_path"] = str(model_file)
        record["profiles"][0]["model_hash"] = bad_hash
        gw = _gateway(_runtime, records=[record])
        with pytest.raises(InferenceError) as excinfo:
            gw.chat([{"role": "user", "content": "ping"}])
        expected = "model_checksum_mismatch" if len(bad_hash) == 64 else "model_checksum_missing"
        assert excinfo.value.code == expected, (bad_hash, excinfo.value.code)
        assert excinfo.value.status_code == 409


def test_valid_hash_verifies_and_cache_key_includes_inode():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "ready"}}],
                "usage": {"completion_tokens": 1},
            })
        return _runtime(request)

    gw = _gateway(handler)
    gw.chat([{"role": "user", "content": "ping"}])
    assert len(gw._verified) == 1
    key = next(iter(gw._verified))
    assert len(key) == 5
    assert key[1] == Path(MODEL_PATH).stat().st_ino
    assert gw._verified[key] is True


def test_a_non_expert_registered_model_is_still_refused_by_name():
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request may reach the runtime")

    gw = NativeInferenceGateway(
        registry=_Registry([_record(), _expert_record(role="primary")]),
        transport=httpx.MockTransport(handler),
        server_url="http://127.0.0.1:8123",
    )
    with pytest.raises(InferenceError) as excinfo:
        gw.chat([{"role": "user", "content": "hi"}], expected_model_id="qwen2.5-coder-3b")
    assert excinfo.value.code == "model_not_active"
    assert excinfo.value.detail["role"] == "primary"
