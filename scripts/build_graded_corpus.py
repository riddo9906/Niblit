"""Build graded datasets from the downloaded corpus sources.

Usage:

    python scripts/build_graded_corpus.py --sources D:/NiblitAIOS/corpus-sources/sources.json --out data/corpus/v1

Each (level, subject) pair becomes one file, plus a manifest that lists every
document with its licence, digest, stated level and measured band.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules.knowledge_corpus import build_from_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", required=True)
    parser.add_argument("--out", required=True)
    args = parser.parse_args(argv)
    manifest = build_from_file(Path(args.sources), Path(args.out))
    print(json.dumps(manifest["totals"], indent=2))
    print("files:")
    for entry in manifest["files"]:
        print(f"  {entry['level']:<11} {entry['subject']:<15} {entry['examples']:>6}")
    if manifest["excluded"]:
        print("excluded:")
        for entry in manifest["excluded"]:
            print(f"  {entry['path']}: {entry['reason']}")
    disagree = [
        document["title"]
        for document in manifest["documents"]
        if document["level_agrees"] is False
    ]
    if disagree:
        print("stated level differs from measured band:")
        for title in disagree:
            print(f"  {title}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
