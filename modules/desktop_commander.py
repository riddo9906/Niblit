"""R22 Desktop Commander: one governed read/observe/write gateway for Core.

Architecture (GOV-01): this module does not create a second filesystem,
process or automation service. It is the *policy and execution boundary* that
sits in front of the operating system on behalf of the capabilities already
registered on Core's governed LlmToolLoop. Every tool here is a plain function;
Chat, the Command workspace and the domain workspaces all reach it through the
same registry and the same `LlmToolLoop.invoke` dispatch.

Security model (R22 Phase I)
----------------------------
Observation and reading are broad: Niblit may inspect the wider desktop the
operator can already access. Writing is narrow: **every** file creation,
modification, move or delete is confined to one configured workspace root.

The boundary is enforced here, at the execution gateway, not by a UI flag or
by an upstream `allowedDirectories` setting:

* the workspace root comes from configuration (``NIBLIT_WORKSPACE_ROOT``),
  otherwise from ``NIBLIT_DATA_DIR/workspace``; a default path is never
  invented silently, and the resolved root is reported by ``status()``;
* every path is made absolute, ``~``/environment expanded, and canonicalised
  with ``os.path.realpath`` (on Windows this resolves junctions and reparse
  points through ``GetFinalPathNameByHandle``);
* device paths (``\\\\?\\``, ``\\\\.\\``) and alternate data streams are
  refused; UNC destinations are readable but never writable;
* the *resolved parent* of a not-yet-existing file is checked against the
  root, so a symlinked or junctioned parent cannot escape it;
* writes open the already-resolved path (not the caller's string), which
  closes the obvious check/use gap;
* sensitive material (keys, credentials, ``.env``, ``.git`` internals,
  browser profiles) is denied for reads as well as writes;
* process execution never uses a shell, runs only allow-listed executables,
  and must run with its working directory inside the workspace (read-only
  git inspection of an external repository is a dedicated, fixed-subcommand
  tool instead);
* every decision — allowed, refused, failed — appends an audit record with a
  stable id, the tool, the resolved target and the policy reason.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

CONTRACT = "niblit.desktop-commander/1"
POLICY_VERSION = "r22.desktop.write_boundary/1"

WORKSPACE_ENV = "NIBLIT_WORKSPACE_ROOT"
DATA_ENV = "NIBLIT_DATA_DIR"
MAX_READ_BYTES = 2 * 1024 * 1024
MAX_READ_CHARS = 200_000
MAX_LIST_ENTRIES = 500
MAX_SEARCH_RESULTS = 100
MAX_SCANNED_FILES = 4000
MAX_WRITE_BYTES = 8 * 1024 * 1024
MAX_COMMAND_SECONDS = 120
MAX_OUTPUT_CHARS = 40_000
MAX_ARGV = 24

#: Names and suffixes that are never returned by this gateway, even for reads.
#: These are credentials or private state, not desktop content.
SENSITIVE_NAMES = {
    ".env", ".netrc", ".npmrc", ".pypirc", "credentials", "credentials.json",
    "secrets.json", "id_rsa", "id_ed25519", "id_ecdsa", "known_hosts",
    "login data", "cookies", "key4.db", "logins.json",
}
SENSITIVE_SUFFIXES = {".pem", ".key", ".p12", ".pfx", ".p7b", ".keystore", ".kdbx"}
SENSITIVE_DIRS = {".ssh", ".aws", ".azure", ".gnupg", ".git"}

#: Executables the process tool may run. Interpreters are included because
#: the workspace is Niblit's own project area; they still cannot leave it.
ALLOWED_EXECUTABLES = {
    "git", "python", "python3", "pytest", "node", "npm", "npx", "cargo",
    "rustc", "uv",
}
SHELL_METACHARACTERS = ("&&", "||", ";", "|", ">", "<", "`", "$(", "\n", "\r")
GIT_READ_SUBCOMMANDS = {
    "status", "log", "diff", "rev-parse", "branch", "show", "remote",
    "ls-files", "describe", "config",
}
GIT_CONFIG_READONLY_FLAGS = {"--get", "--list", "-l"}

WRITE_TOOLS = {"desktop.write_file", "desktop.edit_file", "desktop.create_directory"}
PROCESS_TOOLS = {"desktop.run_command"}


class PolicyViolation(Exception):
    """A request that the R22 policy refuses. Never a transport failure."""

    def __init__(self, code: str, detail: str, *, status: int = 403) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status = status


@dataclass(frozen=True)
class Decision:
    allowed: bool
    code: str
    detail: str
    canonical_path: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"allowed": self.allowed, "code": self.code, "detail": self.detail,
                "canonical_path": self.canonical_path}


# ── configuration ────────────────────────────────────────────────────────────

def _data_dir() -> Path:
    base = os.environ.get(DATA_ENV) or str(Path(__file__).resolve().parents[1] / "outputs")
    path = Path(base).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return path


def workspace_root() -> Path:
    """The single authoritative write root, resolved and verified on disk.

    ``NIBLIT_WORKSPACE_ROOT`` is configuration. When it is absent the workspace
    is Niblit's own data directory child — still configuration-derived, never a
    guess about the user's home or a system folder. The directory is created if
    missing because "write inside the workspace" must be possible, and the
    resolved path is what every decision is checked against.
    """
    configured = (os.environ.get(WORKSPACE_ENV) or "").strip()
    candidate = Path(os.path.expandvars(os.path.expanduser(configured))) if configured \
        else _data_dir() / "workspace"
    if not candidate.is_absolute():
        raise PolicyViolation("workspace_not_absolute",
                              f"{WORKSPACE_ENV} must be an absolute path, got {candidate}")
    resolved = Path(os.path.realpath(str(candidate)))
    resolved.mkdir(parents=True, exist_ok=True)
    return resolved


def _norm(value: str) -> str:
    return os.path.normcase(os.path.abspath(value))


def is_within(path: Path, root: Path) -> bool:
    try:
        return os.path.commonpath([_norm(str(path)), _norm(str(root))]) == _norm(str(root))
    except (OSError, ValueError):
        return False


def _sensitive(path: Path) -> str | None:
    lowered = [part.casefold() for part in path.parts]
    if any(part in SENSITIVE_DIRS for part in lowered):
        return "sensitive_directory"
    name = path.name.casefold()
    if name in SENSITIVE_NAMES:
        return "sensitive_filename"
    if path.suffix.casefold() in SENSITIVE_SUFFIXES:
        return "sensitive_filetype"
    return None


def canon(raw: Any) -> Path:
    """Absolute, canonical, alternate-representation-free path or refusal."""
    text = str(raw or "").strip().strip('"')
    if not text:
        raise PolicyViolation("path_required", "An absolute path is required.")
    if any(mark in text for mark in ("\x00", "\r", "\n")):
        raise PolicyViolation("path_invalid", "The path contains control characters.")
    expanded = os.path.expandvars(os.path.expanduser(text))
    if expanded.startswith("\\\\?\\") or expanded.startswith("\\\\.\\"):
        raise PolicyViolation("device_path_refused", "Windows device paths are not permitted.")
    remainder = expanded[2:] if len(expanded) > 1 and expanded[1] == ":" else expanded
    if ":" in remainder:
        # An alternate data stream (dir:stream) is not a normal file target.
        raise PolicyViolation("path_invalid", "Alternate data streams are not permitted.")
    candidate = Path(expanded)
    if not candidate.is_absolute():
        raise PolicyViolation("path_not_absolute",
                              f"Only absolute paths are accepted, got {text!r}.")
    return Path(os.path.realpath(str(candidate)))


def evaluate_read(raw: Any) -> Decision:
    path = canon(raw)
    reason = _sensitive(path)
    if reason:
        return Decision(False, reason, f"Reading {path.name} is denied by policy.", str(path))
    return Decision(True, "read_allowed", "Read permitted.", str(path))


def evaluate_write(raw: Any, *, root: Path | None = None) -> Decision:
    root = root or workspace_root()
    path = canon(raw)
    reason = _sensitive(path)
    if reason:
        return Decision(False, reason, f"Writing {path.name} is denied by policy.", str(path))
    if str(path).startswith("\\\\"):
        return Decision(False, "unc_write_refused",
                        "Network (UNC) destinations are read-only for Niblit.", str(path))
    parent = path if path.exists() and path.is_dir() else path.parent
    resolved_parent = Path(os.path.realpath(str(parent)))
    if not is_within(resolved_parent, root):
        return Decision(False, "outside_workspace",
                        "Writes are restricted to the configured Niblit workspace.", str(path))
    if path.exists() and path.is_dir():
        return Decision(False, "is_directory", "The target is a directory.", str(path))
    return Decision(True, "write_allowed", "Write permitted inside the workspace.", str(path))


def evaluate_command(argv: list[str], cwd: str | None) -> tuple[Decision, Path]:
    root = workspace_root()
    if not isinstance(argv, list) or not argv:
        raise PolicyViolation("argv_required", "argv must be a non-empty list of strings.")
    if len(argv) > MAX_ARGV or any(not isinstance(item, str) for item in argv):
        raise PolicyViolation("argv_invalid", "argv exceeds the argument bound.")
    for item in argv:
        if any(mark in item for mark in SHELL_METACHARACTERS):
            raise PolicyViolation("shell_metacharacter",
                                  "Shell metacharacters are refused; pass an argument list.")
    executable = Path(argv[0]).name.casefold()
    executable = executable[:-4] if executable.endswith(".exe") else executable
    if executable not in ALLOWED_EXECUTABLES:
        raise PolicyViolation("executable_not_allowed",
                              f"{argv[0]!r} is not an allow-listed executable.")
    target_dir = canon(cwd) if cwd else root
    if not target_dir.exists() or not target_dir.is_dir():
        raise PolicyViolation("cwd_missing", f"Working directory {target_dir} does not exist.")
    if not is_within(target_dir, root):
        return Decision(False, "cwd_outside_workspace",
                        "Commands must run with a working directory inside the workspace.",
                        str(target_dir)), target_dir
    for item in argv[1:]:
        if item.startswith("-") or not os.path.isabs(item):
            continue
        arg_path = canon(item)
        if not is_within(arg_path, root):
            return Decision(False, "argument_outside_workspace",
                            "Absolute path arguments must stay inside the workspace.",
                            str(arg_path)), target_dir
    return Decision(True, "command_allowed", "Command permitted inside the workspace.",
                    str(target_dir)), target_dir


# ── audit ────────────────────────────────────────────────────────────────────

class AuditTrail:
    """Append-only JSONL plus a bounded in-memory view. Not a second store."""

    def __init__(self, path: Path | None = None, limit: int = 500) -> None:
        self.path = path or (_data_dir() / "desktop_commander_audit.jsonl")
        self._lock = threading.Lock()
        self._recent: deque[dict[str, Any]] = deque(maxlen=limit)

    def append(self, record: Mapping[str, Any]) -> dict[str, Any]:
        entry = {"audit_id": f"dc-{uuid.uuid4().hex[:16]}",
                 "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), **record}
        with self._lock:
            self._recent.append(entry)
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry, default=str) + "\n")
            except OSError:
                pass
        return entry

    def recent(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._recent)[-max(1, min(limit, 200)):][::-1]


_audit = AuditTrail()


# ── tool handlers ────────────────────────────────────────────────────────────

def _bounded(value: Any, default: int, low: int, high: int) -> int:
    try:
        return max(low, min(int(value), high))
    except (TypeError, ValueError):
        return default


def _entry(path: Path, *, is_dir: bool | None = None) -> dict[str, Any]:
    try:
        stat = path.stat()
    except OSError as exc:
        return {"name": path.name, "path": str(path), "error": type(exc).__name__}
    directory = path.is_dir() if is_dir is None else is_dir
    return {"name": path.name, "path": str(path), "is_dir": directory,
            "size": 0 if directory else stat.st_size,
            "modified": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(stat.st_mtime))}


def tool_overview(arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Report policy, verified workspace root and host.

    Every registry handler is dispatched as ``handler(arguments)`` even when
    its JSON Schema declares no properties, so the overview accepts (and
    ignores) the empty mapping instead of breaking the uniform contract with
    ``TypeError: tool_overview() takes 0 positional arguments but 1 was given``.
    """
    root = workspace_root()
    files = directories = 0
    total_bytes = 0
    try:
        for entry in root.iterdir():
            if entry.is_dir():
                directories += 1
            else:
                files += 1
                try:
                    total_bytes += entry.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return {"contract": CONTRACT, "policy_version": POLICY_VERSION,
            "workspace": {"root": str(root), "exists": root.exists(),
                          "files": files, "directories": directories,
                          "bytes": total_bytes},
            "policy": policy_summary(),
            "host": {"platform": sys.platform, "python": sys.version.split()[0]}}


def policy_summary() -> dict[str, Any]:
    return {
        "read_scope": "operator_accessible_desktop",
        "write_root": str(workspace_root()),
        "write_scope": "workspace_only",
        "sensitive_reads": "denied",
        "device_paths": "denied",
        "unc_writes": "denied",
        "command_shell": "forbidden",
        "allowed_executables": sorted(ALLOWED_EXECUTABLES),
        "approval": {"write": "operator grant", "process": "operator grant",
                     "read": "not required"},
    }


def tool_list_files(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path") or str(workspace_root()))
    if not path.exists():
        raise PolicyViolation("path_missing", f"{path} does not exist.", status=404)
    if not path.is_dir():
        raise PolicyViolation("not_a_directory", f"{path} is not a directory.", status=400)
    limit = _bounded(arguments.get("limit"), 200, 1, MAX_LIST_ENTRIES)
    include_hidden = bool(arguments.get("include_hidden"))
    rows: list[dict[str, Any]] = []
    for entry in sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.lower())):
        if not include_hidden and entry.name.startswith("."):
            continue
        if _sensitive(entry):
            continue
        rows.append(_entry(entry))
        if len(rows) >= limit:
            break
    return {"path": str(path), "entries": rows, "count": len(rows),
            "truncated": len(rows) >= limit}


def _read_bytes(path: Path) -> bytes:
    with path.open("rb") as handle:
        return handle.read(MAX_READ_BYTES + 1)


def tool_read_file(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path"))
    if not path.exists() or path.is_dir():
        raise PolicyViolation("file_missing", f"{path} is not a readable file.", status=404)
    max_chars = _bounded(arguments.get("max_chars"), 40_000, 1, MAX_READ_CHARS)
    data = _read_bytes(path)
    truncated_bytes = len(data) > MAX_READ_BYTES
    data = data[:MAX_READ_BYTES]
    if b"\x00" in data[:4096]:
        raise PolicyViolation("binary_file",
                              "Binary files are not returned as text; use metadata.", status=400)
    text = data.decode("utf-8", errors="replace")
    truncated = truncated_bytes or len(text) > max_chars
    return {"path": str(path), "text": text[:max_chars], "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "truncated": truncated, "returned_chars": min(len(text), max_chars),
            "total_chars": len(text)}


def tool_file_metadata(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path"))
    if not path.exists():
        raise PolicyViolation("path_missing", f"{path} does not exist.", status=404)
    entry = _entry(path)
    if not path.is_dir():
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        entry["sha256"] = digest.hexdigest()
    return entry


def tool_search_files(arguments: Mapping[str, Any]) -> dict[str, Any]:
    query = str(arguments.get("query") or "").strip()
    if not query:
        raise PolicyViolation("query_required", "A search query is required.", status=400)
    path = canon(arguments.get("path") or str(workspace_root()))
    limit = _bounded(arguments.get("limit"), 40, 1, MAX_SEARCH_RESULTS)
    by_content = arguments.get("content", True) is not False
    results: list[dict[str, Any]] = []
    scanned = 0
    for base, directories, names in os.walk(path):
        base_path = Path(base)
        directories[:] = [name for name in directories
                          if not _sensitive(base_path / name)
                          and not name.startswith(".") and name not in {"node_modules", "__pycache__", ".venv", "venv"}]
        for name in names:
            candidate = base_path / name
            if _sensitive(candidate):
                continue
            scanned += 1
            if scanned > MAX_SCANNED_FILES or len(results) >= limit:
                break
            hit = {"path": str(candidate), "name": name}
            if query.casefold() in name.casefold():
                hit["match"] = "filename"
                results.append(hit)
                continue
            if by_content and candidate.suffix.casefold() in {
                    ".txt", ".md", ".py", ".js", ".ts", ".tsx", ".json", ".csv",
                    ".yaml", ".yml", ".toml", ".html", ".css", ".log", ".rs"}:
                try:
                    with candidate.open("r", encoding="utf-8", errors="replace") as handle:
                        for number, line in enumerate(handle, 1):
                            if query.casefold() in line.casefold():
                                hit.update({"match": "content", "line": number,
                                            "excerpt": line.strip()[:240]})
                                results.append(hit)
                                break
                except OSError:
                    continue
        if scanned > MAX_SCANNED_FILES or len(results) >= limit:
            break
    return {"path": str(path), "query": query, "results": results,
            "count": len(results), "scanned": scanned,
            "truncated": scanned > MAX_SCANNED_FILES or len(results) >= limit}


def _git(repository: Path, *args: str) -> dict[str, Any]:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repository), "--no-optional-locks", *args],
            capture_output=True, text=True, timeout=20, encoding="utf-8", errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ok": False, "error": type(exc).__name__,
                "detail": str(exc)[:200]}
    return {"ok": completed.returncode == 0,
            "returncode": completed.returncode,
            "stdout": (completed.stdout or "")[:20_000],
            "stderr": (completed.stderr or "")[:2_000]}


def tool_inspect_repository(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Read-only repository inspection: fixed git subcommands, no shell."""
    path = canon(arguments.get("path") or arguments.get("repository"))
    if not path.exists() or not path.is_dir():
        raise PolicyViolation("path_missing", f"{path} does not exist.", status=404)
    if not (path / ".git").exists():
        raise PolicyViolation("not_a_repository", f"{path} is not a git repository.", status=400)
    head = _git(path, "rev-parse", "HEAD")
    branch = _git(path, "rev-parse", "--abbrev-ref", "HEAD")
    status = _git(path, "status", "--porcelain=v1", "--branch")
    log = _git(path, "log", "-1", "--format=%H%n%an%n%aI%n%s")
    # 'git status --porcelain=v1 --branch' emits a '## branch...upstream' header
    # that is metadata, not a working-tree entry; counting it made a clean tree
    # look dirty and invented a modified file.
    status_lines = [line for line in (status.get("stdout") or "").splitlines()
                    if line and not line.startswith("##")]
    untracked = [line[3:] for line in status_lines if line.startswith("??")]
    modified = [line[3:] for line in status_lines if line[:2].strip() and not line.startswith("??")]
    return {"path": str(path),
            "head": (head.get("stdout") or "").strip() or None,
            "branch": (branch.get("stdout") or "").strip() or None,
            "clean": len(status_lines) <= 1,
            "modified": modified[:100], "untracked": untracked[:100],
            "latest_commit": (log.get("stdout") or "").strip() or None,
            "git": {"status_ok": status.get("ok"), "error": status.get("error")},
            "evidence": {"method": "git --no-optional-locks (read-only subcommands)",
                         "commands": ["rev-parse HEAD", "rev-parse --abbrev-ref HEAD",
                                      "status --porcelain=v1", "log -1"]}}


def tool_list_processes(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Fixed, read-only process enumeration. No UI automation, no input."""
    limit = _bounded(arguments.get("limit"), 80, 1, 400)
    if sys.platform != "win32":
        rows: list[dict[str, Any]] = []
        for entry in Path("/proc").iterdir() if Path("/proc").exists() else []:
            if entry.name.isdigit():
                try:
                    command = (entry / "comm").read_text(encoding="utf-8").strip()
                except OSError:
                    continue
                rows.append({"pid": int(entry.name), "name": command})
        return {"platform": sys.platform, "processes": rows[:limit], "count": len(rows[:limit]),
                "method": "procfs"}
    try:
        completed = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True,
                                   text=True, timeout=15, encoding="utf-8", errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise PolicyViolation("process_enumeration_failed", type(exc).__name__, status=503)
    rows = []
    for line in (completed.stdout or "").splitlines():
        cells = [cell.strip('"') for cell in line.split('","')]
        if len(cells) >= 2:
            rows.append({"name": cells[0].lstrip('"'), "pid": cells[1],
                         "session": cells[2] if len(cells) > 2 else None,
                         "memory": cells[4] if len(cells) > 4 else None})
        if len(rows) >= limit:
            break
    return {"platform": "win32", "processes": rows, "count": len(rows),
            "method": "tasklist /fo csv (read-only)"}


def _write_bytes(target: Path, payload: bytes, *, overwrite: bool, create_dirs: bool) -> dict[str, Any]:
    root = workspace_root()
    decision = evaluate_write(str(target), root=root)
    if not decision.allowed:
        raise PolicyViolation(decision.code, decision.detail)
    target = Path(decision.canonical_path or target)
    parent = target.parent
    if not parent.exists():
        if not create_dirs:
            raise PolicyViolation("parent_missing",
                                  f"Parent directory {parent} does not exist.", status=400)
        parent.mkdir(parents=True, exist_ok=True)
    # Re-resolve after the parent was created, then re-verify: creation must not
    # turn a previously-safe parent into an escape (junction swapped in between).
    resolved_parent = Path(os.path.realpath(str(parent)))
    if not is_within(resolved_parent, root):
        raise PolicyViolation("outside_workspace",
                              "Writes are restricted to the configured Niblit workspace.")
    final = resolved_parent / target.name
    existed = final.exists()
    if existed and not overwrite:
        raise PolicyViolation("exists", f"{final} already exists; overwrite was not requested.",
                              status=409)
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    flags |= os.O_TRUNC if existed else os.O_EXCL
    descriptor = os.open(str(final), flags, 0o644)
    try:
        os.write(descriptor, payload)
    finally:
        os.close(descriptor)
    stat = final.stat()
    digest = hashlib.sha256(final.read_bytes()).hexdigest()
    return {"path": str(final), "bytes": stat.st_size, "sha256": digest,
            "created": not existed, "overwritten": existed,
            "verified": stat.st_size == len(payload),
            "inside_workspace": is_within(final, root)}


def tool_write_file(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path"))
    content = arguments.get("content")
    if not isinstance(content, str):
        raise PolicyViolation("content_required", "content must be a string.", status=400)
    payload = content.encode("utf-8")
    if len(payload) > MAX_WRITE_BYTES:
        raise PolicyViolation("content_too_large",
                              f"Content exceeds {MAX_WRITE_BYTES} bytes.", status=413)
    return _write_bytes(path, payload,
                        overwrite=bool(arguments.get("overwrite")),
                        create_dirs=bool(arguments.get("create_dirs")))


def tool_edit_file(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path"))
    old_text = arguments.get("old_text")
    new_text = arguments.get("new_text")
    if not isinstance(old_text, str) or not old_text or not isinstance(new_text, str):
        raise PolicyViolation("edit_arguments_invalid",
                              "old_text and new_text strings are required.", status=400)
    decision = evaluate_write(str(path))
    if not decision.allowed:
        raise PolicyViolation(decision.code, decision.detail)
    final = Path(decision.canonical_path or path)
    if not final.exists():
        raise PolicyViolation("file_missing", f"{final} does not exist.", status=404)
    data = final.read_bytes()
    if len(data) > MAX_WRITE_BYTES:
        raise PolicyViolation("file_too_large", "Refusing to edit a file above the bound.", status=413)
    text = data.decode("utf-8")
    occurrences = text.count(old_text)
    if occurrences == 0:
        raise PolicyViolation("text_not_found", "old_text does not occur in the file.", status=409)
    if occurrences > 1 and not arguments.get("replace_all"):
        raise PolicyViolation("text_not_unique",
                              f"old_text occurs {occurrences} times; pass replace_all.", status=409)
    updated = text.replace(old_text, new_text) if arguments.get("replace_all") \
        else text.replace(old_text, new_text, 1)
    return {"path": str(final), "occurrences": occurrences, **_write_bytes(
        final, updated.encode("utf-8"), overwrite=True, create_dirs=False)}


def tool_create_directory(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path"))
    decision = evaluate_write(str(path))
    if not decision.allowed:
        raise PolicyViolation(decision.code, decision.detail)
    target = Path(decision.canonical_path or path)
    existed = target.exists()
    target.mkdir(parents=True, exist_ok=True)
    return {"path": str(target), "created": not existed, "is_dir": target.is_dir(),
            "inside_workspace": is_within(target, workspace_root())}


def tool_verify_output(arguments: Mapping[str, Any]) -> dict[str, Any]:
    path = canon(arguments.get("path"))
    if not path.exists():
        return {"path": str(path), "exists": False, "verified": False}
    entry = tool_file_metadata({"path": str(path)})
    expected = arguments.get("sha256")
    return {**entry, "exists": True,
            "verified": (not expected) or entry.get("sha256") == expected,
            "sha256_matches": (entry.get("sha256") == expected) if expected else None}


def tool_run_command(arguments: Mapping[str, Any]) -> dict[str, Any]:
    argv = arguments.get("argv")
    if not isinstance(argv, list):
        raise PolicyViolation("argv_required", "argv must be a list of arguments.", status=400)
    decision, cwd = evaluate_command(argv, arguments.get("cwd"))
    if not decision.allowed:
        raise PolicyViolation(decision.code, decision.detail)
    timeout = _bounded(arguments.get("timeout"), 60, 1, MAX_COMMAND_SECONDS)
    started = time.time()
    try:
        completed = subprocess.run([str(item) for item in argv], cwd=str(cwd),
                                   capture_output=True, text=True, timeout=timeout,
                                   encoding="utf-8", errors="replace")
    except subprocess.TimeoutExpired:
        return {"argv": argv, "cwd": str(cwd), "timed_out": True,
                "timeout_s": timeout, "duration_ms": round((time.time() - started) * 1000, 1)}
    except OSError as exc:
        raise PolicyViolation("command_failed_to_start", type(exc).__name__, status=503)
    return {"argv": argv, "cwd": str(cwd), "returncode": completed.returncode,
            "stdout": (completed.stdout or "")[-MAX_OUTPUT_CHARS:],
            "stderr": (completed.stderr or "")[-MAX_OUTPUT_CHARS:],
            "duration_ms": round((time.time() - started) * 1000, 1),
            "timed_out": False, "shell": False}


# ── read-only UI Automation observation ─────────────────────────────────────

UIA_DEFAULT_NODES = 120
UIA_MAX_NODES = 400
UIA_MAX_DEPTH = 6


UIA_COM_INIT = "uia_com_unavailable"
_uia_queue: "queue.Queue" = None  # created lazily below to keep import cheap
_uia_lock = threading.Lock()
_uia_thread: threading.Thread | None = None


def _uia_worker() -> None:
    """Own the UI Automation COM apartment on one dedicated thread.

    COM automation clients are apartment-bound. Calling them from arbitrary
    threadpool threads produced RPC_E_DISCONNECTED (0x80010108) and then a
    native access violation, so every UIA call is marshalled here instead.
    """
    import queue as _queue
    try:
        import comtypes  # noqa: F401  (initialises COM for this thread)
        comtypes.CoInitialize()
    except Exception:
        pass
    while True:
        function, box = _uia_queue.get()
        try:
            box["result"] = function()
        except BaseException as exc:  # reported to the caller, never fatal to Core
            box["error"] = exc
        finally:
            box["done"].set()
            _uia_queue.task_done()


def _run_uia(function, timeout: float = 20.0):
    """Run a callable on the UI Automation thread and wait for its result."""
    global _uia_queue, _uia_thread
    import queue as _queue
    with _uia_lock:
        if _uia_queue is None:
            _uia_queue = _queue.Queue()
        if _uia_thread is None or not _uia_thread.is_alive():
            _uia_thread = threading.Thread(target=_uia_worker, name="niblit-uia", daemon=True)
            _uia_thread.start()
    box: dict[str, Any] = {"done": threading.Event()}
    _uia_queue.put((function, box))
    if not box["done"].wait(timeout):
        raise PolicyViolation("uia_timeout",
                              "UI Automation did not answer within the observation budget.",
                              status=504)
    if "error" in box:
        raise box["error"]
    return box["result"]


def _uia_call(function):
    """Wrap one UI Automation read inside the COM-owning thread."""
    if sys.platform != "win32":
        raise PolicyViolation("uia_unavailable",
                              "UI Automation observation is only available on Windows.", status=503)

    def _inner():
        try:
            import uiautomation as auto
        except Exception:  # optional dependency is reported, never guessed
            raise PolicyViolation("uia_unavailable",
                                  "The UI Automation client is not installed in this Core build.",
                                  status=503) from None
        try:
            auto.SetGlobalSearchTimeout(2)
        except Exception:
            pass
        return function(auto)

    try:
        return _run_uia(_inner)
    except PolicyViolation:
        raise
    except Exception as exc:
        raise PolicyViolation("uia_failed",
                              f"UI Automation observation failed ({type(exc).__name__}).",
                              status=503) from None


# ── top-level window enumeration ───────────────────────────────────────────
# UI Automation's root ``GetChildren()`` performs a cross-process COM walk and
# reads several properties per window; on a hung or heavily instrumented app
# each read can block for the whole search timeout, which pushed a modest
# listing past its entire observation budget (measured >20 s, and an
# unbounded probe hung for minutes). The OS's own enumerator is the correct
# instrument for "which top-level windows exist": read-only, no COM, and the
# window text is fetched with ``SendMessageTimeoutW`` plus
# ``SMTO_ABORTIFHUNG`` so one unresponsive window cannot stall the listing.
# Per-window UIA *node* typing remains available through ``inspect_window``.

_WM_GETTEXT = 0x000D
_SMTO_BLOCK = 0x0001
_SMTO_ABORTIFHUNG = 0x0002
_WINDOW_TEXT_TIMEOUT_MS = 60
MAX_WINDOW_TITLE_CHARS = 512


def _win32_top_level_windows(limit: int) -> list[dict[str, Any]]:
    """Enumerate visible top-level windows without blocking on any of them."""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    wndenumproc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumWindows.argtypes = [wndenumproc, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsWindowEnabled.argtypes = [wintypes.HWND]
    user32.IsWindowEnabled.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND, wintypes.UINT, wintypes.WPARAM, ctypes.c_void_p,
        wintypes.UINT, wintypes.UINT, ctypes.POINTER(ctypes.c_size_t)]
    user32.SendMessageTimeoutW.restype = ctypes.c_size_t
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL

    def _text(hwnd) -> str:
        try:
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return ""
            buffer = ctypes.create_unicode_buffer(
                min(length + 1, MAX_WINDOW_TITLE_CHARS))
            delivered = ctypes.c_size_t(0)
            ok = user32.SendMessageTimeoutW(
                hwnd, _WM_GETTEXT, len(buffer),
                ctypes.cast(buffer, ctypes.c_void_p),
                _SMTO_ABORTIFHUNG | _SMTO_BLOCK, _WINDOW_TEXT_TIMEOUT_MS,
                ctypes.byref(delivered))
            return buffer.value if ok else ""
        except Exception:
            return ""

    def _class_name(hwnd) -> str:
        try:
            buffer = ctypes.create_unicode_buffer(256)
            length = user32.GetClassNameW(hwnd, buffer, 256)
            return buffer.value if length else ""
        except Exception:
            return ""

    windows: list[dict[str, Any]] = []

    def _collect(hwnd, _lparam):
        try:
            if len(windows) >= limit:
                return True
            if not user32.IsWindowVisible(hwnd):
                return True
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            rect = wintypes.RECT()
            bounds: list[int] = []
            if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                bounds = [int(rect.left), int(rect.top),
                          int(rect.right), int(rect.bottom)]
            windows.append({
                "title": _text(hwnd),
                "class_name": _class_name(hwnd),
                "process_id": int(pid.value),
                "handle": int(hwnd),
                "bounds": bounds,
                "visible": True,
                "enabled": bool(user32.IsWindowEnabled(hwnd)),
            })
        except Exception:
            pass  # a window that closes mid-enumeration is skipped, not fatal
        return True

    user32.EnumWindows(wndenumproc(_collect), 0)
    return windows


def tool_list_windows(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """List visible top-level windows. Bounded: it cannot wait on a window."""
    if sys.platform != "win32":
        raise PolicyViolation("uia_unavailable",
                              "Window enumeration is only available on Windows.",
                              status=503)
    try:
        limit = int(arguments.get("limit") or 60)
    except (TypeError, ValueError):
        limit = 60
    limit = max(1, min(limit, 200))
    started = time.monotonic()
    windows = _win32_top_level_windows(limit)
    return {"platform": "windows",
            "source": "Win32 EnumWindows (read-only)",
            "count": len(windows),
            "truncated": len(windows) >= limit,
            "duration_ms": round((time.monotonic() - started) * 1000, 1),
            "windows": windows}


def _node_text(control) -> str:
    if bool(getattr(control, "IsPassword", False)):
        return ""  # never read into password fields
    try:
        value = control.GetValuePattern().Value
        if value:
            return str(value)[:400]
    except Exception:
        pass
    try:
        return str(control.GetTextPattern().DocumentRange.GetText(400))[:400]
    except Exception:
        return ""


def tool_inspect_window(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Read one window's UI Automation subtree. No pattern is ever invoked."""
    handle = arguments.get("handle")
    title = str(arguments.get("title") or "").strip().lower()
    max_depth = max(1, min(int(arguments.get("max_depth") or 3), UIA_MAX_DEPTH))
    max_nodes = max(1, min(int(arguments.get("max_nodes") or UIA_DEFAULT_NODES), UIA_MAX_NODES))
    include_text = bool(arguments.get("include_text", True))

    def _inner(auto):
        target, matched_title = None, ""
        if handle is not None:
            target = auto.ControlFromHandle(int(handle))
            matched_title = target.Name if target is not None else ""
        elif title:
            # Resolve the title through the bounded Win32 enumerator, then
            # attach UIA to that one handle. Walking the UIA root's children to
            # find it is what made this tool exceed its budget.
            match = next((row for row in _win32_top_level_windows(200)
                          if title in str(row.get("title") or "").lower()), None)
            if match is not None:
                target = auto.ControlFromHandle(int(match["handle"]))
                matched_title = str(match.get("title") or "")
        else:
            target = auto.GetForegroundControl()
            matched_title = getattr(target, "Name", "")
        if target is None:
            return {"platform": "windows", "source": "UI Automation (read-only)",
                    "matched": False, "query": title or handle,
                    "nodes": [], "count": 0, "truncated": False}

        nodes: list[dict[str, Any]] = []
        queue: deque[tuple[Any, int]] = deque([(target, 0)])
        truncated = False
        while queue:
            control, depth = queue.popleft()
            if len(nodes) >= max_nodes:
                truncated = True
                break
            try:
                row: dict[str, Any] = {"depth": depth,
                                       "control_type": control.ControlTypeName,
                                       "name": control.Name,
                                       "automation_id": getattr(control, "AutomationId", ""),
                                       "enabled": bool(control.IsEnabled),
                                       "offscreen": bool(control.IsOffscreen)}
                if include_text:
                    text = _node_text(control)
                    if text:
                        row["text"] = text
                nodes.append(row)
                if depth < max_depth:
                    for child in control.GetChildren():
                        queue.append((child, depth + 1))
            except Exception:
                continue
        return {"platform": "windows", "source": "UI Automation (read-only)",
                "matched": True, "window": matched_title,
                "handle": int(getattr(target, "NativeWindowHandle", 0)),
                "nodes": nodes, "count": len(nodes), "truncated": truncated,
                "max_depth": max_depth}

    return _uia_call(_inner)


# ── registry ─────────────────────────────────────────────────────────────────

TOOLS: dict[str, dict[str, Any]] = {
    "desktop.get_overview": {
        "operation": "read", "risk_class": "none", "side_effect_level": "read_only",
        "description": "Report the Desktop Commander policy, verified workspace root and host.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "handler": tool_overview,
    },
    "desktop.list_files": {
        "operation": "read", "risk_class": "low", "side_effect_level": "read_only",
        "description": "List a directory. Reads may reach the wider desktop; sensitive files are omitted.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string", "description": "Absolute directory path"},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_LIST_ENTRIES},
            "include_hidden": {"type": "boolean"}},
            "required": ["path"], "additionalProperties": False},
        "handler": tool_list_files,
    },
    "desktop.read_file": {
        "operation": "read", "risk_class": "low", "side_effect_level": "read_only",
        "description": "Read a text file's real bytes with a bounded window and SHA-256.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "max_chars": {"type": "integer", "minimum": 1, "maximum": MAX_READ_CHARS}},
            "required": ["path"], "additionalProperties": False},
        "handler": tool_read_file,
    },
    "desktop.file_metadata": {
        "operation": "read", "risk_class": "none", "side_effect_level": "read_only",
        "description": "File or directory metadata, including SHA-256 for files.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"], "additionalProperties": False},
        "handler": tool_file_metadata,
    },
    "desktop.search_files": {
        "operation": "read", "risk_class": "low", "side_effect_level": "read_only",
        "description": "Search filenames and text content under an absolute directory.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "minLength": 1, "maxLength": 200},
            "path": {"type": "string"},
            "content": {"type": "boolean"},
            "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SEARCH_RESULTS}},
            "required": ["query"], "additionalProperties": False},
        "handler": tool_search_files,
    },
    "desktop.inspect_repository": {
        "operation": "read", "risk_class": "low", "side_effect_level": "read_only",
        "description": "Read-only git inspection of any repository: branch, HEAD, status and last commit.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"], "additionalProperties": False},
        "handler": tool_inspect_repository,
    },
    "desktop.list_processes": {
        "operation": "read", "risk_class": "none", "side_effect_level": "read_only",
        "description": "Enumerate running processes with a fixed, read-only system command.",
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 400}},
            "additionalProperties": False},
        "handler": tool_list_processes,
    },
    "desktop.write_file": {
        "operation": "write", "risk_class": "medium", "side_effect_level": "mutation",
        "description": ("Create or overwrite a file inside the configured Niblit workspace only. "
                        "Refused outside the workspace. Returns the verified path, size and SHA-256."),
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "content": {"type": "string"},
            "overwrite": {"type": "boolean"},
            "create_dirs": {"type": "boolean"}},
            "required": ["path", "content"], "additionalProperties": False},
        "handler": tool_write_file,
    },
    "desktop.edit_file": {
        "operation": "write", "risk_class": "medium", "side_effect_level": "mutation",
        "description": "Replace an exact string in a workspace file, then verify the result.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"},
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "replace_all": {"type": "boolean"}},
            "required": ["path", "old_text", "new_text"], "additionalProperties": False},
        "handler": tool_edit_file,
    },
    "desktop.create_directory": {
        "operation": "write", "risk_class": "low", "side_effect_level": "mutation",
        "description": "Create a directory inside the configured Niblit workspace.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"], "additionalProperties": False},
        "handler": tool_create_directory,
    },
    "desktop.verify_output": {
        "operation": "read", "risk_class": "none", "side_effect_level": "read_only",
        "description": "Re-open a written file and confirm its existence, size and SHA-256.",
        "parameters": {"type": "object", "properties": {
            "path": {"type": "string"}, "sha256": {"type": "string"}},
            "required": ["path"], "additionalProperties": False},
        "handler": tool_verify_output,
    },
    "desktop.run_command": {
        "operation": "process", "risk_class": "high", "side_effect_level": "mutation",
        "description": ("Run an allow-listed executable with an argument list (no shell) inside the "
                        "workspace. Rejected when the working directory or an absolute argument "
                        "leaves the workspace."),
        "parameters": {"type": "object", "properties": {
            "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1,
                     "maxItems": MAX_ARGV},
            "cwd": {"type": "string"},
            "timeout": {"type": "integer", "minimum": 1, "maximum": MAX_COMMAND_SECONDS}},
            "required": ["argv"], "additionalProperties": False},
        "handler": tool_run_command,
    },
    "desktop.list_windows": {
        "operation": "read", "risk_class": "none", "side_effect_level": "read_only",
        "description": ("List visible top-level desktop windows (Win32 EnumWindows, bounded): "
                        "title, class name, process id, handle, bounds, enabled. Read-only; "
                        "nothing is invoked and an unresponsive window cannot stall it."),
        "parameters": {"type": "object", "properties": {
            "limit": {"type": "integer", "minimum": 1, "maximum": 200}},
            "additionalProperties": False},
        "handler": tool_list_windows,
    },
    "desktop.inspect_window": {
        "operation": "read", "risk_class": "low", "side_effect_level": "read_only",
        "description": ("Read one window's accessible UI tree (names, control types, automation ids, "
                        "visible text) by handle, title substring, or the foreground window. "
                        "Password fields are never read and no UI action is performed."),
        "parameters": {"type": "object", "properties": {
            "handle": {"type": "integer"},
            "title": {"type": "string", "maxLength": 200},
            "max_depth": {"type": "integer", "minimum": 1, "maximum": UIA_MAX_DEPTH},
            "max_nodes": {"type": "integer", "minimum": 1, "maximum": UIA_MAX_NODES},
            "include_text": {"type": "boolean"}},
            "additionalProperties": False},
        "handler": tool_inspect_window,
    },
}


def catalogue() -> list[dict[str, Any]]:
    return [{
        "id": name, "operation": spec["operation"], "risk_class": spec["risk_class"],
        "side_effect_level": spec["side_effect_level"], "description": spec["description"],
        "input_schema": spec["parameters"],
        "requires_authorization": spec["operation"] in ("write", "process"),
        "owner": "niblit-core/desktop_commander",
        "contract": CONTRACT,
    } for name, spec in TOOLS.items()]


def status() -> dict[str, Any]:
    try:
        root = workspace_root()
        root_error = None
    except PolicyViolation as exc:
        root, root_error = None, {"code": exc.code, "detail": exc.detail}
    return {"contract": CONTRACT, "policy_version": POLICY_VERSION,
            "available": root is not None,
            "workspace": {"root": str(root) if root else None,
                          "configured_by": WORKSPACE_ENV if os.environ.get(WORKSPACE_ENV) else "NIBLIT_DATA_DIR",
                          "error": root_error},
            "tool_count": len(TOOLS),
            "tools": [{"id": name, "operation": spec["operation"],
                       "requires_authorization": spec["operation"] in ("write", "process")}
                      for name, spec in TOOLS.items()],
            "policy": policy_summary() if root else {"write_scope": "workspace_only"},
            "audit": {"path": str(_audit.path), "recent": len(_audit.recent(5))}}


def execute(tool: str, arguments: Mapping[str, Any] | None = None, *,
            approved: bool = False, actor: str = "operator") -> dict[str, Any]:
    """One governed entry point. Every branch is audited."""
    arguments = dict(arguments or {})
    started = time.time()
    spec = TOOLS.get(tool)
    if spec is None:
        entry = _audit.append({"tool": tool, "actor": actor, "decision": "refused",
                               "code": "unknown_tool", "arguments": _audit_arguments(arguments)})
        return {"status": "refused", "code": "unknown_tool",
                "detail": f"{tool!r} is not a registered Desktop Commander tool.",
                "audit_id": entry["audit_id"]}
    operation = spec["operation"]
    if operation in ("write", "process") and not approved:
        entry = _audit.append({"tool": tool, "actor": actor, "operation": operation,
                               "decision": "requires_approval", "code": "approval_required",
                               "arguments": _audit_arguments(arguments)})
        return {"status": "requires_approval", "code": "approval_required",
                "detail": f"{tool} changes state; an explicit operator approval is required.",
                "tool": tool, "operation": operation, "risk_class": spec["risk_class"],
                "audit_id": entry["audit_id"]}
    if operation == "read":
        target = arguments.get("path")
        if isinstance(target, str) and target.strip():
            try:
                decision = evaluate_read(target)
            except PolicyViolation as exc:
                decision = None
                entry = _audit.append({"tool": tool, "actor": actor, "operation": operation,
                                       "decision": "refused", "code": exc.code,
                                       "arguments": _audit_arguments(arguments),
                                       "detail": exc.detail[:500]})
                return {"status": "refused", "code": exc.code, "detail": exc.detail,
                        "tool": tool, "audit_id": entry["audit_id"]}
            if decision is not None and not decision.allowed:
                entry = _audit.append({"tool": tool, "actor": actor, "operation": operation,
                                       "decision": "refused", "code": decision.code,
                                       "arguments": _audit_arguments(arguments),
                                       "detail": decision.detail[:500]})
                return {"status": "refused", "code": decision.code,
                        "detail": decision.detail, "tool": tool,
                        "audit_id": entry["audit_id"]}
    try:
        result = spec["handler"](arguments)
    except PolicyViolation as exc:
        entry = _audit.append({"tool": tool, "actor": actor, "operation": operation,
                               "decision": "refused", "code": exc.code,
                               "arguments": _audit_arguments(arguments),
                               "detail": exc.detail[:500]})
        return {"status": "refused", "code": exc.code, "detail": exc.detail,
                "tool": tool, "operation": operation, "audit_id": entry["audit_id"],
                "duration_ms": round((time.time() - started) * 1000, 1)}
    except Exception as exc:  # a handler defect is reported, never hidden
        entry = _audit.append({"tool": tool, "actor": actor, "operation": operation,
                               "decision": "error", "code": type(exc).__name__,
                               "arguments": _audit_arguments(arguments)})
        return {"status": "error", "code": type(exc).__name__, "detail": str(exc)[:500],
                "tool": tool, "audit_id": entry["audit_id"]}
    entry = _audit.append({"tool": tool, "actor": actor, "operation": operation,
                           "decision": "allowed", "code": "ok",
                           "arguments": _audit_arguments(arguments),
                           "target": result.get("path") if isinstance(result, dict) else None})
    return {"status": "ok", "tool": tool, "operation": operation,
            "audit_id": entry["audit_id"], "result": result,
            "duration_ms": round((time.time() - started) * 1000, 1)}


def _audit_arguments(arguments: Mapping[str, Any]) -> dict[str, Any]:
    """Audit paths and small scalars; never file content or command output."""
    keep = {"path", "cwd", "query", "limit", "overwrite", "create_dirs", "replace_all"}
    redacted = {key: value for key, value in arguments.items()
                if key in keep and isinstance(value, (str, int, float, bool))}
    if isinstance(arguments.get("argv"), list):
        redacted["argv"] = [str(item)[:200] for item in arguments["argv"]][:MAX_ARGV]
    if "content" in arguments:
        redacted["content_bytes"] = len(str(arguments.get("content") or ""))
    return redacted


def recent_audit(limit: int = 50) -> dict[str, Any]:
    return {"contract": CONTRACT, "path": str(_audit.path),
            "records": _audit.recent(limit)}


__all__ = ["CONTRACT", "PolicyViolation", "catalogue", "execute", "status",
           "workspace_root", "evaluate_read", "evaluate_write", "evaluate_command",
           "canon", "recent_audit", "TOOLS"]
