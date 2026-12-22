"""Safely migrate legacy memory rows into the one memory desk ledger.

Dry run:
    python scripts/migrate_memory_store.py --scan

Apply (backs up every touched store first, verifies counts before/after):
    python scripts/migrate_memory_store.py --apply \
        --backup-dir D:/NiblitAIOS/backups/memory-migration-20261217 \
        --manifest D:/NiblitAIOS/runtime-state/audits/memory-migration-20261217.json
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import shutil
import sqlite3
import sys

from dotenv import dotenv_values

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from modules.memory_laboratory.gateway import MemoryGateway, digest, now  # noqa: E402
from modules.memory_laboratory.runtime import MemoryRuntime  # noqa: E402
from modules.memory_laboratory.setup import Config  # noqa: E402


def sha256_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.hexdigest()


def sqlite_counts(path: Path, tables: tuple[str, ...]) -> dict[str, int]:
    if not path.exists():
        return {"present": 0}
    result: dict[str, int] = {"present": 1}
    with closing(sqlite3.connect(path, timeout=10)) as db:
        existing = {
            row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table in tables:
            if table in existing:
                result[table] = int(db.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0])
    return result


def json_counts(path: Path) -> dict[str, int]:
    if not path.exists():
        return {"present": 0}
    data = json.loads(path.read_text(encoding="utf-8"))
    result = {"present": 1}
    for key in ("facts", "interactions", "events", "relationships", "relationship_index",
                "learning_log", "learning_queue", "preferences"):
        value = data.get(key)
        if isinstance(value, (list, dict)):
            result[key] = len(value)
    return result


def store_counts(repo: Path, ledger: Path, qdrant: bool = False) -> dict[str, dict]:
    counts = {
        "memory_desk_ledger": sqlite_counts(
            ledger, ("records", "lexical", "audit", "ingestion_outbox", "source_heads")
        ),
        "legacy_json": json_counts(repo / "niblit_memory.json"),
        "legacy_fused_sqlite": sqlite_counts(
            repo / "niblit_fused.sqlite",
            ("events", "knowledge", "graph_edges", "graph_nodes", "raw_vectors", "records"),
        ),
        "legacy_data_sqlite": sqlite_counts(repo / "niblit_data.sqlite", ("knowledge",)),
        "llm_chat_history": sqlite_counts(
            repo / "llm_chat_history.sqlite", ("chat_history", "session_markers", "store_meta")
        ),
    }
    if counts["memory_desk_ledger"].get("records"):
        with closing(sqlite3.connect(ledger, timeout=10)) as db:
            counts["memory_desk_ledger"]["records_active"] = int(
                db.execute("SELECT count(*) FROM records WHERE active=1").fetchone()[0]
            )
    return counts


def backup_sqlite(source: Path, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(source, timeout=30)) as src, closing(sqlite3.connect(target)) as dst:
        src.backup(dst)
        dst.commit()
        integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "sha256": sha256_file(target),
        "integrity_check": integrity,
    }


def backup_file(source: Path, target: Path) -> dict:
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, target)
    return {
        "path": str(target),
        "bytes": target.stat().st_size,
        "sha256": sha256_file(target),
    }


def backup_stores(repo: Path, ledger: Path, backup_dir: Path) -> dict:
    manifest = {"created_at": datetime.now(timezone.utc).isoformat(), "files": {}}
    manifest["files"]["memory_desk_ledger"] = backup_sqlite(
        ledger, backup_dir / "ledger.sqlite3"
    )
    json_path = repo / "niblit_memory.json"
    if json_path.exists():
        manifest["files"]["legacy_json"] = backup_file(
            json_path, backup_dir / "niblit_memory.json"
        )
    for name, filename in (
        ("legacy_fused_sqlite", "niblit_fused.sqlite"),
        ("legacy_data_sqlite", "niblit_data.sqlite"),
        ("llm_chat_history", "llm_chat_history.sqlite"),
    ):
        source = repo / filename
        if source.exists():
            manifest["files"][name] = backup_sqlite(source, backup_dir / filename)
    return manifest


def existing_sources(runtime: MemoryRuntime) -> set[str]:
    with runtime.gateway.db() as db:
        sources = {row[0] for row in db.execute("SELECT source FROM source_heads")}
        sources.update(row[0] for row in db.execute("SELECT DISTINCT source FROM records"))
    return sources


def _safe_text(value) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        for key in ("content", "text", "summary", "value", "fact", "answer"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                return item.strip()
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None:
        return ""
    return str(value).strip()


def _counts_before_after_equal(before: dict, after: dict) -> bool:
    return before == after


def scan(repo: Path, ledger: Path) -> dict:
    config_values = dotenv_values(repo / ".env.memory-laboratory")
    gateway = MemoryGateway(Config.from_values(config_values), ledger,
                            authorize=lambda *args: True)
    runtime = MemoryRuntime(gateway)
    sources = existing_sources(runtime)
    plan = {"json_facts_missing": 0, "json_facts_duplicate": 0,
            "json_interactions": 0, "json_preferences": 0,
            "fused_knowledge_missing": 0, "data_knowledge_missing": 0,
            "fused_documents_missing": 0, "lifecycle_events_skipped": 0}
    json_path = repo / "niblit_memory.json"
    if json_path.exists():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        for fact in data.get("facts", []):
            key = str(fact.get("key", ""))
            if not key:
                continue
            source = "knowledge://core/" + digest(key)
            if source in sources:
                plan["json_facts_duplicate"] += 1
            else:
                plan["json_facts_missing"] += 1
        plan["json_interactions"] = len(data.get("interactions", []))
        plan["json_preferences"] = len(data.get("preferences", []))
    data_path = repo / "niblit_data.sqlite"
    if data_path.exists():
        with closing(sqlite3.connect(data_path, timeout=10)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge'").fetchone():
                for key, value in db.execute("SELECT key, value FROM knowledge"):
                    source = "memory://legacy-data/knowledge/" + digest(str(key))
                    if source not in sources and _safe_text(value):
                        plan["data_knowledge_missing"] += 1
    fused = repo / "niblit_fused.sqlite"
    if fused.exists():
        with closing(sqlite3.connect(fused, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "knowledge" in tables:
                for row in db.execute("SELECT key, value FROM knowledge"):
                    source = "memory://legacy-fused/knowledge/" + digest(str(row["key"]))
                    if source not in sources and _safe_text(row["value"]):
                        plan["fused_knowledge_missing"] += 1
            if "events" in tables:
                seen = set()
                for row in db.execute("SELECT type, payload FROM events"):
                    if row["type"] == "knowledge_document":
                        try:
                            payload = json.loads(row["payload"] or "{}")
                        except (TypeError, ValueError):
                            continue
                        uri = str(payload.get("canonical_uri") or payload.get("uri") or "")
                        content_hash = str(payload.get("content_hash") or "")
                        identity = digest(uri + "|" + content_hash)
                        if identity in seen:
                            continue
                        seen.add(identity)
                        source = "memory://legacy-fused/document/" + identity
                        if source in sources:
                            continue
                        if _safe_text(payload.get("content") or payload.get("text") or payload.get("value")):
                            plan["fused_documents_missing"] += 1
                    else:
                        plan["lifecycle_events_skipped"] += 1
    return {"plan": plan, "sources_in_ledger": len(sources)}


def migrate(repo: Path, ledger: Path, backup_dir: Path, manifest_path: Path) -> dict:
    before = store_counts(repo, ledger)
    backups = backup_stores(repo, ledger, backup_dir)
    for name, backup in backups["files"].items():
        if not Path(backup["path"]).exists():
            raise RuntimeError(f"backup missing for {name}")
        if backup.get("integrity_check") not in (None, "ok"):
            raise RuntimeError(f"backup integrity failed for {name}: {backup['integrity_check']}")
    backup_counts = {
        "memory_desk_ledger": sqlite_counts(
            backup_dir / "ledger.sqlite3",
            ("records", "lexical", "audit", "ingestion_outbox", "source_heads"),
        ),
        "legacy_json": json_counts(backup_dir / "niblit_memory.json"),
        "legacy_fused_sqlite": sqlite_counts(
            backup_dir / "niblit_fused.sqlite",
            ("events", "knowledge", "graph_edges", "graph_nodes", "raw_vectors", "records"),
        ),
        "legacy_data_sqlite": sqlite_counts(backup_dir / "niblit_data.sqlite", ("knowledge",)),
        "llm_chat_history": sqlite_counts(
            backup_dir / "llm_chat_history.sqlite", ("chat_history", "session_markers")
        ),
    }
    with closing(sqlite3.connect(backup_dir / "ledger.sqlite3", timeout=10)) as db:
        backup_counts["memory_desk_ledger"]["records_active"] = int(
            db.execute("SELECT count(*) FROM records WHERE active=1").fetchone()[0]
        )
    if backup_counts["memory_desk_ledger"] != before["memory_desk_ledger"]:
        raise RuntimeError("ledger backup count verification failed")
    for key in ("legacy_json", "legacy_fused_sqlite", "legacy_data_sqlite", "llm_chat_history"):
        if backup_counts[key] != before[key]:
            raise RuntimeError(f"backup count verification failed for {key}")

    config_values = dotenv_values(repo / ".env.memory-laboratory")
    gateway = MemoryGateway(Config.from_values(config_values), ledger,
                            authorize=lambda *args: True)
    runtime = MemoryRuntime(gateway)
    sources = existing_sources(runtime)
    moved = {
        "json_facts": 0, "json_facts_duplicates_skipped": 0, "json_facts_skipped": 0,
        "json_interactions": 0, "json_preferences": 0,
        "data_knowledge": 0, "fused_knowledge": 0, "fused_documents": 0,
    }
    lifecycle_events_skipped = 0
    skipped: list[dict] = []

    def enqueue(source: str, content: str, category: str, metadata: dict, label: str) -> bool:
        nonlocal sources
        if source in sources:
            return False
        try:
            runtime.enqueue(source=source, content=content, category=category, metadata=metadata)
            sources.add(source)
            return True
        except (ValueError, PermissionError) as exc:
            skipped.append({"kind": label, "reason": type(exc).__name__})
            return False

    json_path = repo / "niblit_memory.json"
    if json_path.exists():
        data = json.loads(json_path.read_text(encoding="utf-8"))
        for fact in data.get("facts", []):
            key = str(fact.get("key", ""))
            if not key:
                continue
            source = "knowledge://core/" + digest(key)
            if source in sources:
                moved["json_facts_duplicates_skipped"] += 1
                continue
            result = runtime.enqueue_fact(fact)
            if result:
                sources.add(source)
                moved["json_facts"] += 1
            else:
                moved["json_facts_skipped"] += 1
        for index, item in enumerate(data.get("interactions", [])):
            text = _safe_text(item.get("text") if isinstance(item, dict) else item)
            if not text:
                continue
            encoded = json.dumps(item, ensure_ascii=False, sort_keys=True)
            source = "memory://legacy-json/interaction/" + digest(encoded)
            metadata = {"confidence": 0.5, "source_type": "legacy_interaction",
                        "provenance": {"legacy_store": "niblit_memory.json",
                                       "legacy_key": str(item.get("id", index) if isinstance(item, dict) else index),
                                       "truth_verified": False}}
            if enqueue(source, text, "episodic", metadata, "json_interaction"):
                moved["json_interactions"] += 1
        for index, item in enumerate(data.get("preferences", [])):
            text = _safe_text(item.get("value") if isinstance(item, dict) else item)
            if not text:
                continue
            encoded = json.dumps(item, ensure_ascii=False, sort_keys=True)
            source = "memory://legacy-json/preference/" + digest(encoded)
            metadata = {"confidence": 0.5, "source_type": "legacy_preference",
                        "provenance": {"legacy_store": "niblit_memory.json",
                                       "legacy_key": str(item.get("key", index) if isinstance(item, dict) else index),
                                       "truth_verified": False}}
            if enqueue(source, text, "semantic", metadata, "json_preference"):
                moved["json_preferences"] += 1

    data_path = repo / "niblit_data.sqlite"
    if data_path.exists():
        with closing(sqlite3.connect(data_path, timeout=10)) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='knowledge'").fetchone():
                for key, value, origin in db.execute("SELECT key, value, source FROM knowledge").fetchall():
                    text = _safe_text(value)
                    if not text:
                        continue
                    source = "memory://legacy-data/knowledge/" + digest(str(key))
                    metadata = {"confidence": 0.5, "source_type": "legacy_search_result",
                                "provenance": {"legacy_store": "niblit_data.sqlite",
                                               "legacy_key": str(key), "origin_source": origin,
                                               "truth_verified": False}}
                    if enqueue(source, text, "semantic", metadata, "data_knowledge"):
                        moved["data_knowledge"] += 1

    fused = repo / "niblit_fused.sqlite"
    if fused.exists():
        with closing(sqlite3.connect(fused, timeout=10)) as db:
            db.row_factory = sqlite3.Row
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "knowledge" in tables:
                for row in db.execute("SELECT key, value, source FROM knowledge").fetchall():
                    text = _safe_text(row["value"])
                    if not text:
                        continue
                    source = "memory://legacy-fused/knowledge/" + digest(str(row["key"]))
                    metadata = {"confidence": 0.5, "source_type": "legacy_fused_knowledge",
                                "provenance": {"legacy_store": "niblit_fused.sqlite",
                                               "legacy_key": str(row["key"]),
                                               "origin_source": row["source"],
                                               "truth_verified": False}}
                    if enqueue(source, text, "semantic", metadata, "fused_knowledge"):
                        moved["fused_knowledge"] += 1
            if "events" in tables:
                seen: set[str] = set()
                for row in db.execute("SELECT type, payload FROM events"):
                    if row["type"] != "knowledge_document":
                        lifecycle_events_skipped += 1
                        continue
                    try:
                        payload = json.loads(row["payload"] or "{}")
                    except (TypeError, ValueError):
                        continue
                    uri = str(payload.get("canonical_uri") or payload.get("uri") or "")
                    content_hash = str(payload.get("content_hash") or "")
                    identity = digest(uri + "|" + content_hash)
                    if identity in seen:
                        continue
                    seen.add(identity)
                    text = _safe_text(payload.get("content") or payload.get("text") or payload.get("value"))
                    if not text:
                        continue
                    source = "memory://legacy-fused/document/" + identity
                    metadata = {"confidence": 0.5, "source_type": "legacy_fused_document",
                                "provenance": {"legacy_store": "niblit_fused.sqlite",
                                               "canonical_uri": uri,
                                               "content_hash": content_hash,
                                               "truth_verified": False}}
                    if enqueue(source, text, "semantic", metadata, "fused_document"):
                        moved["fused_documents"] += 1

    transcript_marked = False
    chat_path = repo / "llm_chat_history.sqlite"
    if chat_path.exists():
        with closing(sqlite3.connect(chat_path, timeout=10)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
            db.execute("INSERT OR REPLACE INTO store_meta(key,value) VALUES('role','ui_transcript_only')")
            db.execute("INSERT OR REPLACE INTO store_meta(key,value) VALUES('is_memory_store','false')")
            db.commit()
            transcript_marked = True

    after = store_counts(repo, ledger)
    backup_stores_unchanged = True
    for key in ("legacy_json", "legacy_fused_sqlite", "legacy_data_sqlite"):
        if after[key] != before[key]:
            backup_stores_unchanged = False
    ledger_records_unchanged = (
        before["memory_desk_ledger"].get("records") == after["memory_desk_ledger"].get("records")
        and before["memory_desk_ledger"].get("records_active")
        == after["memory_desk_ledger"].get("records_active")
    )
    ledger_outbox_delta = (
        after["memory_desk_ledger"].get("ingestion_outbox", 0)
        - before["memory_desk_ledger"].get("ingestion_outbox", 0)
    )
    ledger_sources_delta = (
        after["memory_desk_ledger"].get("source_heads", 0)
        - before["memory_desk_ledger"].get("source_heads", 0)
    )
    manifest = {
        "performed_at": datetime.now(timezone.utc).isoformat(),
        "ledger": str(ledger),
        "backup_dir": str(backup_dir),
        "backups": backups,
        "counts_before": before,
        "counts_after": after,
        "backup_counts_verified": True,
        "moved": moved,
        "skipped": {
            "count": len(skipped),
            "reasons": sorted({item["reason"] for item in skipped}),
            "sample": skipped[:10],
        },
        "not_migrated": {
            "legacy_json_events": before["legacy_json"].get("events", 0),
            "legacy_json_relationships": before["legacy_json"].get("relationships", 0),
            "legacy_fused_lifecycle_events": lifecycle_events_skipped,
        },
        "legacy_rows_deleted": 0,
        "source_rows_retained": True,
        "transcript_marked_ui_transcript_only": transcript_marked,
        "verification": {
            "legacy_stores_unchanged": backup_stores_unchanged,
            "ledger_records_unchanged": ledger_records_unchanged,
            "ledger_outbox_delta": ledger_outbox_delta,
            "ledger_source_heads_delta": ledger_sources_delta,
            "backup_integrity_ok": True,
        },
        "rollback": (
            "Stop memory-desk/core workers, copy backup files back to their original paths "
            "and restore ledger.sqlite3 from backup_dir; no legacy rows were deleted."
        ),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default=str(REPO))
    parser.add_argument("--ledger", default=None)
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--scan", action="store_true")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    repo = Path(args.repo)
    env = dotenv_values(repo / ".env")
    ledger = Path(args.ledger or env.get("NIBLIT_MEMORY_LAB_LEDGER") or
                  repo / "runtime/memory-framework/ledger.sqlite3")
    if not ledger.exists():
        raise SystemExit(f"ledger not found: {ledger}")
    if args.scan or not args.apply:
        print(json.dumps({"counts": store_counts(repo, ledger), **scan(repo, ledger)}, indent=2))
        return 0
    if not args.backup_dir or not args.manifest:
        raise SystemExit("--apply needs --backup-dir and --manifest")
    manifest = migrate(repo, ledger, Path(args.backup_dir), Path(args.manifest))
    summary = {
        "manifest": args.manifest,
        "moved": manifest["moved"],
        "skipped": manifest["skipped"]["count"],
        "counts_after": manifest["counts_after"],
        "verification": manifest["verification"],
    }
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
