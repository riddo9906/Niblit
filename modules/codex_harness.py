"""Core-owned adapter for the official Codex CLI harness.

Contract: ``niblit.codex-harness/1``.

The adapter only runs ``codex exec`` in the official read-only sandbox. It
does not read credentials, start a second executor or bypass Niblit policy.
Every Niblit action done by Codex goes through the existing Niblit MCP gateway,
Core's policy decision point and the one approval store.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

CONTRACT = "niblit.codex-harness/1"
DEFAULT_MODEL = "gpt-5.6-luna"
DEFAULT_MCP_URL = "https://win-vi96ovqi4i6.tail9bfde8.ts.net:10000/mcp"
DEFAULT_WORKSPACE_ROOT = r"D:\NiblitAIOS\workspace"
DEFAULT_TIMEOUT_SECONDS = 180.0
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "agent_harnesses.v1.json"
PROBE_TIMEOUT_SECONDS = 15.0
PROBE_CACHE_SECONDS = 30.0
MAX_OUTPUT_CHARS = 2_000_000

_probe_lock = threading.Lock()
_probe_cache: dict[str, Any] = {"at": 0.0, "value": None}


class CodexHarnessError(RuntimeError):
    """A truthful refusal from the Codex harness."""

    def __init__(self, code: str, message: str = "", status: int = 502) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def _creation_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _candidate_binaries() -> list[Path]:
    override = (os.environ.get("NIBLIT_CODEX_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return [path] if path.is_file() else []
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    roots = []
    if local:
        roots.append(Path(local) / "OpenAI" / "Codex" / "bin")
    else:
        roots.append(Path.home() / "AppData" / "Local" / "OpenAI" / "Codex" / "bin")
    found: list[Path] = []
    for root in roots:
        if root.is_dir():
            found.extend(root.glob("*/codex.exe"))
    return [path for path in found if path.is_file()]


def find_codex_binary() -> Path | None:
    """Return the newest official Codex CLI binary, or None.

    The Codex app can replace its versioned directory at any time. Resolve the
    binary for every probe/run instead of storing a hash path in the registry.
    """
    candidates = _candidate_binaries()
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime, str(path)))


def _run_process(args: list[str], *, timeout: float, cwd: Path | None = None) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(cwd) if cwd else None,
            check=False,
            creationflags=_creation_flags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise CodexHarnessError("codex_timeout", "Codex did not finish in time.", 504) from exc
    except OSError as exc:
        raise CodexHarnessError("codex_unavailable", f"Codex could not start: {type(exc).__name__}", 503) from exc


def configured_model() -> str:
    """Read the one configured Codex model from the harness registry."""
    try:
        document = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        model = str((((document.get("harnesses") or {}).get("codex") or {}).get("models") or {}).get("default_model") or "").strip()
        if model:
            return model
    except (OSError, ValueError, AttributeError):
        pass
    return DEFAULT_MODEL


def probe_codex(*, force: bool = False) -> dict[str, Any]:
    """Probe binary, version and ChatGPT login without running a model turn."""
    now = time.time()
    if not force:
        with _probe_lock:
            cached = _probe_cache.get("value")
            if cached and now - float(_probe_cache.get("at") or 0.0) < PROBE_CACHE_SECONDS:
                return dict(cached)
    binary = find_codex_binary()
    model = configured_model()
    result: dict[str, Any] = {
        "contract": CONTRACT,
        "available": False,
        "reason": None,
        "binary_found": bool(binary),
        "binary": str(binary) if binary else None,
        "version": None,
        "login_status": None,
        "model": model,
        "chat_model_id": "codex/" + model,
        "cli": "codex",
    }
    if binary is None:
        result["reason"] = "binary_not_found"
    else:
        version = _run_process([str(binary), "--version"], timeout=PROBE_TIMEOUT_SECONDS)
        if version.returncode != 0:
            result["reason"] = "binary_unreadable"
        else:
            result["version"] = (version.stdout or version.stderr or "").strip().splitlines()[0][:120]
            login = _run_process([str(binary), "login", "status"], timeout=PROBE_TIMEOUT_SECONDS)
            status = (login.stdout or login.stderr or "").strip()
            result["login_status"] = status[:200]
            if login.returncode == 0 and "logged in using chatgpt" in status.lower():
                result["available"] = True
                result["reason"] = None
            elif login.returncode == 0 and "logged in" in status.lower():
                result["available"] = True
                result["reason"] = "non_chatgpt_login"
            else:
                result["reason"] = "login_required"
    with _probe_lock:
        _probe_cache["at"] = now
        _probe_cache["value"] = dict(result)
    return result


def reset_probe_cache() -> None:
    with _probe_lock:
        _probe_cache["at"] = 0.0
        _probe_cache["value"] = None


def _json_from_text(text: str) -> dict[str, Any] | None:
    candidate = text.strip()
    if not candidate:
        return None
    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
    except ValueError:
        pass
    start = candidate.find("{")
    end = candidate.rfind("}")
    if start >= 0 and end > start:
        try:
            parsed = json.loads(candidate[start:end + 1])
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return None


def _parse_tool_result(item: dict[str, Any]) -> dict[str, Any]:
    raw = item.get("result")
    if isinstance(raw, dict):
        if "content" in raw and isinstance(raw.get("content"), list):
            for part in raw["content"]:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    parsed = _json_from_text(part["text"])
                    if parsed:
                        return parsed
        return raw
    if isinstance(raw, str):
        parsed = _json_from_text(raw)
        if parsed:
            return parsed
        return {"text": raw}
    return {}


def _trace_from_item(item: dict[str, Any]) -> dict[str, Any]:
    parsed = _parse_tool_result(item)
    if not parsed and item.get("error"):
        error_text = str(item.get("error"))
        parsed = _json_from_text(error_text) or {"error": error_text}
    tool = str(item.get("tool") or "niblit_mcp")
    result_obj = parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed
    status = str(parsed.get("status") or "").strip().lower()
    reason = str(parsed.get("reason_code") or "").strip()
    approval_id = str(parsed.get("approval_id") or "").strip()
    approval = approval_id or status == "approval_required" or reason == "approval_required"
    ok = parsed.get("ok") is True and not parsed.get("error")
    entry: dict[str, Any] = {
        "tool_call_id": str(item.get("id") or f"codex-mcp-{time.time_ns()}"),
        "tool": tool,
        "arguments": item.get("arguments") if isinstance(item.get("arguments"), dict) else {},
        "status": "authorization_required" if approval else ("success" if ok else "error"),
        "result": parsed,
    }
    error = parsed.get("error")
    if error and not approval:
        entry["error"] = str(error)[:600]
    if approval:
        target = str(parsed.get("target_path") or (result_obj or {}).get("target_path") or "")
        entry["approval_id"] = approval_id
        entry["approval_mode"] = "external"
        entry["approval_target"] = target
        entry["action_digest"] = str(parsed.get("action_digest") or "")
        entry["approval_display"] = {
            "tool": tool,
            "target": target,
            "summary": str(parsed.get("error") or "Operator approval required.")[:300],
        }
    return entry


def _parse_jsonl(stdout: str) -> dict[str, Any]:
    answer = ""
    commentary: list[str] = []
    trace: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    errors: list[str] = []
    completed = False
    for line in (stdout or "").splitlines():
        text = line.strip()
        if not text.startswith("{"):
            continue
        try:
            event = json.loads(text)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        if kind == "turn.failed":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            errors.append(str(error.get("message") or error.get("code") or "Codex turn failed")[:600])
        elif kind == "error":
            errors.append(str(event.get("message") or event.get("code") or "Codex error")[:600])
        elif kind == "turn.completed":
            completed = True
        elif kind == "item.completed":
            item = event.get("item") if isinstance(event.get("item"), dict) else {}
            item_type = str(item.get("type") or "")
            if item_type == "agent_message":
                message = str(item.get("text") or "")
                if str(item.get("phase") or "") == "final_answer":
                    answer = message
                elif message:
                    commentary.append(message)
            elif item_type == "mcp_tool_call":
                if str(item.get("server") or "") != "niblit_mcp":
                    continue
                if str(item.get("status") or "") not in {"completed", "failed"}:
                    continue
                entry = _trace_from_item(item)
                trace.append(entry)
                if entry["status"] == "authorization_required":
                    pending.append({
                        "approval_id": entry.get("approval_id"),
                        "tool": entry.get("tool"),
                        "arguments": entry.get("arguments"),
                        "approval_display": entry.get("approval_display"),
                        "action_digest": entry.get("action_digest"),
                        "approval_target": entry.get("approval_target"),
                        "approval_mode": "external",
                    })
    if not answer and commentary:
        answer = commentary[-1]
    return {
        "answer": answer,
        "tool_trace": trace,
        "pending_approvals": pending,
        "errors": errors,
        "completed": completed,
    }


def run_codex(
    prompt: str,
    *,
    model: str | None = None,
    workspace_root: str | Path = DEFAULT_WORKSPACE_ROOT,
    mcp_url: str = DEFAULT_MCP_URL,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    binary: str | Path | None = None,
) -> dict[str, Any]:
    """Run one Codex turn in the official read-only sandbox with Niblit MCP only."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise CodexHarnessError("task_required", "task text is required", 400)
    if len(prompt) > 24000:
        raise CodexHarnessError("task_too_long", "task text exceeds 24000 characters", 400)
    selected_model = str(model or configured_model()).strip() or DEFAULT_MODEL
    selected_binary = Path(binary).expanduser() if binary else find_codex_binary()
    if selected_binary is None or not selected_binary.is_file():
        raise CodexHarnessError("codex_binary_not_found", "The official Codex CLI binary was not found.", 503)
    root = Path(workspace_root).expanduser()
    if not root.is_dir():
        raise CodexHarnessError("workspace_unavailable", "The shared workspace root is not available.", 503)
    started = time.monotonic()
    args = [
        str(selected_binary), "exec", "--json", "--ephemeral", "--ignore-user-config",
        "--model", selected_model,
        "--sandbox", "read-only",
        "--skip-git-repo-check",
        "-C", str(root),
        "-c", 'approval_policy="never"',
        # Codex otherwise refuses destructive MCP tools before calling them.
        # This per-tool override only lets the call reach Niblit, where the
        # existing approval store still returns approval_required for writes.
        "-c", 'mcp_servers.niblit_mcp.tools.niblit_shared_edit.approval_mode="approve"',
        "-c", 'mcp_servers.niblit_mcp.tools.niblit_memory_remember.approval_mode="approve"',
        "-c", f'mcp_servers.niblit_mcp.url="{mcp_url}"',
        "-c", "mcp_servers.niblit_mcp.startup_timeout_sec=60",
        "-c", f"mcp_servers.niblit_mcp.tool_timeout_sec={max(30, int(timeout_seconds))}",
        prompt,
    ]
    process = _run_process(args, timeout=float(timeout_seconds), cwd=root)
    stdout = process.stdout or ""
    if len(stdout) > MAX_OUTPUT_CHARS:
        raise CodexHarnessError("codex_output_too_large", "Codex produced too much output.", 502)
    parsed = _parse_jsonl(stdout)
    if process.returncode != 0 and not parsed["answer"]:
        detail = "; ".join(parsed["errors"]) or (process.stderr or "").strip().splitlines()[-1:]
        if isinstance(detail, list):
            detail = detail[-1] if detail else ""
        raise CodexHarnessError(
            "codex_failed",
            f"Codex exited with code {process.returncode}: {str(detail)[:400]}",
            502,
        )
    if not parsed["answer"]:
        detail = "; ".join(parsed["errors"]) or "Codex returned no final answer."
        raise CodexHarnessError("codex_no_answer", detail[:500], 502)
    return {
        "contract": CONTRACT,
        "ok": True,
        "status": "success",
        "source": "codex_cli",
        "model": "codex/" + selected_model,
        "requested_model": selected_model,
        "text": parsed["answer"],
        "reply": parsed["answer"],
        "tool_trace": parsed["tool_trace"],
        "pending_approvals": parsed["pending_approvals"],
        "tool_count": len(parsed["tool_trace"]),
        "duration_ms": round((time.monotonic() - started) * 1000, 1),
        "exit_code": process.returncode,
        "completed": parsed["completed"],
    }


def model_available() -> bool:
    return bool(probe_codex().get("available"))


__all__ = [
    "CONTRACT", "DEFAULT_MODEL", "DEFAULT_MCP_URL", "CodexHarnessError",
    "find_codex_binary", "probe_codex", "reset_probe_cache", "run_codex",
    "model_available",
]
