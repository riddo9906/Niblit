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


def test_done_frame_carries_tool_trace_and_work_cycle():
    tool_trace = [{"tool_call_id": "chat_tool_1", "tool": "runtime_status",
                   "arguments": {}, "status": "success", "duration_ms": 3.5}]
    work_cycle = {"cycle_id": "task-1", "task_id": "task-1", "cycles_run": 1,
                  "status": "completed", "stop_reason": "evidence_found",
                  "next_step": "Validate the cited source."}
    payload = _collect(
        text="What is the system status?",
        model="niblit",
        use_model=False,
        sync_runner=lambda: {"reply": "Core is ready.", "model": "niblit",
                             "tool_trace": tool_trace, "work_cycle": work_cycle},
    )
    done = next(f for f in _frames(payload) if f["type"] == "done")
    assert done["tool_trace"] == tool_trace
    assert done["work_cycle"] == work_cycle


def test_trace_writer_failure_fails_closed_and_sends_no_reply():
    payload = _collect(
        text="hello",
        model="niblit",
        use_model=False,
        sync_runner=lambda: {"reply": "hi"},
        trace_writer=lambda record: (_ for _ in ()).throw(OSError("disk full")),
    )
    frames = _frames(payload)
    assert not any(f["type"] == "token" for f in frames), "no reply frame may leave without an audit row"
    assert '"delta": "hi"' not in payload
    errors = [f for f in frames if f["type"] == "error"]
    assert errors and errors[-1]["code"] == "chat_audit_unavailable"
    done = [f for f in frames if f["type"] == "done"]
    assert done and done[-1].get("error") is True and done[-1].get("frames") == 0


def test_streaming_trace_writer_failure_holds_back_every_token(monkeypatch):
    async def iterator():
        for delta in ("one ", "two ", "three"):
            yield ('data: {"choices": [{"delta": {"content": "%s"}}]}\n' % delta).encode()
        yield b"data: [DONE]\n"

    async def open_stream(payload):
        return object()

    class FakeClient:
        async def open_chat_stream(self, payload):
            return await open_stream(payload)

        async def iter_chat_stream(self, upstream):
            async for line in iterator():
                yield line

        def close(self):
            return None

    fake = FakeClient()
    monkeypatch.setattr(chat_stream, "resolve_target",
                        lambda requested: chat_stream.StreamTarget(
                            model="qwen2.5-coder:3b", provider="fake", client=fake))
    monkeypatch.setattr(chat_stream, "build_messages",
                        lambda text, ids=(): [{"role": "user", "content": text}])
    payload = _collect(
        text="hi",
        model="qwen2.5-coder:3b",
        use_model=True,
        sync_runner=lambda: {"reply": "never"},
        trace_writer=lambda record: (_ for _ in ()).throw(OSError("disk full")),
    )
    frames = _frames(payload)
    assert not any(f["type"] == "token" for f in frames)
    assert "one " not in payload and "two " not in payload and "three" not in payload
    errors = [f for f in frames if f["type"] == "error"]
    assert errors and errors[-1]["code"] == "chat_audit_unavailable"


def test_stream_endpoint_fails_closed_when_audit_is_unavailable(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import server
    import modules.capability_registry as capability_registry

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_CHAT_TRACE_DIR", str(tmp_path / "traces"))
    monkeypatch.delenv("NIBLIT_SHARED_ADMISSION", raising=False)
    capability_registry.reset_capability_registry()
    monkeypatch.setattr(server, "_chat_sync",
                        lambda body, **kwargs: {"reply": "unaudited",
                                                "model": "qwen-test", "source": "chat"})
    monkeypatch.setattr(capability_registry, "audit_chat_turn",
                        lambda turn: (_ for _ in ()).throw(OSError("audit store unavailable")))
    try:
        with TestClient(server.app) as client:
            with client.stream("POST", "/chat/stream", json={
                "text": "what is 2+2?",
                "model": "niblit",
                "use_model": False,
                "request_id": "d" * 32,
            }) as response:
                assert response.status_code == 200
                body = "".join(response.iter_text())
    finally:
        try:
            capability_registry.get_capability_registry().flush_audit(timeout=2.0)
        except Exception:
            pass
        capability_registry.reset_capability_registry()
    frames = _frames(body)
    assert not any(f["type"] == "token" for f in frames), "reply must not be sent without audit"
    assert "unaudited" not in body
    errors = [f for f in frames if f["type"] == "error"]
    assert errors and errors[-1]["code"] == "chat_audit_unavailable"
    done = [f for f in frames if f["type"] == "done"]
    assert done and done[-1].get("error") is True
    db_path = tmp_path / "capability_registry.db"
    if db_path.exists():
        import sqlite3

        connection = sqlite3.connect(str(db_path))
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM audit_events WHERE event='core.chat.turn'"
            ).fetchone()[0]
        finally:
            connection.close()
        assert count == 0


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
