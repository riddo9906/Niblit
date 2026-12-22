"""Tests for the bounded memory event list (runaway snapshot fix)."""

from niblit_memory import _event_cap, _trim_events


def test_event_cap_env(monkeypatch):
    monkeypatch.setenv("NIBLIT_MEMORY_MAX_EVENTS", "250")
    assert _event_cap() == 250
    monkeypatch.setenv("NIBLIT_MEMORY_MAX_EVENTS", "not-a-number")
    assert _event_cap() == 2000
    monkeypatch.setenv("NIBLIT_MEMORY_MAX_EVENTS", "5")
    assert _event_cap() == 10


def test_trim_events_keeps_newest(monkeypatch):
    monkeypatch.setenv("NIBLIT_MEMORY_MAX_EVENTS", "10")
    data = {"events": list(range(50)), "facts": ["keep"]}
    removed = _trim_events(data)
    assert removed == 40
    assert data["events"] == list(range(40, 50))
    assert data["facts"] == ["keep"]


def test_trim_events_noop_when_small(monkeypatch):
    monkeypatch.setenv("NIBLIT_MEMORY_MAX_EVENTS", "100")
    data = {"events": list(range(20))}
    assert _trim_events(data) == 0
    assert len(data["events"]) == 20
    assert _trim_events({}) == 0
    assert _trim_events({"events": "bad"}) == 0
