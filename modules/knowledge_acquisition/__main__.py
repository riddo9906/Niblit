"""CLI: ingest or query one topic through the Stage 1 pipeline.

    python -m modules.knowledge_acquisition ingest "durable SQLite outbox"
    python -m modules.knowledge_acquisition query "durable SQLite outbox"
"""
from __future__ import annotations

import argparse
import json

from .registry import approved_providers
from .pipeline import ingest_topic, retrieve_passages


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m modules.knowledge_acquisition")
    parser.add_argument("command", choices=("ingest", "query", "providers"))
    parser.add_argument("topic", nargs="?", default="")
    parser.add_argument("--providers", default="", help="comma separated subset")
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args(argv)
    if args.command == "providers":
        print(json.dumps({"approved_providers": list(approved_providers())}, indent=2))
        return 0
    if not args.topic.strip():
        parser.error("a topic is required")
    providers = [name for name in args.providers.split(",") if name.strip()] or None
    if args.command == "ingest":
        result = ingest_topic(args.topic, providers=providers)
        print(json.dumps(result, indent=2, default=str))
        return 0
    result = retrieve_passages(args.topic, limit=args.limit)
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
