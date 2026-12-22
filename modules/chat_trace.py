"""``modules/chat_trace.py`` — one durable record per chat turn, and replay.

A trace is the training/audit artefact for a turn: the exact messages the
assembler produced, the route that was chosen, the model binding that answered,
the budget report, tool events and the outcome. It is written as JSONL so a
turn can be replayed, diffed and curated into SFT data without touching any
service.

Contract: ``niblit.chat-trace/1``.

Design rules:

* append-only JSONL, one file per UTC day, fsync'd on write;
* obvious secrets are redacted before anything is stored;
* the record is built only from values the caller already had — this module
  never calls a model and never reads memory;
* replay is deterministic by construction: the stored messages are re-sent
  unchanged, and only the route and answer hash are compared.

CLI::

    python -m modules.chat_trace list  --dir traces
    python -m modules.chat_trace show  --dir traces --id <trace_id>
    python -m modules.chat_trace split --dir traces --out-dir curated
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Sequence

CONTRACT = "niblit.chat-trace/1"

#: Fields compared when a replay is diffed against its stored turn.
DIFF_FIELDS = ("route.route", "model.model_id", "answer.text_hash", "outcome")


def default_trace_dir() -> Path:
    explicit = os.getenv("NIBLIT_CHAT_TRACE_DIR")
    if explicit:
        return Path(explicit)
    data_dir = Path(os.getenv("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "runtime" / "r21-data"))
    return data_dir / "chat_traces"


_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "[redacted-key]"),
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-]{8,}"), r"\1 [redacted-token]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|token|secret|password|passwd)\b(\s*[:=]\s*)"
            r"[\"']?[^\s\"',;]{4,}"
        ),
        r"\1\2[redacted]",
    ),
    (re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b"), "[redacted-email]"),
    (re.compile(r"\b(?:\+?\d[\s\-]?){9,15}\b"), "[redacted-number]"),
)


def redact(value: Any) -> Any:
    """Return *value* with obvious secrets masked (recursively for containers)."""
    if isinstance(value, str):
        text = value
        for pattern, replacement in _SECRET_PATTERNS:
            text = pattern.sub(replacement, text)
        return text
    if isinstance(value, Mapping):
        return {str(k): redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    return value


def text_hash(text: str) -> str:
    return hashlib.sha256(str(text or "").encode("utf-8")).hexdigest()


def messages_hash(messages: Sequence[Mapping[str, Any]]) -> str:
    canonical = json.dumps(
        [{"role": str(m.get("role", "")), "content": str(m.get("content", ""))} for m in messages],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _clean_messages(messages: Iterable[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    clean: list[dict[str, str]] = []
    for message in messages or ():
        if not isinstance(message, Mapping):
            continue
        role = str(message.get("role") or "user").strip()[:32] or "user"
        content = str(message.get("content") or "")
        clean.append({"role": role, "content": content})
    return clean


def build_turn(
    *,
    request_text: str,
    messages: Sequence[Mapping[str, Any]],
    session_id: str = "",
    correlation_id: str = "",
    route: Mapping[str, Any] | None = None,
    model: Mapping[str, Any] | None = None,
    budget_report: Mapping[str, Any] | None = None,
    persona_version: str = "",
    answer_text: str = "",
    tokens: Mapping[str, Any] | None = None,
    frames: int = 0,
    tool_events: Iterable[Mapping[str, Any]] = (),
    delegations: Iterable[Mapping[str, Any]] = (),
    outcome: str = "ok",
    error_code: str = "",
    duration_ms: float = 0.0,
    trace_id: str = "",
    work_cycle: Mapping[str, Any] | None = None,
    clock: Callable[[], float] = time.time,
) -> dict[str, Any]:
    """Build the canonical turn record (unredacted; ``TraceWriter`` redacts).

    ``trace_id`` is accepted from the caller so the id a client sent on the
    request is the id in the stored turn and in the frames it receives.
    """
    clean = _clean_messages(messages)
    text = str(answer_text or "")
    turn = {
        "contract": CONTRACT,
        "trace_id": str(trace_id or "").strip() or uuid.uuid4().hex,
        "correlation_id": str(correlation_id or ""),
        "session_id": str(session_id or ""),
        "ts": float(clock()),
        "request": {
            "text": str(request_text or ""),
            "chars": len(str(request_text or "")),
            "messages": clean,
            "messages_hash": messages_hash(clean),
        },
        "assembler": {
            "persona_version": str(persona_version or ""),
            "budget_report": dict(budget_report or {}),
            "message_count": len(clean),
        },
        "route": dict(route or {}),
        "model": dict(model or {}),
        "answer": {
            "text": text,
            "chars": len(text),
            "text_hash": text_hash(text),
            "tokens": dict(tokens or {}),
        },
        "frames": int(frames),
        "tool_events": [dict(e) for e in tool_events or ()],
        "delegations": [dict(d) for d in delegations or ()],
        "outcome": str(outcome or "ok"),
        "error_code": str(error_code or ""),
        "duration_ms": round(float(duration_ms or 0.0), 2),
    }
    if work_cycle:
        turn["work_cycle"] = dict(work_cycle)
    return turn


class TraceWriter:
    """Append-only JSONL writer, one file per UTC day."""

    def __init__(
        self,
        directory: str | Path | None = None,
        *,
        max_text_chars: int = 20_000,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.directory = Path(directory) if directory else default_trace_dir()
        self.max_text_chars = max(256, int(max_text_chars))
        self._clock = clock
        self._lock = threading.Lock()

    def path_for(self, ts: float | None = None) -> Path:
        stamp = time.strftime("%Y-%m-%d", time.gmtime(ts if ts is not None else self._clock()))
        return self.directory / f"traces-{stamp}.jsonl"

    def _trim(self, value: Any) -> Any:
        if isinstance(value, str):
            return value[: self.max_text_chars]
        if isinstance(value, Mapping):
            return {str(k): self._trim(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self._trim(v) for v in value]
        return value

    def write(self, turn: Mapping[str, Any]) -> Path:
        """Persist one turn, redacted and trimmed; returns the file written."""
        record = self._trim(redact(dict(turn)))
        record.setdefault("contract", CONTRACT)
        record.setdefault("trace_id", uuid.uuid4().hex)
        record.setdefault("ts", self._clock())
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.path_for(float(record["ts"]))
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(line + "\n")
                handle.flush()
                os.fsync(handle.fileno())
        return path


def read_traces(paths: Iterable[str | Path]) -> Iterator[dict[str, Any]]:
    """Yield every parseable turn from *paths* (files or directories)."""
    for raw in paths:
        path = Path(raw)
        files = sorted(path.glob("*.jsonl")) if path.is_dir() else [path]
        for file in files:
            try:
                lines = file.read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    turn = json.loads(line)
                except ValueError:
                    continue
                if isinstance(turn, dict):
                    yield turn


def find_trace(paths: Iterable[str | Path], trace_id: str) -> dict[str, Any] | None:
    for turn in read_traces(paths):
        if str(turn.get("trace_id")) == str(trace_id):
            return turn
    return None


def _field(turn: Mapping[str, Any], dotted: str) -> Any:
    value: Any = turn
    for part in dotted.split("."):
        if not isinstance(value, Mapping):
            return None
        value = value.get(part)
    return value


def diff_turns(
    stored: Mapping[str, Any],
    fresh: Mapping[str, Any],
    *,
    fields: Sequence[str] = DIFF_FIELDS,
) -> dict[str, dict[str, Any]]:
    """Return ``{field: {"stored": …, "fresh": …}}`` for each differing field."""
    differences: dict[str, dict[str, Any]] = {}
    for field in fields:
        before = _field(stored, field)
        after = _field(fresh, field)
        if before != after:
            differences[field] = {"stored": before, "fresh": after}
    return differences


def replay(
    turn: Mapping[str, Any],
    runner: Callable[[list[dict[str, str]]], Mapping[str, Any]],
) -> dict[str, Any]:
    """Re-send a stored turn through *runner* and diff the outcome.

    ``runner`` receives the stored messages verbatim and returns a mapping with
    optional ``text``, ``route``, ``model_id`` and ``outcome`` keys. The result
    is a fresh turn plus the field-level diff, never a rewritten history.
    """
    messages = _clean_messages((turn.get("request") or {}).get("messages") or [])
    started = time.monotonic()
    fresh_result = dict(runner(messages) or {})
    fresh = build_turn(
        request_text=str((turn.get("request") or {}).get("text") or ""),
        messages=messages,
        session_id=str(turn.get("session_id") or ""),
        correlation_id=str(turn.get("correlation_id") or ""),
        route=fresh_result.get("route") or {},
        model={"model_id": fresh_result.get("model_id", "")},
        answer_text=str(fresh_result.get("text") or ""),
        tokens=fresh_result.get("tokens") or {},
        outcome=str(fresh_result.get("outcome") or "ok"),
        duration_ms=(time.monotonic() - started) * 1000.0,
    )
    differences = diff_turns(turn, fresh)
    return {
        "contract": f"{CONTRACT}+replay",
        "trace_id": str(turn.get("trace_id") or ""),
        "stored_messages_hash": str((turn.get("request") or {}).get("messages_hash") or ""),
        "replayed_messages_hash": fresh["request"]["messages_hash"],
        "messages_identical": fresh["request"]["messages_hash"]
        == (turn.get("request") or {}).get("messages_hash"),
        "fresh": fresh,
        "diff": differences,
        "deterministic": not differences,
    }


def session_split(
    turns: Iterable[Mapping[str, Any]],
    *,
    train_fraction: float = 0.8,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Split by session (never by turn) so validation cannot leak.

    Sessions are ordered deterministically (by id) and the first
    ``train_fraction`` go to training.
    """
    groups: dict[str, list[dict[str, Any]]] = {}
    for turn in turns:
        key = str(turn.get("session_id") or turn.get("trace_id") or "")
        groups.setdefault(key, []).append(dict(turn))
    ordered = [groups[key] for key in sorted(groups)]
    if len(ordered) <= 1:
        return [t for group in ordered for t in group], []
    cut = max(1, min(len(ordered) - 1, int(round(len(ordered) * train_fraction))))
    train = [t for group in ordered[:cut] for t in group]
    val = [t for group in ordered[cut:] for t in group]
    return train, val


def export_sft_pairs(turns: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Turn traces into ``{"messages": [...]}`` records for SFT training."""
    records: list[dict[str, Any]] = []
    for turn in turns:
        answer = str((turn.get("answer") or {}).get("text") or "").strip()
        messages = list((turn.get("request") or {}).get("messages") or [])
        if not answer or not messages:
            continue
        records.append({
            "messages": messages + [{"role": "assistant", "content": answer}],
            "trace_id": turn.get("trace_id"),
            "session_id": turn.get("session_id"),
        })
    return records


def _cli(argv: Sequence[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Chat trace tooling")
    parser.add_argument("command", choices=("list", "show", "split", "stats"))
    parser.add_argument("--dir", default=str(default_trace_dir()))
    parser.add_argument("--id", default="")
    parser.add_argument("--out-dir", default="")
    args = parser.parse_args(list(argv) if argv is not None else None)
    directory = Path(args.dir)
    turns = list(read_traces([directory]))

    if args.command == "list":
        for turn in turns:
            print(json.dumps({
                "trace_id": turn.get("trace_id"),
                "session_id": turn.get("session_id"),
                "route": (turn.get("route") or {}).get("route"),
                "outcome": turn.get("outcome"),
                "ts": turn.get("ts"),
            }))
        print(f"{len(turns)} turn(s) in {directory}")
        return 0
    if args.command == "show":
        turn = find_trace([directory], args.id)
        if turn is None:
            print(f"trace {args.id!r} not found in {directory}")
            return 1
        print(json.dumps(turn, indent=2, ensure_ascii=False))
        return 0
    if args.command == "stats":
        total = len(turns)
        delegated = sum(1 for t in turns if (t.get("route") or {}).get("route") == "expert")
        failed = sum(1 for t in turns if t.get("outcome") != "ok")
        print(json.dumps({"turns": total, "delegated": delegated,
                          "delegation_rate": round(delegated / total, 4) if total else 0.0,
                          "failed": failed}, indent=2))
        return 0

    train, val = session_split(turns)
    out = Path(args.out_dir or (directory / "curated"))
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("train", train), ("val", val)):
        path = out / f"{name}.jsonl"
        with open(path, "w", encoding="utf-8") as handle:
            for record in export_sft_pairs(rows):
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
        print(f"{name}: {len(rows)} turn(s) -> {path}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli())
