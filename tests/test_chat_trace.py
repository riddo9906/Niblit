"""Tests for ``modules.chat_trace`` — trace writer, replay and session split."""
from __future__ import annotations

import json

from modules.chat_trace import (
    TraceWriter,
    build_turn,
    export_sft_pairs,
    find_trace,
    read_traces,
    replay,
    session_split,
)


def _turn(session="s1", text="hello", answer="hi there", route="native"):
    return build_turn(
        request_text=text,
        messages=[{"role": "system", "content": "persona"},
                  {"role": "user", "content": text}],
        session_id=session,
        correlation_id="cid-" + session,
        route={"route": route, "confidence": 0.8, "reason": "test", "expert": None},
        model={"model_id": "qwen2.5-0.5b"},
        answer_text=answer,
        outcome="ok",
    )


def test_writer_roundtrip_and_secret_redaction(tmp_path):
    writer = TraceWriter(tmp_path)
    turn = _turn(text="my key is sk-abcdefghijklmnop and email a@b.co")
    turn["answer"]["text"] = "token=supersecret1"
    path = writer.write(turn)

    assert path.parent == tmp_path
    assert path.name.startswith("traces-")
    stored = list(read_traces([tmp_path]))
    assert len(stored) == 1
    record = stored[0]
    assert record["contract"] == "niblit.chat-trace/1"
    assert "sk-abcdefghijklmnop" not in json.dumps(record)
    assert "a@b.co" not in json.dumps(record)
    assert "supersecret1" not in json.dumps(record)
    assert record["trace_id"] == turn["trace_id"]


def test_find_trace_and_replay_is_deterministic(tmp_path):
    writer = TraceWriter(tmp_path)
    turn = _turn()
    writer.write(turn)

    found = find_trace([tmp_path], turn["trace_id"])
    assert found is not None

    def echo(messages):
        return {"text": "hi there", "route": {"route": "native"}, "model_id": "qwen2.5-0.5b"}

    result = replay(found, echo)
    assert result["deterministic"] is True
    assert result["messages_identical"] is True
    assert result["diff"] == {}


def test_replay_reports_a_changed_answer(tmp_path):
    writer = TraceWriter(tmp_path)
    turn = _turn()
    writer.write(turn)
    found = find_trace([tmp_path], turn["trace_id"])

    result = replay(found, lambda messages: {
        "text": "a different answer",
        "route": {"route": "expert"},
        "model_id": "qwen2.5-0.5b",
    })
    assert result["deterministic"] is False
    assert "answer.text_hash" in result["diff"]
    assert "route.route" in result["diff"]
    assert result["diff"]["route.route"] == {"stored": "native", "fresh": "expert"}


def test_session_split_never_splits_a_session_across_sets():
    turns = [_turn(session=f"s{i}") for i in range(5) for _ in range(3)]
    train, val = session_split(turns, train_fraction=0.6)
    train_sessions = {t["session_id"] for t in train}
    val_sessions = {t["session_id"] for t in val}
    assert train_sessions.isdisjoint(val_sessions)
    assert len(train) + len(val) == len(turns)
    assert val, "a validation split must exist when more than one session is present"
    # deterministic: same input, same split
    assert session_split(turns, train_fraction=0.6) == (train, val)


def test_export_sft_pairs_appends_the_answer():
    pairs = export_sft_pairs([_turn()])
    assert len(pairs) == 1
    messages = pairs[0]["messages"]
    assert messages[-1] == {"role": "assistant", "content": "hi there"}
    assert messages[0]["role"] == "system"
