"""Phase 6 hardening for ``POST /chat/stream`` without a live model.

Two fake transports cover the failure Phase 6 names: a backend killed mid-stream
must end the turn with a clean, retryable error (and bound the wait), never a
hung stream and never a splice onto the buffered path. A third check runs five
sessions concurrently to confirm one stream's frames cannot leak into another's.

No server, socket or GUI is started; the transport is a plain async iterator.
"""

from __future__ import annotations

import asyncio
import json
import time

from modules import chat_stream
from modules.chat_stream import StreamTarget, stream_chat


def _sse(delta: str) -> bytes:
    payload = {"choices": [{"delta": {"content": delta}}]}
    return ("data: " + json.dumps(payload) + "\n").encode("utf-8")


class DyingTransport:
    """Yields a few deltas, then the backend process dies."""

    def __init__(self, deltas, error: BaseException | None = None):
        self.deltas = list(deltas)
        self.error = error or ConnectionResetError("backend process died")
        self.closed = False
        self.yielded = 0

    async def open_chat_stream(self, payload):
        return self

    async def iter_chat_stream(self, upstream):
        for delta in self.deltas:
            self.yielded += 1
            yield _sse(delta)
        raise self.error

    def close(self):
        self.closed = True


class StalledTransport:
    """Yields one delta, then goes silent without ever closing."""

    def __init__(self, stall_for: float = 30.0):
        self.stall_for = stall_for
        self.closed = False

    async def open_chat_stream(self, payload):
        return self

    async def iter_chat_stream(self, upstream):
        yield _sse("partial ")
        await asyncio.sleep(self.stall_for)
        yield _sse("never delivered")

    def close(self):
        self.closed = True


def _frames(chunks):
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


def _collect_bounded(kwargs, limit: float = 5.0):
    async def drain():
        return [chunk async for chunk in stream_chat(**kwargs)]

    started = time.monotonic()
    chunks = asyncio.run(asyncio.wait_for(drain(), timeout=limit))
    return chunks, time.monotonic() - started


def _patch(monkeypatch, client, model="qwen2.5-coder:3b"):
    monkeypatch.setattr(
        chat_stream,
        "resolve_target",
        lambda requested: StreamTarget(model=model, provider="fake_transport", client=client),
    )
    monkeypatch.setattr(
        chat_stream, "build_messages",
        lambda text, ids=(): [{"role": "user", "content": text}],
    )


def _no_fallback():
    raise AssertionError("a killed stream must not fall back to the buffered path")


def test_backend_killed_mid_stream_is_a_clean_retryable_error(monkeypatch):
    transport = DyingTransport(["Hel", "lo"])
    _patch(monkeypatch, transport)
    traces: list[dict] = []

    chunks, elapsed = _collect_bounded({
        "text": "hi",
        "model": "qwen2.5-coder:3b",
        "use_model": True,
        "sync_runner": _no_fallback,
        "trace_writer": traces.append,
        "correlation_id": "killed-1",
    })
    parsed = _frames(chunks)

    assert elapsed < 5.0, "a dead backend must end the turn promptly"
    assert parsed[-1]["type"] == "done_marker", "the stream must still terminate with [DONE]"

    tokens = [item for item in parsed if item["type"] == "token"]
    assert "".join(item["delta"] for item in tokens) == "Hello"

    errors = [item for item in parsed if item["type"] == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "upstream_interrupted"
    assert errors[0]["retry"] is True
    assert errors[0]["partial"] is True, "the client keeps the text already streamed"
    assert "Retry" in errors[0]["message"]

    done = [item for item in parsed if item["type"] == "done"][-1]
    assert done["error"] is True and done["retry"] is True
    assert done["frames"] == 2

    assert transport.closed is True, "the dead response must still be closed"
    assert len(traces) == 1
    assert traces[0]["outcome"] == "failed"
    assert traces[0]["error_code"] == "upstream_interrupted"
    assert traces[0]["answer_text"] == "Hello"
    assert traces[0]["correlation_id"] == "killed-1"


def test_silent_backend_times_out_instead_of_hanging(monkeypatch):
    transport = StalledTransport(stall_for=30.0)
    _patch(monkeypatch, transport)
    traces: list[dict] = []

    chunks, elapsed = _collect_bounded({
        "text": "hi",
        "model": "qwen2.5-coder:3b",
        "use_model": True,
        "sync_runner": _no_fallback,
        "idle_timeout": 0.05,
        "trace_writer": traces.append,
    })
    parsed = _frames(chunks)

    assert elapsed < 5.0, "a silent backend must not hold the turn open"
    errors = [item for item in parsed if item["type"] == "error"]
    assert len(errors) == 1
    assert errors[0]["code"] == "upstream_timeout"
    assert errors[0]["retry"] is True
    assert errors[0]["partial"] is True

    done = [item for item in parsed if item["type"] == "done"][-1]
    assert done["error"] is True and done["frames"] == 1
    assert parsed[-1]["type"] == "done_marker"

    assert transport.closed is True
    assert traces[0]["outcome"] == "failed"
    assert traces[0]["error_code"] == "upstream_timeout"


class SessionTransport:
    """One independent fake backend per concurrent session."""

    def __init__(self, tag: str, deltas: list[str], delay: float = 0.01):
        self.tag = tag
        self.deltas = deltas
        self.delay = delay
        self.closed = False

    async def open_chat_stream(self, payload):
        return self

    async def iter_chat_stream(self, upstream):
        for delta in self.deltas:
            await asyncio.sleep(self.delay)
            yield _sse(delta)
        yield b"data: [DONE]\n"

    def close(self):
        self.closed = True


def test_five_concurrent_sessions_stream_independently(monkeypatch):
    sessions = {}
    for index in range(5):
        tag = "s%d" % index
        sessions[tag] = SessionTransport(tag, ["%s-a " % tag, "%s-b " % tag, "%s-c" % tag])

    monkeypatch.setattr(
        chat_stream,
        "resolve_target",
        lambda requested: StreamTarget(model=requested, provider="fake_transport",
                                       client=sessions[requested]),
    )
    monkeypatch.setattr(
        chat_stream, "build_messages",
        lambda text, ids=(): [{"role": "user", "content": text}],
    )

    async def run_one(tag: str):
        chunks = []
        async for chunk in stream_chat(text="question from " + tag, model=tag,
                                       use_model=True, sync_runner=_no_fallback):
            chunks.append(chunk)
        return tag, chunks

    async def run_all():
        return await asyncio.gather(*(run_one(tag) for tag in sessions))

    async def timed():
        started = time.monotonic()
        results = await asyncio.wait_for(run_all(), timeout=10.0)
        return results, time.monotonic() - started

    results, elapsed = asyncio.run(timed())

    assert elapsed < 10.0, "five concurrent streams must finish well inside the budget"
    assert {tag for tag, _ in results} == set(sessions)

    for tag, chunks in results:
        parsed = _frames(chunks)
        text = "".join(item["delta"] for item in parsed if item["type"] == "token")
        assert text == "%s-a %s-b %s-c" % (tag, tag, tag), "frames must not cross sessions"
        assert not any(item["type"] == "error" for item in parsed)
        done = [item for item in parsed if item["type"] == "done"][-1]
        assert done["streaming"] is True and done["frames"] == 3
        assert parsed[-1]["type"] == "done_marker"
        assert chunks[-1] == "data: [DONE]\n\n"
        assert sessions[tag].closed is True


class AsyncUpstream:
    """An async-response-shaped upstream whose sync close() raises (httpx does)."""

    def __init__(self):
        self.closed = False

    def close(self):
        raise RuntimeError("Cannot call `close()` on an asynchronous response")


class StalledAsyncUpstreamTransport:
    """Streams one delta, stalls, and only offers a raising sync close()."""

    def __init__(self, stall_for: float = 30.0):
        self.stall_for = stall_for
        self.upstream = AsyncUpstream()

    async def open_chat_stream(self, payload):
        return self.upstream

    async def iter_chat_stream(self, upstream):
        yield _sse("partial ")
        await asyncio.sleep(self.stall_for)
        yield _sse("never delivered")


def test_cleanup_failure_cannot_mask_the_idle_timeout(monkeypatch):
    """A raising close() must not turn a timeout into a buffered fallback.

    httpx raises RuntimeError when a sync ``close()`` is called on an async
    response. Cleanup used to let that escape, replacing ``upstream_timeout``
    with ``stream_unavailable`` and then splicing the buffered answer onto the
    partial text. The timeout must win.
    """
    transport = StalledAsyncUpstreamTransport(stall_for=30.0)
    _patch(monkeypatch, transport)
    traces: list[dict] = []

    chunks, elapsed = _collect_bounded({
        "text": "hi",
        "model": "qwen2.5-coder:3b",
        "use_model": True,
        "sync_runner": _no_fallback,
        "idle_timeout": 0.05,
        "trace_writer": traces.append,
    })
    parsed = _frames(chunks)

    assert elapsed < 5.0
    assert not any(item["type"] == "status" and item.get("phase") == "stream_unavailable"
                   for item in parsed), "cleanup must not fake a provider that cannot stream"
    assert not any(item["type"] == "error" and item["code"] == "chat_unavailable"
                   for item in parsed)
    errors = [item for item in parsed if item["type"] == "error"]
    assert len(errors) == 1 and errors[0]["code"] == "upstream_timeout"
    assert errors[0]["retry"] is True and errors[0]["partial"] is True
    assert traces[0]["error_code"] == "upstream_timeout"
