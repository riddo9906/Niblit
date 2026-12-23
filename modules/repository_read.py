"""Governed read-only file reads inside registered Niblit repositories.

The repository server is the first-party MCP adapter. This module owns the
file policy it uses: repository ids resolve through ``config/repositories.json``
(never an arbitrary path), relative paths stay inside the registered root,
secret/credential files are refused, only text/code extensions are read, and
every response is bounded. It never writes, executes or follows a path outside
the repository root.

Contract: ``niblit.repository-read/1``.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from modules import workspace_tools as wt

CONTRACT = "niblit.repository-read/1"
DEFAULT_REPO_READ_CHARS = 4000
MAX_REPO_READ_CHARS = 4000
MAX_REPO_READ_LINES = 2000
MAX_REPO_FILE_BYTES = wt.MAX_FILE_BYTES

_PROTECTED_BASENAMES = frozenset({
    "auth.json", ".netrc", ".npmrc", ".pypirc", "credentials.json",
    "secrets.json", ".htpasswd",
})
_PROTECTED_DIR_NAMES = frozenset({
    ".git", ".ssh", ".aws", ".azure", ".codex", "secrets", "credentials",
    "__pycache__", "node_modules", "venv", ".venv", "niblit-env",
})


class RepositoryReadError(ValueError):
    """A refused repository read with a stable reason code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = str(code)
        self.detail = str(detail or code)


def _is_protected_name(name: str) -> bool:
    lowered = str(name).lower()
    return (lowered in _PROTECTED_BASENAMES
            or lowered in _PROTECTED_DIR_NAMES
            or wt._is_secret_name(lowered))


def _positive_int(value: Any, field: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise RepositoryReadError(f"{field}_invalid", f"{field} must be an integer")
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise RepositoryReadError(f"{field}_invalid", f"{field} must be an integer") from exc
    if number < 1:
        raise RepositoryReadError(f"{field}_invalid", f"{field} must be at least 1")
    return number


def _failure(code: str, detail: str, *, status: str = "denied",
             repository_id: str = "", path: str = "", extra: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "ok": False,
        "status": status,
        "reason_code": code,
        "error": detail,
        "contract": CONTRACT,
        "read_only": True,
        "repository_id": repository_id,
        "path": path,
    }
    if extra:
        payload.update(extra)
    return payload


def read_repository_file(root: Path | str, rel_path: str, *,
                         repository_id: str = "", start_line: Any = None,
                         end_line: Any = None, max_chars: Any = None) -> dict[str, Any]:
    """Read one bounded UTF-8 text/code file from *root*.

    Never raises for expected policy or filesystem failures; returns a
    structured refusal instead so the MCP adapter reports it faithfully.
    """
    repo_root = Path(root)
    repository_id = str(repository_id or "")
    try:
        repo_root = repo_root.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return _failure("repository_path_unavailable", "repository root could not be resolved",
                        status="error", repository_id=repository_id, path=str(rel_path or ""))
    if not repo_root.is_dir():
        return _failure("repository_unavailable", "registered repository root is not a directory",
                        status="error", repository_id=repository_id, path=str(rel_path or ""))
    if not isinstance(rel_path, str) or not rel_path.strip():
        return _failure("path_required", "path is required", repository_id=repository_id)
    raw = rel_path.strip()
    raw_parts = Path(raw).parts
    if any(_is_protected_name(part) for part in raw_parts):
        return _failure("path_refused", "path touches a protected or secret location",
                        repository_id=repository_id, path=raw)
    try:
        target = wt._safe_resolve(repo_root, raw)
    except wt.WorkspacePolicyError as exc:
        return _failure("path_refused", str(exc), repository_id=repository_id, path=raw)
    try:
        relative = target.relative_to(repo_root).as_posix()
    except ValueError:
        return _failure("path_refused", "resolved path escapes the repository root",
                        repository_id=repository_id, path=raw)
    if any(_is_protected_name(part) for part in Path(relative).parts):
        return _failure("path_refused", "path touches a protected or secret location",
                        repository_id=repository_id, path=relative)
    if not target.exists() or not target.is_file():
        return _failure("not_found", "file does not exist in the registered repository",
                        status="error", repository_id=repository_id, path=relative)
    if not wt._is_allowed_text_name(target.name):
        return _failure("file_type_not_permitted",
                        f"file type is not permitted: {target.name!r}",
                        repository_id=repository_id, path=relative)
    try:
        size = target.stat().st_size
    except OSError as exc:
        return _failure("stat_failed", type(exc).__name__, status="error",
                        repository_id=repository_id, path=relative)
    if size > MAX_REPO_FILE_BYTES:
        return _failure("file_too_large",
                        f"file exceeds {MAX_REPO_FILE_BYTES} bytes",
                        repository_id=repository_id, path=relative,
                        extra={"size": size, "max_bytes": MAX_REPO_FILE_BYTES})
    try:
        raw_bytes = target.read_bytes()
    except OSError as exc:
        return _failure("read_failed", type(exc).__name__, status="error",
                        repository_id=repository_id, path=relative)
    if b"\x00" in raw_bytes:
        return _failure("binary_file_refused", "binary files are not read",
                        repository_id=repository_id, path=relative)
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return _failure("not_utf8", "file is not valid UTF-8",
                        repository_id=repository_id, path=relative)

    try:
        start = _positive_int(start_line, "start_line") or 1
        end_requested = _positive_int(end_line, "end_line")
    except RepositoryReadError as exc:
        return _failure(exc.code, exc.detail, repository_id=repository_id, path=relative)
    raw_lines = text.splitlines(keepends=True)
    total_lines = len(raw_lines)
    if total_lines == 0:
        start = 1
        end = 0
        content = ""
        truncated_by: str | None = None
    else:
        if start > total_lines:
            return _failure("start_line_out_of_range",
                            f"start_line {start} exceeds total lines {total_lines}",
                            repository_id=repository_id, path=relative,
                            extra={"total_lines": total_lines})
        end = total_lines if end_requested is None else min(end_requested, total_lines)
        if end < start:
            return _failure("invalid_line_range",
                            "end_line must be greater than or equal to start_line",
                            repository_id=repository_id, path=relative,
                            extra={"total_lines": total_lines})
        line_truncated = False
        if end - start + 1 > MAX_REPO_READ_LINES:
            end = start + MAX_REPO_READ_LINES - 1
            line_truncated = True
        content = "".join(raw_lines[start - 1:end])
        truncated_by = "max_lines" if line_truncated else None

    try:
        limit = int(max_chars) if max_chars is not None else DEFAULT_REPO_READ_CHARS
    except (TypeError, ValueError):
        limit = DEFAULT_REPO_READ_CHARS
    limit = max(200, min(limit, MAX_REPO_READ_CHARS))
    char_truncated = len(content) > limit
    if char_truncated:
        content = content[:limit]
        truncated_by = ("max_lines+max_chars" if truncated_by == "max_lines"
                        else "max_chars")
    if content:
        touched = content.count("\n") + (0 if content.endswith("\n") else 1)
        actual_end = start + touched - 1
    else:
        actual_end = start - 1
    return {
        "ok": True,
        "status": "ok",
        "contract": CONTRACT,
        "read_only": True,
        "repository_id": repository_id,
        "path": relative,
        "content": content,
        "start_line": start,
        "end_line": actual_end,
        "total_lines": total_lines,
        "size": len(raw_bytes),
        "returned_chars": len(content),
        "truncated": bool(truncated_by),
        "truncated_by": truncated_by,
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
    }


__all__ = [
    "CONTRACT", "DEFAULT_REPO_READ_CHARS", "MAX_REPO_READ_CHARS",
    "MAX_REPO_READ_LINES", "MAX_REPO_FILE_BYTES", "RepositoryReadError",
    "read_repository_file",
]
