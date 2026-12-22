"""Bounds on trace capture: bounded inspector reads and exporter rotation."""

from __future__ import annotations

import json
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules import observability_api, telemetry


def _span(trace_id: str, span_id: str, *, name: str, start: int,
          parent: str | None = None) -> dict:
    return {
        "resource": {"attributes": {"service.name": "niblit.core"}},
        "attributes": {"http.request.method": "GET", "url.path": "/x"},
        "status": {"status_code": "OK"},
        "context": {"trace_id": trace_id, "span_id": span_id},
        "parent_id": parent,
        "name": name,
        "start_time": start,
        "end_time": start + 1_000_000,
        "padding": "x" * 80,
    }


def _write_jsonl(path: Path, spans: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        for span in spans:
            handle.write(json.dumps(span) + "\n")


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(observability_api, "guard", lambda request, **kwargs: None)
    app = FastAPI()
    app.include_router(observability_api.router)
    return TestClient(app)


def test_traces_read_bounded_tail_and_return_newest(monkeypatch, tmp_path):
    capture = tmp_path / "core.jsonl"
    spans = []
    # Old traces live far above the window; recent traces sit at the end.
    for index in range(60):
        spans.append(_span(f"0x{index + 1:032x}", f"0x{index + 1:016x}",
                           name=f"old-{index}", start=1_000 + index))
    for index in range(3):
        trace = 900 + index
        spans.append(_span(f"0x{trace:032x}", f"0x{trace:016x}",
                           name=f"new-{index}", start=50_000 + index))
    # Apart from the 3 recent spans, make the file comfortably larger than the window.
    _write_jsonl(capture, spans)
    assert capture.stat().st_size > 5_000

    monkeypatch.setenv("NIBLIT_TRACE_JSONL", str(capture))
    monkeypatch.setenv("NIBLIT_TRACE_TAIL_BYTES", "2000")
    monkeypatch.setenv("NIBLIT_TRACE_TAIL_LINES", "100")

    client = _client(monkeypatch)
    response = client.get("/telemetry/traces?limit=2")
    assert response.status_code == 200
    payload = response.json()
    assert len(payload["traces"]) == 2
    assert payload["count"] >= 2
    assert [item["root"] for item in payload["traces"]] == ["new-2", "new-1"]
    assert set(payload["traces"][0]) >= {
        "trace_id", "root", "root_service", "services", "span_count",
        "start_time", "duration_ms", "errors",
    }

    newest = payload["traces"][0]["trace_id"]
    found = client.get(f"/telemetry/traces/{newest}")
    assert found.status_code == 200
    assert found.json()["found"] is True
    assert found.json()["span_count"] == 1

    old = client.get(f"/telemetry/traces/{1:032x}")
    assert old.status_code == 200
    assert old.json()["found"] is False


def test_tail_lines_cap_is_honoured(monkeypatch, tmp_path):
    capture = tmp_path / "core.jsonl"
    spans = [_span(f"0x{index + 1:032x}", f"0x{index + 1:016x}",
                   name=f"span-{index}", start=1_000 + index) for index in range(20)]
    _write_jsonl(capture, spans)
    monkeypatch.setenv("NIBLIT_TRACE_JSONL", str(capture))
    monkeypatch.setenv("NIBLIT_TRACE_TAIL_BYTES", "1048576")
    monkeypatch.setenv("NIBLIT_TRACE_TAIL_LINES", "3")

    loaded = list(observability_api._iter_spans())
    assert len(loaded) == 3
    assert [span["name"] for span in loaded] == ["span-17", "span-18", "span-19"]


class _FakeSpan:
    def __init__(self, name: str) -> None:
        self._payload = json.dumps({"name": name})

    def to_json(self) -> str:
        return self._payload


def test_exporter_rotates_at_threshold_and_keeps_backup(tmp_path):
    path = tmp_path / "core.jsonl"
    exporter = telemetry.JsonlSpanExporter(str(path), max_bytes=120, backups=2)

    names = [f"span-{index}" for index in range(8)]
    for name in names:
        exporter.export([_FakeSpan(name)])

    backup = path.with_name("core.jsonl.1")
    assert path.exists()
    assert backup.exists()
    assert path.stat().st_size < 300

    active_names = [json.loads(line)["name"]
                    for line in path.read_text(encoding="utf-8").splitlines()]
    backup_names = [json.loads(line)["name"]
                    for line in backup.read_text(encoding="utf-8").splitlines()]
    assert active_names == names[-len(active_names):]
    assert backup_names == names[len(names) - len(active_names) - len(backup_names):
                                len(names) - len(active_names)]
    # Rotation renames; it does not truncate the previous spans away.
    assert set(active_names + backup_names) == set(names)


def test_exporter_keeps_only_configured_backups(tmp_path):
    path = tmp_path / "core.jsonl"
    exporter = telemetry.JsonlSpanExporter(str(path), max_bytes=40, backups=2)

    for index in range(30):
        exporter.export([_FakeSpan(f"s{index}")])

    assert path.exists()
    assert path.with_name("core.jsonl.1").exists()
    assert path.with_name("core.jsonl.2").exists()
    assert not path.with_name("core.jsonl.3").exists()


def test_trace_configuration_defaults_and_env_overrides(monkeypatch):
    monkeypatch.delenv("NIBLIT_TRACE_JSONL_MAX_BYTES", raising=False)
    monkeypatch.delenv("NIBLIT_TRACE_JSONL_BACKUPS", raising=False)
    monkeypatch.delenv("NIBLIT_TRACE_TAIL_BYTES", raising=False)
    monkeypatch.delenv("NIBLIT_TRACE_TAIL_LINES", raising=False)

    assert telemetry.jsonl_max_bytes() == 64 * 1024 * 1024
    assert telemetry.jsonl_backups() == 2
    assert observability_api.tail_limits() == (8 * 1024 * 1024, 20_000)

    monkeypatch.setenv("NIBLIT_TRACE_JSONL_MAX_BYTES", "1024")
    monkeypatch.setenv("NIBLIT_TRACE_JSONL_BACKUPS", "4")
    monkeypatch.setenv("NIBLIT_TRACE_TAIL_BYTES", "2048")
    monkeypatch.setenv("NIBLIT_TRACE_TAIL_LINES", "50")
    assert telemetry.jsonl_max_bytes() == 1024
    assert telemetry.jsonl_backups() == 4
    assert observability_api.tail_limits() == (2048, 50)
