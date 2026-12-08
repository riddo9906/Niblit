"""``POST /chat/stream`` must be honest about where streaming happens.

The streaming cases use a fake client that yields one SSE line per delta, which
is the exact shape ``NiblitCloudBrain.iter_chat_stream`` forwards from Cloud.
Nothing here fabricates deltas: the buffered case asserts a single final frame.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from modules import chat_stream
from modules.chat_stream import StreamTarget, stream_chat


class FakeClient:
    def __init__(self, deltas, *, delay=0.0, error=None, meta=None):
        self.deltas = list(deltas)
        self.delay = delay
        self.error = error
        self.meta = meta
        self.closed = False
        self.payloads = []
        self.yielded = 0

    async def open_chat_stream(self, payload):
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self

    async def iter_chat_stream(self, upstream):
        for delta in self.deltas:
            if self.closed:
                return
            if self.delay:
                await asyncio.sleep(self.delay)
            self.yielded += 1
            frame = {"choices": [{"delta": {"content": delta}}]}
            if self.meta is not None:
                frame["niblit_model"] = self.meta
            yield ("data: " + json.dumps(frame) + "\n").encode("utf-8")
        yield b"data: [DONE]\n"

    def close(self):
        self.closed = True


class StubRequest:
    """Minimal stand-in for Starlette's ``Request.is_disconnected``."""

    def __init__(self, disconnect_after=1):
        self.scope = {}
        self.polls = 0
        self.disconnect_after = disconnect_after

    async def is_disconnected(self):
        self.polls += 1
        return self.polls > self.disconnect_after


def collect(**kwargs):
    async def drain():
        return [chunk async for chunk in stream_chat(**kwargs)]

    return asyncio.run(drain())


def frames(chunks):
    parsed = []
    for chunk in chunks:
        body = chunk.strip()
        if not body.startswith("data:"):
            continue
        body = body[5:].strip()
        if body == "[DONE]":
            parsed.append({"type": "done_marker"})
            continue
        parsed.append(json.loads(body))
    return parsed


def target(model, client):
    return lambda requested: StreamTarget(model=model, provider="ollama_a", client=client)


def no_boom():
    raise AssertionError("the streaming path must not fall back to the sync runner")


def test_streaming_provider_emits_incremental_deltas(monkeypatch):
    fake = FakeClient(["Hel", "lo", " world"], meta={"executed_model": "qwen2.5-coder:3b"})
    monkeypatch.setattr(chat_stream, "resolve_target", target("qwen2.5-coder:3b", fake))
    monkeypatch.setattr(
        chat_stream, "build_messages",
        lambda text, ids=(): [{"role": "system", "content": "s"}, {"role": "user", "content": text}],
    )

    parsed = frames(collect(text="hi", model="qwen2.5-coder:3b", use_model=True, sync_runner=no_boom))
    tokens = [item for item in parsed if item["type"] == "token"]

    assert len(tokens) >= 2, "a streaming provider must produce more than one content frame"
    assert "".join(item["delta"] for item in tokens) == "Hello world"
    assert any(item["type"] == "status" and item["phase"] == "streaming" for item in parsed)
    assert any(item["type"] == "status" and item["phase"] == "accepted" for item in parsed)
    done = [item for item in parsed if item["type"] == "done"][-1]
    assert done["streaming"] is True
    assert done["frames"] == 3
    assert done["model"] == "qwen2.5-coder:3b"
    assert done["niblit_model"] == {"executed_model": "qwen2.5-coder:3b"}
    assert parsed[-1]["type"] == "done_marker"
    assert fake.closed is True
    assert fake.payloads and fake.payloads[0]["stream"] is True


def test_non_streaming_path_emits_one_final_content_frame(monkeypatch):
    monkeypatch.setattr(chat_stream, "resolve_target", lambda model: None)

    parsed = frames(collect(
        text="hi",
        model="niblit",
        use_model=True,
        sync_runner=lambda: {"reply": "Governed answer", "model": "niblit",
                             "niblit_model": {"executed_model": "qwen2.5-coder-3b"}},
    ))
    tokens = [item for item in parsed if item["type"] == "token"]

    assert len(tokens) == 1, "a non-streaming path must not look like a token stream"
    assert tokens[0]["delta"] == "Governed answer"
    assert tokens[0]["final"] is True
    assert any(item["type"] == "status" and item["phase"] == "governed" for item in parsed)
    done = [item for item in parsed if item["type"] == "done"][-1]
    assert done["streaming"] is False
    assert done["niblit_model"] == {"executed_model": "qwen2.5-coder-3b"}


def test_client_disconnect_cancels_and_closes_the_upstream(monkeypatch):
    fake = FakeClient(["a", "b", "c", "d", "e", "f", "g", "h"], delay=0.02)
    monkeypatch.setattr(chat_stream, "resolve_target", target("qwen2.5-coder:3b", fake))
    monkeypatch.setattr(
        chat_stream, "build_messages",
        lambda text, ids=(): [{"role": "user", "content": text}],
    )
    request = StubRequest(disconnect_after=1)

    parsed = frames(collect(
        text="hi", model="qwen2.5-coder:3b", use_model=True,
        sync_runner=no_boom, request=request, poll_interval=0.01,
    ))

    assert fake.closed is True, "a disconnect must close the provider response"
    assert fake.yielded < 8, "upstream work must stop early instead of running to completion"
    done = [item for item in parsed if item["type"] == "done"][-1]
    assert done["cancelled"] is True
    assert any(item["type"] == "status" and item["phase"] == "cancelled" for item in parsed)


def test_upstream_stream_error_is_reported(monkeypatch):
    class ErrorClient(FakeClient):
        async def iter_chat_stream(self, upstream):
            yield b'data: {"error": {"code": "model_failed", "message": "provider exploded"}}\n'
            yield b"data: [DONE]\n"

    fake = ErrorClient([])
    monkeypatch.setattr(chat_stream, "resolve_target", target("qwen2.5-coder:3b", fake))
    monkeypatch.setattr(chat_stream, "build_messages", lambda text, ids=(): [{"role": "user", "content": text}])

    parsed = frames(collect(text="hi", model="qwen2.5-coder:3b", use_model=True, sync_runner=no_boom))
    errors = [item for item in parsed if item["type"] == "error"]
    assert errors and errors[0]["code"] == "upstream_error"
    assert "provider exploded" in errors[0]["message"]
    assert [item for item in parsed if item["type"] == "done"][-1]["error"] is True


def test_unstreamable_provider_falls_back_and_says_so(monkeypatch):
    fake = FakeClient([], error=RuntimeError("cloud_unreachable:tunnel down"))
    monkeypatch.setattr(chat_stream, "resolve_target", target("qwen2.5-coder:3b", fake))
    monkeypatch.setattr(chat_stream, "build_messages", lambda text, ids=(): [{"role": "user", "content": text}])

    parsed = frames(collect(
        text="hi", model="qwen2.5-coder:3b", use_model=True,
        sync_runner=lambda: {"reply": "buffered answer"},
    ))
    assert any(item["type"] == "status" and item["phase"] == "stream_unavailable" for item in parsed)
    tokens = [item for item in parsed if item["type"] == "token"]
    assert len(tokens) == 1 and tokens[0]["final"] is True
    assert [item for item in parsed if item["type"] == "done"][-1]["streaming"] is False


def test_artifact_turn_emits_an_artifact_frame(monkeypatch):
    monkeypatch.setattr(chat_stream, "resolve_target", lambda model: None)
    artifact = {"artifact_id": "a" * 32, "filename": "cv.pdf", "size": 10,
                "sha256": "b" * 64, "expires_at": 1, "download_path": "/api/artifacts/x"}

    parsed = frames(collect(
        text="make my cv", model=None, use_model=True,
        artifact_runner=lambda text, owner: {"reply": "Rendered your CV.", "artifact": artifact},
        sync_runner=no_boom,
    ))
    artifacts = [item for item in parsed if item["type"] == "artifact"]
    assert artifacts and artifacts[0]["artifact"] == artifact
    done = [item for item in parsed if item["type"] == "done"][-1]
    assert done["artifact"] is True and done["streaming"] is False


def test_route_is_registered_and_streams_a_real_sse_response(monkeypatch):
    import server
    from fastapi.testclient import TestClient

    fake = FakeClient(["one ", "two ", "three"])
    monkeypatch.setattr(chat_stream, "resolve_target", target("qwen2.5-coder:3b", fake))
    monkeypatch.setattr(
        chat_stream, "build_messages",
        lambda text, ids=(): [{"role": "system", "content": "s"}, {"role": "user", "content": text}],
    )

    with TestClient(server.app) as client:
        with client.stream("POST", "/chat/stream",
                           json={"text": "hi", "model": "qwen2.5-coder:3b", "use_model": True}) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            body = "".join(response.iter_text())

    assert body.count('"type": "token"') >= 2
    assert '"phase": "streaming"' in body
    assert body.rstrip().endswith("[DONE]")
