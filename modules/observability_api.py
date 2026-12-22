"""Cross-pillar trace inspection and telemetry status (Core-owned).

The inspector reads the spans this deployment actually emitted. It does not
invent a trace: if no exporter is configured, it says so, and if a trace has
spans from only one pillar it reports only that pillar. This is what makes an
"end-to-end trace" claim checkable rather than asserted.

Capture is newline-delimited JSON written by the OTel SDK (see
`modules.telemetry`); the directory is the parent of `NIBLIT_TRACE_JSONL` and
every `*.jsonl` file in it belongs to one pillar process.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Iterable

from fastapi import APIRouter, Query, Request

from modules import telemetry
from modules.control_api import guard

router = APIRouter(prefix="/telemetry", tags=["telemetry"])

SERVICE_ALIASES = {"niblit.core": "core", "niblit-lean-analysis": "lean",
                   "niblit-cloud": "cloud", "niblit.lean.analysis": "lean"}

# A capture file can be hundreds of MB in older deployments. The inspector
# reads only a bounded window from the end of each file so every request is
# fast and memory stays small.
DEFAULT_TAIL_BYTES = 8 * 1024 * 1024
DEFAULT_TAIL_LINES = 20_000


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def tail_limits() -> tuple[int, int]:
    """Maximum bytes and lines read from the end of each capture file."""
    return (_env_int("NIBLIT_TRACE_TAIL_BYTES", DEFAULT_TAIL_BYTES),
            _env_int("NIBLIT_TRACE_TAIL_LINES", DEFAULT_TAIL_LINES))


def capture_dir() -> Path | None:
    path = telemetry.capture_path()
    return Path(path).parent if path else None


def _read_tail_lines(path: Path, max_bytes: int, max_lines: int) -> list[str]:
    """Read at most ``max_bytes`` from the end of ``path`` without loading it all."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - max_bytes)
            prefix_byte = b""
            if start > 0:
                handle.seek(start - 1)
                prefix_byte = handle.read(1)
            handle.seek(start)
            data = handle.read(size - start)
    except OSError:
        return []
    lines = data.splitlines()
    if start > 0 and prefix_byte != b"\n" and lines:
        lines = lines[1:]  # the first line may start before the byte window
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
    return [line.strip().decode("utf-8", errors="replace")
            for line in lines if line.strip()]


def _iter_spans() -> Iterable[dict[str, Any]]:
    directory = capture_dir()
    if directory is None or not directory.is_dir():
        return []
    max_bytes, max_lines = tail_limits()
    spans: list[dict[str, Any]] = []
    for file in sorted(directory.glob("*.jsonl")):
        for line in _read_tail_lines(file, max_bytes, max_lines):
            try:
                spans.append(json.loads(line))
            except ValueError:
                continue
    return spans


def _service(span: dict[str, Any]) -> str:
    resource = span.get("resource") or {}
    attributes = resource.get("attributes") or {}
    name = attributes.get("service.name") or "unknown"
    return SERVICE_ALIASES.get(name, name)


def _duration_ms(span: dict[str, Any]) -> float:
    start = span.get("start_time")
    end = span.get("end_time")
    try:
        return round((int(end) - int(start)) / 1_000_000, 2)
    except (TypeError, ValueError):
        return 0.0


def _normalise(span: dict[str, Any]) -> dict[str, Any]:
    attributes = span.get("attributes") or {}
    status = span.get("status") or {}
    context = span.get("context") or {}
    return {
        "trace_id": _hex(context.get("trace_id")),
        "span_id": _hex(context.get("span_id")),
        "parent_id": _hex(span.get("parent_id")) or None,
        "name": span.get("name") or "",
        "service": _service(span),
        "start_time": span.get("start_time"),
        "end_time": span.get("end_time"),
        "duration_ms": _duration_ms(span),
        "status": status.get("status_code") or "UNSET",
        "attributes": {"http.request.method": attributes.get("http.request.method"),
                       "url.path": attributes.get("url.path"),
                       "niblit.pillar": attributes.get("niblit.pillar"),
                       "niblit.research_id": attributes.get("niblit.research_id"),
                       "niblit.model_id": attributes.get("niblit.model_id")},
    }


def _hex(value: Any) -> str:
    """OTel JSON writes ids as `0x…`; callers and Core records use plain hex."""
    if not value:
        return ""
    text = str(value)
    return text[2:] if text.startswith("0x") else text


@router.get("/status")
def status(request: Request) -> dict[str, Any]:
    guard(request)
    directory = capture_dir()
    files: list[dict[str, Any]] = []
    if directory is not None and directory.is_dir():
        for file in sorted(directory.glob("*.jsonl")):
            try:
                files.append({"file": file.name, "bytes": file.stat().st_size})
            except OSError:
                continue
    return {
        "core": telemetry.telemetry_status(),
        "capture_directory": str(directory) if directory else None,
        "capture_files": files,
        "propagation": "w3c-tracecontext",
        "services_expected": ["core", "lean", "cloud", "desktop"],
        "note": "a pillar appears in a trace only if it actually emitted spans",
    }


@router.get("/traces")
def traces(request: Request, limit: int = Query(default=20, ge=1, le=200)) -> dict[str, Any]:
    guard(request)
    spans = [_normalise(span) for span in _iter_spans()]
    grouped: dict[str, list[dict[str, Any]]] = {}
    for span in spans:
        if span["trace_id"]:
            grouped.setdefault(span["trace_id"], []).append(span)
    summaries = []
    for trace_id, items in grouped.items():
        ordered = sorted(items, key=lambda span: (span["start_time"] or 0, span["span_id"]))
        root = ordered[0]
        summaries.append({
            "trace_id": trace_id,
            "root": root["name"],
            "root_service": root["service"],
            "services": sorted({span["service"] for span in ordered}),
            "span_count": len(ordered),
            "start_time": root["start_time"],
            "duration_ms": round(max((span["duration_ms"] for span in ordered), default=0.0), 2),
            "errors": sum(1 for span in ordered if span["status"] == "ERROR"),
        })
    summaries.sort(key=lambda item: item["start_time"] or 0, reverse=True)
    return {"count": len(summaries), "traces": summaries[:limit]}


@router.get("/traces/{trace_id}")
def trace(trace_id: str, request: Request) -> dict[str, Any]:
    guard(request)
    wanted = trace_id[2:] if trace_id.startswith("0x") else trace_id
    spans = [_normalise(span) for span in _iter_spans() if
             _hex((span.get("context") or {}).get("trace_id")) == wanted]
    if not spans:
        return {"trace_id": trace_id, "found": False, "spans": [], "span_count": 0,
                "reason": "no captured spans for this trace id"}
    spans.sort(key=lambda span: (span["start_time"] or 0, span["span_id"]))
    by_id = {span["span_id"]: span for span in spans}
    for span in spans:
        depth = 0
        parent = span["parent_id"]
        seen: set[str] = set()
        while parent and parent in by_id and parent not in seen:
            seen.add(parent)
            depth += 1
            parent = by_id[parent]["parent_id"]
        span["depth"] = depth
    return {
        "trace_id": trace_id,
        "found": True,
        "span_count": len(spans),
        "services": sorted({span["service"] for span in spans}),
        "duration_ms": round(max((span["duration_ms"] for span in spans), default=0.0), 2),
        "errors": [span["span_id"] for span in spans if span["status"] == "ERROR"],
        "spans": spans,
        "capture_directory": str(capture_dir()) if capture_dir() else None,
    }


__all__ = ["capture_dir", "router"]
