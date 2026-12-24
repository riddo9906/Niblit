"""Core-owned adapter for the official Antigravity CLI harness.

Contract: ``niblit.antigravity-harness/1``.

The adapter finds the official ``agy`` CLI at call time and runs one headless
turn via ``agy -p ... --output-format stream-json`` inside the shared Niblit
workspace. It never edits Antigravity configuration, never reads or prints its
auth files, and never lets the CLI take over a shell: terminal sandboxing and
session-only permissions deny shell/file/url tools and allow only the
``niblit`` MCP server. Every Niblit action therefore goes through the existing
MCP gateway, Core policy and the one approval store.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

CONTRACT = "niblit.antigravity-harness/1"
DEFAULT_MODEL = "gemini-helium-low"
DEFAULT_WORKSPACE_ROOT = r"D:\NiblitAIOS\workspace"
DEFAULT_TIMEOUT_SECONDS = 180.0
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "agent_harnesses.v1.json"
PROBE_TIMEOUT_SECONDS = 15.0
PROBE_CACHE_SECONDS = 30.0
MAX_OUTPUT_CHARS = 2_000_000
MCP_SERVER_NAME = "niblit"
ANTIGRAVITY_PERMISSIONS = {
    "permissions": {
        "allow": ["mcp(niblit/*)"],
        "deny": [
            "command(*)", "write_file(*)", "read_url(*)", "execute_url(*)",
            "download_url(*)", "unsandboxed(*)",
        ],
    }
}
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+")

_probe_lock = threading.Lock()
_probe_cache: dict[str, Any] = {"at": 0.0, "value": None}


class AntigravityHarnessError(RuntimeError):
    """A truthful refusal from the Antigravity harness."""

    def __init__(self, code: str, message: str = "", status: int = 502) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def _creation_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _redact(text: str) -> str:
    return _EMAIL_RE.sub("[redacted-email]", str(text or ""))


def _candidate_binaries() -> list[Path]:
    override = (os.environ.get("NIBLIT_ANTIGRAVITY_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        return [path] if path.is_file() else []
    candidates: list[Path] = []
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    roots = [Path(local)] if local else [Path.home() / "AppData" / "Local"]
    for root in roots:
        for relative in (Path("agy") / "bin" / "agy.exe",
                         Path("Programs") / "Antigravity" / "bin" / "agy.exe"):
            path = root / relative
            if path.is_file():
                candidates.append(path)
    for name in ("agy", "agy.exe"):
        found = shutil.which(name)
        if found:
            path = Path(found)
            if path.is_file():
                candidates.append(path)
    unique: dict[str, Path] = {}
    for path in candidates:
        unique[str(path).lower()] = path
    return list(unique.values())


def find_antigravity_binary() -> Path | None:
    """Resolve the official Antigravity CLI at call time, or None."""
    candidates = _candidate_binaries()
    if not candidates:
        return None
    return max(candidates, key=lambda path: (path.stat().st_mtime, str(path)))


def _run_process(args: list[str], *, timeout: float,
                 cwd: Path | None = None) -> subprocess.CompletedProcess:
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
        raise AntigravityHarnessError(
            "antigravity_timeout",
            "Antigravity did not finish in time; it was stopped cleanly.", 504) from exc
    except OSError as exc:
        raise AntigravityHarnessError(
            "antigravity_unavailable",
            f"Antigravity could not start: {type(exc).__name__}", 503) from exc


def _harness_config() -> dict[str, Any]:
    try:
        document = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        harness = ((document.get("harnesses") or {}).get("antigravity") or {})
        return harness if isinstance(harness, dict) else {}
    except (OSError, ValueError, AttributeError):
        return {}


def configured_model() -> str:
    model = str((((_harness_config().get("models") or {}).get("default_model")) or "")).strip()
    return model or DEFAULT_MODEL


def configured_models() -> list[str]:
    models = [str(item) for item in ((_harness_config().get("models") or {}).get("available_models") or [])
              if str(item).strip()]
    return models or [DEFAULT_MODEL]


def _parse_models_output(text: str) -> list[str]:
    models: list[str] = []
    for line in (text or "").splitlines():
        clean = line.strip()
        if not clean or clean.lower().startswith("fetching"):
            continue
        model_id = clean.split("\t", 1)[0].strip()
        if model_id and " " not in model_id and model_id not in models:
            models.append(model_id)
    return models


def _mcp_configured(binary: Path) -> bool | None:
    try:
        listed = _run_process([str(binary), "mcp", "list"], timeout=PROBE_TIMEOUT_SECONDS)
    except AntigravityHarnessError:
        return None
    if listed.returncode != 0:
        return None
    for line in (listed.stdout or "").splitlines():
        fields = line.split()
        if fields and fields[0].lower() == MCP_SERVER_NAME:
            return len(fields) < 3 or "enabled" in fields[2].lower()
    return False


def _mcp_tool_cache_present() -> bool:
    """Official CLI schema cache exists only after niblit MCP connects.

    Antigravity docs: lazy MCP tools write their schemas to
    ``~/.gemini/antigravity-cli/mcp/<serverName>/<toolName>.json`` when a server
    connects. This checks only that documented directory; it never reads auth
    token files or MCP configuration contents.
    """
    cache = Path.home() / ".gemini" / "antigravity-cli" / "mcp" / MCP_SERVER_NAME
    try:
        return cache.is_dir() and any(path.suffix.lower() == ".json"
                                      for path in cache.iterdir() if path.is_file())
    except OSError:
        return False


def probe_antigravity(*, force: bool = False) -> dict[str, Any]:
    """Probe CLI, version, login and model list without reading auth files."""
    now = time.time()
    if not force:
        with _probe_lock:
            cached = _probe_cache.get("value")
            if cached and now - float(_probe_cache.get("at") or 0.0) < PROBE_CACHE_SECONDS:
                return dict(cached)
    binary = find_antigravity_binary()
    model = configured_model()
    result: dict[str, Any] = {
        "contract": CONTRACT,
        "available": False,
        "reason": None,
        "binary_found": bool(binary),
        "binary": str(binary) if binary else None,
        "version": None,
        "login_status": None,
        "models": [],
        "model": model,
        "chat_model_id": "antigravity/" + model,
        "cli": "agy",
        "identity": "antigravity.user",
        "mcp_configured": None,
        "mcp_tools_cached": False,
        "runnable": False,
    }
    if binary is None:
        result["reason"] = "binary_not_found"
    else:
        try:
            version = _run_process([str(binary), "--version"], timeout=PROBE_TIMEOUT_SECONDS)
        except AntigravityHarnessError as exc:
            result["reason"] = "binary_unreadable"
            version = None
        if version is not None:
            if version.returncode != 0:
                result["reason"] = "binary_unreadable"
            else:
                result["version"] = _redact((version.stdout or version.stderr or "").strip()
                                            .splitlines()[0][:120])
                try:
                    login = _run_process([str(binary), "login", "--status"],
                                         timeout=PROBE_TIMEOUT_SECONDS)
                except AntigravityHarnessError:
                    login = None
                if login is not None:
                    status = _redact((login.stdout or login.stderr or "").strip())
                    result["login_status"] = status[:200]
                    lowered = status.lower()
                    if login.returncode == 0 and ("signed in" in lowered or "logged in" in lowered):
                        result["available"] = True
                        result["reason"] = None
                    else:
                        result["reason"] = "login_required"
                else:
                    result["reason"] = "login_probe_failed"
                if result["available"]:
                    try:
                        listed = _run_process([str(binary), "models"],
                                              timeout=PROBE_TIMEOUT_SECONDS)
                    except AntigravityHarnessError:
                        listed = None
                    parsed = _parse_models_output((listed.stdout if listed else "") or "")
                    result["models"] = parsed or configured_models()
                    if model not in result["models"]:
                        model = result["models"][0]
                        result["model"] = model
                        result["chat_model_id"] = "antigravity/" + model
                    result["mcp_configured"] = _mcp_configured(binary)
                    result["mcp_tools_cached"] = _mcp_tool_cache_present()
                    result["runnable"] = bool(result["mcp_tools_cached"])
    with _probe_lock:
        _probe_cache["at"] = now
        _probe_cache["value"] = dict(result)
    return result


def reset_probe_cache() -> None:
    with _probe_lock:
        _probe_cache["at"] = 0.0
        _probe_cache["value"] = None


def _json_from_text(text: str) -> dict[str, Any] | None:
    candidate = str(text or "").strip()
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


def _trace_from_tool(tool_name: str, parameters: dict[str, Any],
                     output: Any, error: Any) -> dict[str, Any] | None:
    """Translate one Antigravity tool step into the shared tool-trace shape."""
    server = str(parameters.get("ServerName") or parameters.get("server_name") or "").strip().lower()
    called = str(parameters.get("ToolName") or parameters.get("tool_name") or "").strip()
    is_niblit = (tool_name.startswith("mcp_niblit_") or tool_name.startswith("niblit_")
                 or (tool_name == "call_mcp_tool" and server == MCP_SERVER_NAME))
    if not is_niblit:
        return None
    if not called:
        called = tool_name.removeprefix("mcp_niblit_") if tool_name.startswith("mcp_niblit_") else tool_name
    arguments = parameters.get("Arguments") or parameters.get("arguments") or {}
    if not isinstance(arguments, dict):
        arguments = {}
    parsed: dict[str, Any] = {}
    if isinstance(output, dict):
        parsed = output
    elif isinstance(output, str):
        parsed = _json_from_text(output) or {"text": output[:2000]}
    if error and not parsed:
        error_text = json.dumps(error, ensure_ascii=False) if isinstance(error, (dict, list)) else str(error)
        parsed = _json_from_text(error_text) or {"error": error_text}
    result_obj = parsed.get("result") if isinstance(parsed.get("result"), dict) else parsed
    status_text = str(parsed.get("status") or "").strip().lower()
    reason = str(parsed.get("reason_code") or "").strip()
    approval_id = str(parsed.get("approval_id") or "").strip()
    approval = approval_id or status_text == "approval_required" or reason == "approval_required"
    ok = parsed.get("ok") is True and not parsed.get("error")
    entry: dict[str, Any] = {
        "tool_call_id": f"antigravity-mcp-{time.time_ns()}",
        "tool": called or "niblit_mcp",
        "arguments": arguments,
        "status": "authorization_required" if approval else ("success" if ok else "error"),
        "result": parsed,
    }
    error_value = parsed.get("error")
    if error_value and not approval:
        entry["error"] = str(error_value)[:600]
    if approval:
        target = str(parsed.get("target_path") or (result_obj or {}).get("target_path") or "")
        entry["approval_id"] = approval_id
        entry["approval_mode"] = "external"
        entry["approval_target"] = target
        entry["action_digest"] = str(parsed.get("action_digest") or "")
        entry["approval_display"] = {
            "tool": called or "niblit_mcp",
            "target": target,
            "summary": str(parsed.get("error") or "Operator approval required.")[:300],
        }
    return entry


def _parse_stream_json(stdout: str) -> dict[str, Any]:
    answer_parts: dict[int, list[str]] = {}
    commentary = ""
    trace: list[dict[str, Any]] = []
    pending: list[dict[str, Any]] = []
    errors: list[str] = []
    init_tools: list[str] = []
    conversation_id = ""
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
        kind = str(event.get("event") or "")
        if kind == "init":
            init = event.get("init") if isinstance(event.get("init"), dict) else {}
            init_tools = [str(item) for item in (init.get("tools") or [])]
            conversation_id = str(event.get("conversation_id") or "")
        elif kind == "step_update":
            step = event.get("step_update") if isinstance(event.get("step_update"), dict) else {}
            step_type = str(step.get("step_type") or "")
            state = str(step.get("state") or "")
            if step_type == "agent_response" and state == "ACTIVE":
                delta = str(step.get("text_delta") or "")
                if delta:
                    commentary += delta
            elif step_type == "agent_response" and state == "DONE":
                index = int(step.get("step_index") or 0)
                answer_parts.setdefault(index, [])
            elif step_type == "tool" and state == "DONE":
                tool_name = str(step.get("tool_name") or "")
                info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
                params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
                entry = _trace_from_tool(tool_name, params, info.get("output"), info.get("error"))
                if entry is None:
                    continue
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
        elif kind == "result":
            result = event.get("result") if isinstance(event.get("result"), dict) else {}
            conversation_id = str(result.get("conversation_id") or conversation_id)
            status = str(result.get("status") or "")
            completed = status == "SUCCESS"
            response = str(result.get("response") or "")
            if response:
                answer_parts[10**9] = [response]
            if not completed:
                error = result.get("error") or status or "Antigravity turn failed"
                errors.append(_redact(str(error))[:600])
    answer = "".join("".join(parts) for _, parts in sorted(answer_parts.items())).strip()
    if not answer and commentary:
        answer = commentary.strip()
    return {
        "answer": answer,
        "commentary": commentary,
        "tool_trace": trace,
        "pending_approvals": pending,
        "errors": errors,
        "completed": completed,
        "init_tools": init_tools,
        "conversation_id": conversation_id,
    }


def run_antigravity(
    prompt: str,
    *,
    model: str | None = None,
    workspace_root: str | Path = DEFAULT_WORKSPACE_ROOT,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    binary: str | Path | None = None,
) -> dict[str, Any]:
    """Run one Antigravity headless turn with sandboxed, MCP-only access."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise AntigravityHarnessError("task_required", "task text is required", 400)
    if len(prompt) > 24000:
        raise AntigravityHarnessError("task_too_long", "task text exceeds 24000 characters", 400)
    selected_model = str(model or configured_model()).strip() or DEFAULT_MODEL
    offered = configured_models()
    if selected_model.startswith("antigravity/"):
        selected_model = selected_model[len("antigravity/"):]
    selected_binary = Path(binary).expanduser() if binary else find_antigravity_binary()
    if selected_binary is None or not selected_binary.is_file():
        raise AntigravityHarnessError(
            "antigravity_binary_not_found",
            "The official Antigravity CLI binary (agy.exe) was not found.", 503)
    root = Path(workspace_root).expanduser()
    if not root.is_dir():
        raise AntigravityHarnessError(
            "workspace_unavailable", "The shared workspace root is not available.", 503)
    mcp_configured = _mcp_configured(selected_binary)
    if mcp_configured is False:
        raise AntigravityHarnessError(
            "antigravity_mcp_not_configured",
            "The niblit MCP server is not configured/enabled in the Antigravity CLI "
            "(agy mcp list). Add the existing Niblit gateway through the official CLI.", 503)
    if not _mcp_tool_cache_present():
        raise AntigravityHarnessError(
            "antigravity_mcp_unavailable",
            "Antigravity CLI has no cached niblit MCP tool schemas "
            "(~/.gemini/antigravity-cli/mcp/niblit is absent). Its niblit server is "
            "configured but has not connected: open `agy` interactively, run `/mcp`, "
            "authenticate/connect `niblit`, then retry.", 503)
    started = time.monotonic()
    args = [
        str(selected_binary),
        "-p", prompt,
        "--output-format", "stream-json",
        "--model", selected_model,
        "--sandbox",
        "--disable-slash-commands",
        "--settings", json.dumps(ANTIGRAVITY_PERMISSIONS, separators=(",", ":")),
        "--print-timeout", f"{max(5, int(timeout_seconds))}s",
    ]
    process = _run_process(args, timeout=float(timeout_seconds) + 5.0, cwd=root)
    stdout = process.stdout or ""
    if len(stdout) > MAX_OUTPUT_CHARS:
        raise AntigravityHarnessError(
            "antigravity_output_too_large", "Antigravity produced too much output.", 502)
    parsed = _parse_stream_json(stdout)
    stderr_text = _redact((process.stderr or "").strip())
    if process.returncode != 0 and not parsed["answer"]:
        detail = "; ".join(parsed["errors"]) or stderr_text[-400:]
        if "authentication required" in (detail + stderr_text).lower():
            raise AntigravityHarnessError(
                "antigravity_login_required",
                "Antigravity CLI is not signed in; run `agy login` interactively first.", 503)
        raise AntigravityHarnessError(
            "antigravity_failed",
            f"Antigravity exited with code {process.returncode}: {str(detail)[:400]}", 502)
    if parsed["init_tools"] is not None:
        has_mcp = any(name == "call_mcp_tool" or name.startswith("mcp_niblit_")
                      or name.startswith("niblit_") for name in parsed["init_tools"])
        if not has_mcp:
            raise AntigravityHarnessError(
                "antigravity_mcp_unavailable",
                "Antigravity headless run started without any niblit MCP tool or "
                "call_mcp_tool; connect/authenticate the niblit server in `agy` via /mcp.", 503)
    if not parsed["answer"]:
        detail = "; ".join(parsed["errors"]) or "Antigravity returned no final answer."
        raise AntigravityHarnessError("antigravity_no_answer", detail[:500], 502)
    return {
        "contract": CONTRACT,
        "ok": True,
        "status": "success",
        "source": "antigravity_cli",
        "model": "antigravity/" + selected_model,
        "requested_model": selected_model,
        "text": parsed["answer"],
        "reply": parsed["answer"],
        "tool_trace": parsed["tool_trace"],
        "pending_approvals": parsed["pending_approvals"],
        "tool_count": len(parsed["tool_trace"]),
        "duration_ms": round((time.monotonic() - started) * 1000, 1),
        "exit_code": process.returncode,
        "completed": parsed["completed"],
        "conversation_id": parsed["conversation_id"],
    }


def model_available() -> bool:
    return bool(probe_antigravity().get("available"))


__all__ = [
    "ANTIGRAVITY_PERMISSIONS", "CONTRACT", "DEFAULT_MODEL", "AntigravityHarnessError",
    "configured_model", "configured_models", "find_antigravity_binary",
    "probe_antigravity", "reset_probe_cache", "run_antigravity", "model_available",
]
