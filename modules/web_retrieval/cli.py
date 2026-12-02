"""Command line for the retrieval subsystem.

Examples::

    python -m modules.web_retrieval stats
    python -m modules.web_retrieval ingest docs/architecture/NIBLIT_NATIVE_LLM.md
    python -m modules.web_retrieval crawl https://example.org/ --max-pages 5 --max-depth 1
    python -m modules.web_retrieval search "rotary positional embeddings" --top-k 5
    python -m modules.web_retrieval search "stop loss policy" --no-expand --no-mmr

Every command prints JSON so it can be scripted, and exits non-zero on failure.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Sequence

DEFAULT_DB = Path(__file__).resolve().parents[2] / "runtime" / "web_retrieval" / "index.sqlite3"


def database_path(explicit: Path | None = None) -> Path:
    if explicit:
        return explicit
    override = os.environ.get("NIBLIT_RETRIEVAL_DB", "").strip()
    return Path(override) if override else DEFAULT_DB


def _print(payload: Any) -> None:
    print(json.dumps(payload, indent=2, default=str))


def _store(args: argparse.Namespace):
    from .store import Store

    return Store(database_path(getattr(args, "db", None)))


def _location(path: str) -> str:
    """Turn a local path into a file:// URL so it uses the same fetch policy."""
    candidate = Path(path)
    if candidate.exists():
        return candidate.resolve().as_uri()
    return path


def cmd_stats(args: argparse.Namespace) -> int:
    _print(_store(args).stats())
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    from . import browser as browser_module
    from .index import Indexer

    store = _store(args)
    policy = browser_module.FetchPolicy(respect_robots=not args.ignore_robots)
    indexer = Indexer(store, browser_module.Browser(policy))
    results = []
    failures = []
    for target in args.targets:
        try:
            results.append(indexer.ingest_url(_location(target)))
        except (browser_module.FetchError, Exception) as exc:  # reported per target
            failures.append({"target": target, "error": f"{type(exc).__name__}: {exc}"})
    _print({"ingested": results, "failures": failures, "stats": store.stats()})
    return 0 if results else 1


def cmd_crawl(args: argparse.Namespace) -> int:
    from . import browser as browser_module
    from .index import Indexer

    store = _store(args)
    policy = browser_module.FetchPolicy(
        respect_robots=not args.ignore_robots,
        request_delay=args.delay,
        max_bytes=args.max_bytes,
    )
    indexer = Indexer(store, browser_module.Browser(policy))
    result = indexer.crawl(
        args.seeds,
        max_pages=args.max_pages,
        max_depth=args.max_depth,
        same_origin_only=not args.any_origin,
    )
    result["stats"] = store.stats()
    _print(result)
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    from .retrieve import SearchEngine

    engine = SearchEngine(_store(args))
    result = engine.search(
        args.query,
        top_k=args.top_k,
        expand=not args.no_expand,
        diversify=not args.no_mmr,
        use_graph=not args.no_graph,
    )
    if args.quiet:
        result["hits"] = [
            {key: hit[key] for key in ("url", "title", "heading", "score", "text")} for hit in result["hits"]
        ]
    _print(result)
    return 0 if result["hits"] else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m modules.web_retrieval", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def database(target: argparse.ArgumentParser) -> None:
        target.add_argument("--db", type=Path, default=None, help=f"index database (default {DEFAULT_DB})")

    stats = sub.add_parser("stats", help="index size, runs and top entities")
    database(stats)
    stats.set_defaults(func=cmd_stats)

    ingest = sub.add_parser("ingest", help="ingest URLs or local files")
    ingest.add_argument("targets", nargs="+")
    ingest.add_argument("--ignore-robots", action="store_true")
    database(ingest)
    ingest.set_defaults(func=cmd_ingest)

    crawl = sub.add_parser("crawl", help="breadth-first crawl within a budget")
    crawl.add_argument("seeds", nargs="+")
    crawl.add_argument("--max-pages", type=int, default=10)
    crawl.add_argument("--max-depth", type=int, default=1)
    crawl.add_argument("--delay", type=float, default=0.5)
    crawl.add_argument("--max-bytes", type=int, default=2_000_000)
    crawl.add_argument("--any-origin", action="store_true")
    crawl.add_argument("--ignore-robots", action="store_true")
    database(crawl)
    crawl.set_defaults(func=cmd_crawl)

    search = sub.add_parser("search", help="rank passages for a query")
    search.add_argument("query")
    search.add_argument("--top-k", type=int, default=8)
    search.add_argument("--no-expand", action="store_true", help="disable spreading activation")
    search.add_argument("--no-mmr", action="store_true", help="disable diversification")
    search.add_argument("--no-graph", action="store_true", help="disable PageRank authority")
    search.add_argument("--quiet", action="store_true", help="omit signal breakdown")
    database(search)
    search.set_defaults(func=cmd_search)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return int(args.func(args))
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(json.dumps({"error": {"code": type(exc).__name__, "message": str(exc)}}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
