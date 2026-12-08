"""The native SSE seam: routing, one trace id, and the expert selector.

These are the contracts the live HTTP gate relies on, tested without a server:

* a request-supplied ``trace_id`` appears on the frames and in the stored turn;
* ``model="native"`` resolves to the Core gateway, not Cloud;
* the gateway's blocking generator is bridged to SSE deltas and is cancelled;
* ``/api/v1/inference/chat`` forwards ``expected_model_id`` to the gateway.
"""

from __future__ import annotations

import asyncio
import json

from modules import chat_stream
from modules.chat_stream import NativeGatewayClient, StreamTarget, resolve_target, stream_chat


def _sse(delta: str) -> bytes:
    return ("data: " + json.dumps({"choices": [{"delta": {"content": delta}}]}) + "\n").encode()


class _Client:
    def __init__(self, deltas=("Hel", "lo")):
        self.deltas = list(deltas)

    async def open_chat_stream(self, payload):
        return self

    async def iter_chat_stream(self, upstream):
        for delta in self.deltas:
            yield _sse(delta)
        yield b"data: [DONE]\n"


def _frames(chunks):
    out = []
    for chunk in chunks:
        body = chunk.strip()
        if not body.startswith("data:"):
            continue
        body = body[5:].strip()
        out.append({"type": "done_marker"} if body == "[DONE]" else json.loads(body))
    return out


def test_trace_id_travels_from_the_request_into_frames_and_the_trace(monkeypatch):
    monkeypatch.setattr(chat_stream, "resolve_target",
                        lambda model: StreamTarget(model=model, provider="fake", client=_Client()))
    monkeypatch.setattr(chat_stream, "build_messages",
                        lambda text, ids=(): [{"role": "user", "content": text}])
    traces: list[dict] = []

    chunks = asyncio.run(_collect({
        "text": "hi", "model": "native", "use_model": True,
        "trace_writer": traces.append, "trace_id": "turn-abc",
        "route_decider": lambda text: {"contract": "niblit.route/1", "route": "native",
                                       "confidence": 0.75, "reason": "ordinary", "expert": None},
    }))
    parsed = _frames(chunks)

    carrying = [f for f in parsed if f.get("trace_id")]
    assert carrying, "frames must carry the turn id"
    assert {f["trace_id"] for f in carrying} == {"turn-abc"}
    accepted = next(f for f in parsed if f["type"] == "status" and f["phase"] == "accepted")
    route = next(f for f in parsed if f["type"] == "route")
    done = next(f for f in parsed if f["type"] == "done")
    assert accepted["trace_id"] == route["trace_id"] == done["trace_id"] == "turn-abc"

    assert len(traces) == 1
    assert traces[0]["trace_id"] == "turn-abc"
    assert traces[0]["answer_text"] == "Hello"


async def _collect(kwargs):
    return [chunk async for chunk in stream_chat(**kwargs)]


def test_native_alias_resolves_to_the_core_gateway(monkeypatch):
    calls: list[str] = []

    def fake_gateway():
        calls.append("created")
        return object()

    monkeypatch.setattr("modules.native_inference_gateway.get_native_inference_gateway",
                        fake_gateway)
    target = resolve_target("native")
    assert target is not None and target.provider == "native_llm"
    assert calls == ["created"]
    assert resolve_target("") is None, "the default id must keep its existing route"
    assert resolve_target("niblit") is None


def test_native_gateway_events_become_sse_deltas_and_metadata():
    class _Gateway:
        def __init__(self):
            self.kwargs = {}

        def stream_chat(self, messages, **kwargs):
            self.kwargs = kwargs
            events = [
                {"event": "start", "model_id": "qwen2.5-0.5b"},
                {"event": "delta", "text": "one "},
                {"event": "delta", "text": "two"},
                {"event": "done", "model_id": "qwen2.5-0.5b",
                 "profile_id": "p1", "provider": "local_llama_cpp"},
            ]
            yield from events

    gateway = _Gateway()
    client = NativeGatewayClient()
    client.gateway = gateway

    async def run():
        upstream = await client.open_chat_stream({
            "messages": [{"role": "user", "content": "hi"}],
            "max_tokens": 64, "temperature": 0.1,
        })
        lines = [line async for line in client.iter_chat_stream(upstream)]
        upstream["thread"].join(timeout=5)
        return lines, upstream

    lines, upstream = asyncio.run(run())
    text = "".join(json.loads(line[6:])["choices"][0]["delta"]["content"]
                   for line in (l.decode().strip() for l in lines)
                   if line.startswith("data: {") and "choices" in line)
    assert text == "one two"
    metadata = next(json.loads(line[6:])["niblit_model"]
                    for line in (l.decode().strip() for l in lines)
                    if line.startswith("data: {") and "niblit_model" in line)
    assert metadata["model_id"] == "qwen2.5-0.5b"
    assert metadata["provider"] == "native_llm"
    assert lines[-1] == b"data: [DONE]\n"
    assert upstream["cancel"].is_set(), "closing the route must cancel the gateway"


def test_inference_api_forwards_the_expert_selector(monkeypatch):
    import modules.native_llm_api as api

    seen: dict = {}

    class _Gateway:
        def chat(self, messages, **kwargs):
            seen.update(kwargs)
            seen["messages"] = messages
            return {"text": "expert answer", "model_id": kwargs.get("expected_model_id")}

    monkeypatch.setattr(api, "guard", lambda request, mutation=False: None)
    monkeypatch.setattr(api, "get_native_inference_gateway", lambda: _Gateway())

    body = api.ChatBody(messages=[{"role": "user", "content": "prove it"}],
                        expected_model_id="qwen2.5-coder-3b")
    result = api.api_inference_chat(body, request=object())

    assert result["text"] == "expert answer"
    assert seen["expected_model_id"] == "qwen2.5-coder-3b"
    assert seen["messages"] == [{"role": "user", "content": "prove it"}]
