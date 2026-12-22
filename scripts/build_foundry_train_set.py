"""Build a training set from Niblit's own documents, disjoint from the eval set.

Disjoint two ways, because one is not enough:

- no source file that the held-out set used is read at all, so a section of the
  same document cannot leak into training;
- every candidate sentence is normalised and compared against the held-out
  texts, so a copied line in another file is still refused.

This is deliberately a different script from the eval builder. A training set
and an evaluation set that come from one shared function will eventually be
built with one shared mistake.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterable, List

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.build_foundry_eval_set import REPO_ROOT, _collect_files, _normalise, _sentences

DEFAULT_SOURCES = ("docs/*.md", "docs/architecture/*.md", "docs/code-atlas/*.md", "tests/*.md")
SEED = 20261213


def _read_texts(path: Path) -> List[str]:
    texts: List[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        value = payload.get("text") if isinstance(payload, dict) else None
        if isinstance(value, str):
            texts.append(value)
    return texts


def _read_sources(path: Path) -> set[str]:
    sources: set[str] = set()
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:
            continue
        source = payload.get("source") if isinstance(payload, dict) else None
        if isinstance(source, str):
            sources.add(source)
    return sources


def build(eval_path: Path, out: Path, count: int, sources: Iterable[str]) -> Dict[str, Any]:
    eval_texts = {_normalise(text) for text in _read_texts(eval_path)}
    eval_sources = _read_sources(eval_path)

    candidates: List[Dict[str, Any]] = []
    skipped_sources = 0
    for path in _collect_files(sources):
        relative = str(path.relative_to(REPO_ROOT)).replace("\\", "/")
        if relative in eval_sources:
            skipped_sources += 1
            continue
        candidates.extend(_sentences(path))

    chosen: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for candidate in candidates:
        key = _normalise(candidate["text"])
        if not key or key in seen or key in eval_texts:
            continue
        seen.add(key)
        candidate["id"] = "train-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        chosen.append(candidate)

    random.Random(SEED).shuffle(chosen)
    selected = chosen[:count]
    selected.sort(key=lambda item: (item["source"], item["line"]))

    out.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(
        json.dumps({"id": item["id"], "text": item["text"], "source": item["source"], "line": item["line"]}, sort_keys=True)
        for item in selected
    ) + "\n"
    out.write_text(payload, encoding="utf-8")

    overlap = [text for text in _read_texts(out) if _normalise(text) in eval_texts]
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT),
            capture_output=True, text=True, timeout=20,
        ).stdout.strip()
    except Exception:
        commit = "unknown"

    manifest = {
        "contract": "niblit.foundry.trainset/1",
        "path": str(out),
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "count": len(selected),
        "candidates": len(candidates),
        "excluded_sources_from_eval": skipped_sources,
        "eval_texts_blocked": len(eval_texts),
        "overlap_with_eval": len(overlap),
        "seed": SEED,
        "commit": commit,
        "sources": sorted({item["source"] for item in selected}),
    }
    (out.with_suffix(".manifest.json")).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    if overlap:
        raise SystemExit("train set overlaps the eval set")
    return manifest


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--eval", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--count", type=int, default=80)
    parser.add_argument("--source", action="append", default=list(DEFAULT_SOURCES))
    args = parser.parse_args(argv)
    print(json.dumps(build(Path(args.eval), Path(args.out), args.count, args.source), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
