#!/usr/bin/env python3
"""Curate chat traces into SFT/DPO-ready JSONL.

Rules (plan §P4):

* only ``outcome == "ok"`` turns with a non-empty answer are kept;
* PII/secrets are redacted with the same rules the trace writer uses;
* duplicate (question, answer) pairs are dropped;
* the split is by session, never by turn, so validation cannot leak.

Nothing here trains anything; it writes ``train.jsonl``, ``val.jsonl`` and
``stats.json``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.chat_trace import (  # noqa: E402
    default_trace_dir,
    export_sft_pairs,
    read_traces,
    redact,
    session_split,
)


def _dedupe_key(record: dict) -> str:
    messages = record.get("messages") or []
    canonical = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def curate(turns: list[dict]) -> tuple[list[dict], list[dict], dict]:
    kept: list[dict] = []
    dropped = {"outcome": 0, "empty": 0, "duplicate": 0}
    seen: set[str] = set()

    for turn in turns:
        if str(turn.get("outcome") or "") != "ok":
            dropped["outcome"] += 1
            continue
        answer = str((turn.get("answer") or {}).get("text") or "").strip()
        if not answer:
            dropped["empty"] += 1
            continue
        scrubbed = redact(turn)
        (scrubbed.get("answer") or {})["text"] = redact(answer)
        pairs = export_sft_pairs([scrubbed])
        if not pairs:
            dropped["empty"] += 1
            continue
        key = _dedupe_key(pairs[0])
        if key in seen:
            dropped["duplicate"] += 1
            continue
        seen.add(key)
        kept.append(pairs[0])

    train, val = session_split(kept)
    stats = {
        "input_turns": len(turns),
        "kept": len(kept),
        "train": len(train),
        "val": len(val),
        "dropped": dropped,
        "contract": "niblit.curation/1",
    }
    return train, val, stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Curate chat traces")
    parser.add_argument("--trace-dir", default=str(default_trace_dir()))
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--train-fraction", type=float, default=0.8)
    args = parser.parse_args(argv)

    turns = list(read_traces([Path(args.trace_dir)]))
    train, val = session_split(turns)
    # curate() re-splits the curated records; use the full kept list once.
    kept_train, kept_val, stats = curate(turns)

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for name, rows in (("train", kept_train), ("val", kept_val)):
        path = out / f"{name}.jsonl"
        with open(path, "w", encoding="utf-8") as handle:
            for record in rows:
                handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    (out / "stats.json").write_text(json.dumps(stats, indent=2), encoding="utf-8")
    print(json.dumps(stats, indent=2))
    return 0 if kept_train else 2


if __name__ == "__main__":
    raise SystemExit(main())
