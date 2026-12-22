"""On-demand bounded workspace map. No second store and no boot-time scan.

The map reads only the configured workspace folders and returns small file
summaries (path, size, sha256, title, headings and links). It never writes
memory or changes files; callers use the normal memory tools for that.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
from pathlib import Path
from typing import Any

MAX_FILES = 600
MAX_FILE_BYTES = 400_000
MAX_ENTRIES = 200
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
LINK_RE = re.compile(r"<a[^>]+href=[\"']([^\"']+)[\"']", re.I)
SECRET_PARTS = {".git", ".ssh", "secrets", "__pycache__", "node_modules", ".venv",
               "venv", "build", "dist", "target", ".gradle", ".next"}
SUFFIXES = {".md", ".txt", ".rst", ".py", ".json", ".yaml", ".yml", ".toml",
            ".html", ".htm", ".css", ".js", ".ts", ".tsx", ".jsx", ".csv", ".xml"}


def _default_roots() -> list[Path]:
    raw = (os.environ.get("NIBLIT_WORKSPACE_MAP_ROOTS") or "").strip()
    if raw:
        try:
            values = json.loads(raw) if raw.startswith("[") else raw.split(os.pathsep)
        except ValueError:
            values = raw.split(os.pathsep)
        return [Path(str(value)).expanduser() for value in values if str(value).strip()]
    repo = Path(__file__).resolve().parents[1]
    aios = repo.parents[1]
    return [aios / "workspace", repo / "docs"]


def _allowed(path: Path, root: Path) -> bool:
    try:
        parts = path.relative_to(root).parts
    except ValueError:
        return False
    for part in parts:
        lowered = part.lower()
        if lowered in SECRET_PARTS or lowered.startswith(".env"):
            return False
    return path.suffix.lower() in SUFFIXES and path.is_file()


def _summary(path: Path, root: Path) -> dict[str, Any]:
    rel = str(path.relative_to(root)).replace("\\", "/")
    size = path.stat().st_size
    raw = path.read_bytes()[:MAX_FILE_BYTES]
    sha = hashlib.sha256(raw).hexdigest()
    text = raw.decode("utf-8", errors="replace")
    title = ""
    headings: list[str] = []
    links: list[str] = []
    suffix = path.suffix.lower()
    if suffix in {".md", ".rst", ".txt"}:
        for line in text.splitlines():
            if len(headings) >= 20:
                break
            match = HEADING_RE.match(line)
            if match:
                headings.append(match.group(1).strip()[:160])
        title = headings[0] if headings else next(
            (line.strip()[:160] for line in text.splitlines() if line.strip()), "")
    elif suffix in {".html", ".htm"}:
        match = TITLE_RE.search(text)
        title = " ".join(html.unescape(match.group(1)).split())[:160] if match else ""
        links = list(dict.fromkeys(LINK_RE.findall(text)))[:20]
    else:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        title = first[:120]
    return {"path": rel, "root": str(root), "size": size, "sha256": sha,
            "title": title, "headings": headings, "links": links}


def build_workspace_map(*, roots: list[Path] | None = None,
                        max_files: int = MAX_FILES,
                        query: str = "") -> dict[str, Any]:
    """Scan at most ``max_files`` files across the configured roots."""
    selected = roots if roots is not None else _default_roots()
    limit = max(1, min(int(max_files or MAX_FILES), MAX_FILES))
    needle = str(query or "").strip().casefold()
    entries: list[dict[str, Any]] = []
    scanned = 0
    truncated = False
    errors: list[str] = []
    for root in selected:
        root = Path(root).expanduser().resolve()
        if not root.exists() or not root.is_dir():
            errors.append(f"root_missing:{root.name}")
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(name for name in dirnames
                                 if name.lower() not in SECRET_PARTS
                                 and not name.lower().startswith(".env"))
            for filename in sorted(filenames):
                if scanned >= limit:
                    truncated = True
                    break
                path = Path(dirpath) / filename
                if not _allowed(path, root):
                    continue
                scanned += 1
                try:
                    item = _summary(path, root)
                except OSError:
                    continue
                if needle:
                    haystack = " ".join([
                        item["path"], item["title"], " ".join(item["headings"]),
                    ]).casefold()
                    if needle not in haystack:
                        continue
                entries.append(item)
                if len(entries) >= MAX_ENTRIES:
                    truncated = True
                    break
            if truncated:
                break
        if truncated:
            break
    return {"roots": [str(root) for root in selected], "files_scanned": scanned,
            "count": len(entries), "entries": entries, "truncated": truncated,
            "errors": errors}


__all__ = ["MAX_FILES", "build_workspace_map"]
