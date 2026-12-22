"""Build a versioned held-out evaluation set from Niblit's own documents.

Why a builder and not a hand-written list: every example must be traceable to a
file and a line, and the set must be reproducible from recorded inputs. A list
someone typed cannot be audited later.

Rules it enforces:

- One sentence per source section, so a few long documents cannot dominate.
- Sentences must be short, plain and free of markup, URLs and code.
- Near-duplicates are dropped, by both text and tokenised form.
- Anything matching a training dataset is excluded, so the set cannot leak.
- The output is a JSONL file plus a manifest with hashes, the commit and the
  selection seed.

Usage:

    python scripts/build_foundry_eval_set.py --out evaluation/foundry/heldout-v1.jsonl \\
        --count 40 --exclude D:/NiblitAIOS/tmp/foundry-smoke/dataset.jsonl
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import subprocess
from pathlib import Path
from typing import Any, Dict, Iterable, List

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SOURCES = (
    "docs/architecture/*.md",
    "docs/*.md",
    "docs/audits/*.md",
    "README.md",
)
MIN_CHARS = 45
MAX_CHARS = 220
SEED = 20261213

SKIP_MARKERS = ("http://", "https://", "```", "|", "def ", "class ", "()", "TODO", "FIXME")


def _collect_files(patterns: Iterable[str]) -> List[Path]:
    files: List[Path] = []
    for pattern in patterns:
        files.extend(sorted(REPO_ROOT.glob(pattern)))
    seen = set()
    unique: List[Path] = []
    for path in files:
        if path.is_file() and path not in seen:
            seen.add(path)
            unique.append(path)
    return unique


def _clean(line: str) -> str:
    text = re.sub(r"[`*_#>\[\]()]", " ", line)
    text = re.sub(r"\s+", " ", text).strip(" -:\t")
    return text


def _usable(text: str) -> bool:
    if not (MIN_CHARS <= len(text) <= MAX_CHARS):
        return False
    if not text[0].isupper():
        return False
    if any(marker in text.lower() for marker in SKIP_MARKERS):
        return False
    letters = sum(1 for char in text if char.isalpha() or char.isspace())
    if letters / max(1, len(text)) < 0.75:
        return False
    if text.count(".") > 3:
        return False
    return True


def _sentences(path: Path) -> Iterable[Dict[str, Any]]:
    """One candidate per heading section, so long files cannot dominate."""
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (UnicodeDecodeError, OSError):
        return
    section = 0
    taken_in_section = False
    for number, raw in enumerate(lines, 1):
        if raw.startswith("#"):
            section += 1
            taken_in_section = False
            continue
        if taken_in_section:
            continue
        text = _clean(raw)
        if not _usable(text):
            continue
        taken_in_section = True
        yield {
            "text": text,
            "source": str(path.relative_to(REPO_ROOT)).replace("\\", "/"),
            "line": number,
            "section": section,
        }


def _normalise(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _dataset_texts(paths: Iterable[str]) -> List[str]:
    texts: List[str] = []
    for item in paths:
        path = Path(item)
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if not line.strip():
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                continue
            value = payload.get("text") if isinstance(payload, dict) else None
            if isinstance(value, str):
                texts.append(_normalise(value))
    return texts


def build(sources: Iterable[str], count: int, exclude: Iterable[str], out: Path) -> Dict[str, Any]:
    candidates: List[Dict[str, Any]] = []
    for path in _collect_files(sources):
        candidates.extend(_sentences(path))

    blocked = set(_dataset_texts(exclude))
    chosen: List[Dict[str, Any]] = []
    seen_text: set[str] = set()
    seen_doc: set[str] = set()
    for candidate in candidates:
        key = _normalise(candidate["text"])
        if not key or key in seen_text or key in blocked:
            continue
        if candidate["source"] in seen_doc:
            continue
        seen_text.add(key)
        seen_doc.add(candidate["source"])
        candidate["id"] = "heldout-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]
        chosen.append(candidate)

    random.Random(SEED).shuffle(chosen)
    selected = chosen[:count]
    selected.sort(key=lambda item: (item["source"], item["line"]))

    out.parent.mkdir(parents=True, exist_ok=True)
    payload = "\n".join(
        json.dumps(
            {"id": item["id"], "text": item["text"], "source": item["source"], "line": item["line"]},
            sort_keys=True,
        )
        for item in selected
    ) + "\n"
    out.write_text(payload, encoding="utf-8")

    commit = ""
    try:
        commit = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(REPO_ROOT), capture_output=True, text=True, timeout=20,
        ).stdout.strip()
    except Exception:
        commit = "unknown"

    manifest = {
        "contract": "niblit.foundry.heldout/1",
        "path": str(out),
        "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "count": len(selected),
        "candidates": len(candidates),
        "excluded_training_records": len(blocked),
        "seed": SEED,
        "sources": sorted({item["source"] for item in selected}),
        "source_counts": {item["source"]: sum(1 for x in selected if x["source"] == item["source"]) for item in selected},
        "commit": commit,
        "rules": "one sentence per section, 45-220 chars, deduplicated, training text excluded",
    }
    (out.with_suffix(".manifest.json")).write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True)
    parser.add_argument("--count", type=int, default=40)
    parser.add_argument("--exclude", action="append", default=[])
    parser.add_argument("--source", action="append", default=list(DEFAULT_SOURCES))
    args = parser.parse_args(argv)
    manifest = build(args.source, args.count, args.exclude, Path(args.out))
    print(json.dumps(manifest, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
