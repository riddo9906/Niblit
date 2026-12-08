"""Route + usage frames and one trace per streamed turn."""
from __future__ import annotations

import asyncio
import json

import pytest

import modules.chat_stream as chat_stream


def _frames(payload: str) -> list[dict]:
    frames: list[dict] = []
    for line in payload.splitlines():
        if not line.startswith("data: "):
            continue
        body = line[len("data: "):].strip()
        if body == "[DONE]":
            continue
        frames.append(json.loads(body))
    return frames


def _run(coro):
    return asyncio.run(coro)


def _collect(**kwargs) -> str:
    async def go():
        chunks = []
        async for chunk in chat_stream.stream_chat(**kwargs):
            chunks.append(chunk)
        return "".join(chunks)

    return _run(go())


def test_route_frame_precedes_the_governed_answer_and_trace_records_it(monkeypatch):
    traces: list[dict] = []

    payload = _collect(
        text="what is 2+2?",
        model="niblit",
        use_model=False,
        sync_runner=lambda: {"reply": "four", "model": "niblit"},
        route_decider=lambda text: {"route": "native", "confidence": 0.75,
                                    "reason": "ordinary", "expert": None},
        trace_writer=traces.append,
        correlation_id="cid-42",
    )

    frames = _frames(payload)
    kinds = [f["type"] for f in frames]
    assert kinds[0] == "status"
    assert "route" in kinds
    assert kinds.index("route") < kinds.index("token")
    assert kinds.index("usage") < kinds.index("done")

    route = next(f for f in frames if f["type"] == "route")
    assert route["route"] == "native"
    assert route["confidence"] == 0.75

    usage = next(f for f in frames if f["type"] == "usage")
    assert usage["frames"] == 1
    assert usage["output_chars"] == 4

    assert len(traces) == 1
    record = traces[0]
    assert record["route"]["route"] == "native"
    assert record["answer_text"] == "four"
    assert record["outcome"] == "ok"
    assert record["correlation_id"] == "cid-42"
    assert payload.rstrip().endswith("data: [DONE]")


def test_route_decider_failure_degrades_to_an_unknown_route():
    payload = _collect(
        text="hello",
        model="niblit",
        use_model=False,
        sync_runner=lambda: {"reply": "hi"},
        route_decider=lambda text: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    route = next(f for f in _frames(payload) if f["type"] == "route")
    assert route["route"] == "unknown"
    assert route["reason"] == "RuntimeError"


def test_trace_writer_failure_never_breaks_the_stream():
    payload = _collect(
        text="hello",
        model="niblit",
        use_model=False,
        sync_runner=lambda: {"reply": "hi"},
        trace_writer=lambda record: (_ for _ in ()).throw(OSError("disk full")),
    )
    frames = _frames(payload)
    assert any(f["type"] == "done" and f.get("frames") == 1 for f in frames)


def test_error_turn_writes_a_failed_trace():
    traces: list[dict] = []
    payload = _collect(
        text="x" * 9000,
        model="niblit",
        use_model=False,
        sync_runner=lambda: {"reply": "never"},
        trace_writer=traces.append,
    )
    assert any(f["type"] == "error" and f["code"] == "request_too_large"
               for f in _frames(payload))
    assert traces[0]["outcome"] == "rejected"
    assert traces[0]["error_code"] == "request_too_large"
