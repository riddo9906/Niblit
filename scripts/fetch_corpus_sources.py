"""Download openly licensed documents into the corpus source folder.

Two sources, both with a licence a person can check:

- Wikipedia, printed as a PDF by its own REST API, under CC BY-SA 4.0.
  Simple English gives short, plain articles for early levels.
- Project Gutenberg, plain text, public domain in the United States, for
  reading at every level.

Each download writes one entry into sources.json with its title, subject,
stated level, licence and the address it came from. Nothing downloads without a
licence entry. Files already on disk are skipped, so a second run costs nothing.

A stated level is the shelf we file the document on. The builder measures the
text as well and records both. When they disagree the manifest shows it.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List

USER_AGENT = "NiblitCorpus/1 (personal educational use; contact: riyaad)"
WIKI_LICENCE = "cc-by-sa-4.0"
WIKI_LICENCE_URL = "https://creativecommons.org/licenses/by-sa/4.0/"
GUTENBERG_LICENCE_URL = "https://www.gutenberg.org/policy/license.html"

# A small, deliberately modest seed. Enough to prove the shelf works across
# subjects and levels. Add rows; nothing else needs to change.
SEED: List[Dict[str, str]] = [
    # language, early reading
    {"kind": "wiki", "lang": "simple", "page": "Water", "subject": "science", "level": "primary"},
    {"kind": "wiki", "lang": "simple", "page": "Dog", "subject": "science", "level": "primary"},
    {"kind": "wiki", "lang": "simple", "page": "Mathematics", "subject": "mathematics", "level": "primary"},
    {"kind": "wiki", "lang": "simple", "page": "South Africa", "subject": "social_studies", "level": "primary"},
    {"kind": "wiki", "lang": "simple", "page": "Computer", "subject": "computing", "level": "primary"},
    # secondary
    {"kind": "wiki", "lang": "en", "page": "Photosynthesis", "subject": "science", "level": "secondary"},
    {"kind": "wiki", "lang": "en", "page": "Euclidean geometry", "subject": "mathematics", "level": "secondary"},
    {"kind": "wiki", "lang": "en", "page": "World War II", "subject": "social_studies", "level": "secondary"},
    {"kind": "wiki", "lang": "en", "page": "Algorithm", "subject": "computing", "level": "secondary"},
    # university
    {"kind": "wiki", "lang": "en", "page": "Linear algebra", "subject": "mathematics", "level": "university"},
    {"kind": "wiki", "lang": "en", "page": "Statistical inference", "subject": "mathematics", "level": "university"},
    {"kind": "wiki", "lang": "en", "page": "Cell membrane", "subject": "science", "level": "university"},
    {"kind": "wiki", "lang": "en", "page": "Public health", "subject": "health", "level": "university"},
    # literature, public domain
    {"kind": "gutenberg", "gid": "14838", "title": "The Tale of Peter Rabbit", "subject": "language", "level": "preschool"},
    {"kind": "gutenberg", "gid": "21", "title": "Aesop's Fables", "subject": "language", "level": "primary"},
    {"kind": "gutenberg", "gid": "11", "title": "Alice's Adventures in Wonderland", "subject": "language", "level": "secondary"},
]


def _download(url: str, target: Path) -> int:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=180) as response:
        payload = response.read()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return len(payload)


def fetch(seed: List[Dict[str, str]], root: Path) -> Dict[str, Any]:
    root = Path(root)
    sources_path = root / "sources.json"
    entries: List[Dict[str, Any]] = []
    if sources_path.exists():
        try:
            entries = json.loads(sources_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            entries = []
    known = {(entry.get("path"), entry.get("origin_url")) for entry in entries}

    added: List[str] = []
    skipped: List[Dict[str, str]] = []
    for item in seed:
        if item["kind"] == "wiki":
            lang, page = item["lang"], item["page"]
            target = root / "wikipedia" / f"{lang}__{page.replace(' ', '_')}.pdf"
            origin = f"https://{lang}.wikipedia.org/wiki/{urllib.parse.quote(page.replace(' ', '_'))}"
            url = f"https://{lang}.wikipedia.org/api/rest_v1/page/pdf/{urllib.parse.quote(page.replace(' ', '_'))}"
            entry = {
                "path": str(target).replace("\\", "/"),
                "title": page,
                "subject": item["subject"],
                "level": item["level"],
                "language": "en" if lang == "en" else "en-simple",
                "licence": WIKI_LICENCE,
                "licence_url": WIKI_LICENCE_URL,
                "origin_url": origin,
            }
        else:
            gid = item["gid"]
            target = root / "gutenberg" / f"pg{gid}.txt"
            origin = f"https://www.gutenberg.org/ebooks/{gid}"
            url = f"https://www.gutenberg.org/cache/epub/{gid}/pg{gid}.txt"
            entry = {
                "path": str(target).replace("\\", "/"),
                "title": item["title"],
                "subject": item["subject"],
                "level": item["level"],
                "language": "en",
                "licence": "public-domain",
                "licence_url": GUTENBERG_LICENCE_URL,
                "origin_url": origin,
            }

        if (entry["path"], entry["origin_url"]) in known and target.exists():
            skipped.append({"path": entry["path"], "reason": "already_downloaded"})
            continue
        try:
            size = _download(url, target)
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as error:
            skipped.append({"path": entry["path"], "reason": f"download_failed:{error}"})
            continue
        entry["bytes"] = size
        entries.append(entry)
        known.add((entry["path"], entry["origin_url"]))
        added.append(entry["path"])
        print(f"added {entry['path']} ({size} bytes)")

    sources_path.write_text(json.dumps(entries, indent=2), encoding="utf-8")
    return {
        "sources_file": str(sources_path).replace("\\", "/"),
        "added": added,
        "skipped": skipped,
        "entries": len(entries),
    }


def main(argv: List[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default="D:/NiblitAIOS/corpus-sources")
    args = parser.parse_args(argv)
    result = fetch(SEED, Path(args.root))
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
