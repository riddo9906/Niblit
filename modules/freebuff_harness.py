"""Core-owned adapter for the Freebuff harness.

Contract: ``niblit.freebuff-harness/1``.

Freebuff Desktop runs only as an interactive desktop app. Core never launches,
drives or hooks the app. This adapter resolves the official Freebuff CLI at
call time and refuses with a clear reason when:
- Freebuff Desktop is not open on this PC;
- the official CLI is not installed;
- the official CLI has no documented non-interactive prompt/JSON mode (the
  Desktop app alone is not a headless execution path).

It never invents a run, never hangs waiting on a desktop app, never edits
Freebuff configuration and never reads its auth files. When a governed
headless path exists, it must still reach Niblit through the existing MCP
gateway profile and Core approval gate.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

CONTRACT = "niblit.freebuff-harness/1"
DEFAULT_MODEL = "efficient"
DEFAULT_WORKSPACE_ROOT = r"D:\NiblitAIOS\workspace"
DEFAULT_TIMEOUT_SECONDS = 30.0
CONFIG_PATH = Path(__file__).resolve().parents[1] / "config" / "agent_harnesses.v1.json"
PROBE_TIMEOUT_SECONDS = 5.0
PROBE_CACHE_SECONDS = 15.0
DESKTOP_IMAGE = "Freebuff.exe"

_probe_lock = threading.Lock()
_probe_cache: dict[str, Any] = {"at": 0.0, "value": None}


class FreebuffHarnessError(RuntimeError):
    """A truthful refusal from the Freebuff harness."""

    def __init__(self, code: str, message: str = "", status: int = 502) -> None:
        super().__init__(message or code)
        self.code = code
        self.message = message or code
        self.status = status


def _creation_flags() -> int:
    return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _harness_config() -> dict[str, Any]:
    try:
        import json

        document = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        harness = ((document.get("harnesses") or {}).get("freebuff") or {})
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


def desktop_running() -> bool:
    """Return True only when Freebuff.exe is observed in the process list."""
    if os.name != "nt":
        return False
    try:
        completed = subprocess.run(
            ["tasklist", "/FI", f"IMAGENAME eq {DESKTOP_IMAGE}", "/NH"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            creationflags=_creation_flags(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    output = (completed.stdout or "").lower()
    return "freebuff.exe" in output and "no tasks are running" not in output


def find_freebuff_binary() -> Path | None:
    """Resolve an official Freebuff CLI binary at call time, or None."""
    override = (os.environ.get("NIBLIT_FREEBUFF_BIN") or "").strip()
    if override:
        path = Path(override).expanduser()
        if path.is_file():
            return path
    for name in ("freebuff", "freebuff.cmd", "freebuff.exe", "codebuff", "codebuff.cmd"):
        found = shutil.which(name)
        if found:
            path = Path(found)
            if path.is_file():
                return path
    appdata = (os.environ.get("APPDATA") or "").strip()
    if appdata:
        npm_root = Path(appdata) / "npm"
        for name in ("freebuff.cmd", "freebuff.exe", "freebuff"):
            path = npm_root / name
            if path.is_file():
                return path
    return None


def _cli_version(binary: Path) -> str | None:
    try:
        completed = subprocess.run(
            [str(binary), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=PROBE_TIMEOUT_SECONDS,
            check=False,
            creationflags=_creation_flags(),
        )
    except (subprocess.TimeoutExpired, OSError):
        return None
    if completed.returncode != 0:
        return None
    text = (completed.stdout or completed.stderr or "").strip()
    return text.splitlines()[0][:120] if text else None


def probe_freebuff(*, force: bool = False) -> dict[str, Any]:
    """Probe desktop presence and official CLI without hanging or reading auth."""
    now = time.time()
    if not force:
        with _probe_lock:
            cached = _probe_cache.get("value")
            if cached and now - float(_probe_cache.get("at") or 0.0) < PROBE_CACHE_SECONDS:
                return dict(cached)
    running = desktop_running()
    binary = find_freebuff_binary()
    result: dict[str, Any] = {
        "contract": CONTRACT,
        "available": False,
        "runnable": False,
        "reason": None,
        "desktop_running": bool(running),
        "cli_found": bool(binary),
        "binary": str(binary) if binary else None,
        "version": _cli_version(binary) if binary else None,
        "models": configured_models(),
        "model": configured_model(),
        "chat_model_id": "freebuff/" + configured_model(),
        "cli": "freebuff",
        "identity": "freebuff.user",
        "headless_supported": False,
        "note": ("Freebuff Desktop has no documented Core-driven headless prompt/JSON mode; "
                 "Core refuses instead of driving or hanging on the desktop app."),
    }
    if not running:
        result["reason"] = "freebuff_desktop_not_running"
    elif binary is None:
        result["reason"] = "freebuff_cli_not_installed"
    else:
        result["reason"] = "freebuff_headless_unsupported"
    with _probe_lock:
        _probe_cache["at"] = now
        _probe_cache["value"] = dict(result)
    return result


def reset_probe_cache() -> None:
    with _probe_lock:
        _probe_cache["at"] = 0.0
        _probe_cache["value"] = None


def run_freebuff(
    prompt: str,
    *,
    model: str | None = None,
    workspace_root: str | Path = DEFAULT_WORKSPACE_ROOT,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    binary: str | Path | None = None,
) -> dict[str, Any]:
    """Report the exact refusal for the Freebuff harness; never hang or fake a run."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise FreebuffHarnessError("task_required", "task text is required", 400)
    if len(prompt) > 24000:
        raise FreebuffHarnessError("task_too_long", "task text exceeds 24000 characters", 400)
    selected_binary = Path(binary).expanduser() if binary else find_freebuff_binary()
    if not desktop_running():
        raise FreebuffHarnessError(
            "freebuff_desktop_not_running",
            "Freebuff Desktop is not open on this PC. Open the Freebuff Desktop app "
            "and retry; Core does not launch or drive it.", 503)
    if selected_binary is None or not selected_binary.is_file():
        raise FreebuffHarnessError(
            "freebuff_cli_not_installed",
            "Freebuff Desktop is open, but the official Freebuff CLI was not found on "
            "PATH or %APPDATA%\\npm. Install the official CLI; the Desktop app alone "
            "has no Core-driven headless path.", 503)
    raise FreebuffHarnessError(
        "freebuff_headless_unsupported",
        "The official Freebuff CLI has no documented non-interactive prompt/JSON mode; "
        "Core will not drive Freebuff Desktop or fake a headless run. Use Freebuff "
        "Desktop directly through its governed Niblit MCP profile.", 409)


def model_available() -> bool:
    return bool(probe_freebuff().get("available"))


__all__ = [
    "CONTRACT", "DEFAULT_MODEL", "FreebuffHarnessError", "configured_model",
    "configured_models", "desktop_running", "find_freebuff_binary",
    "probe_freebuff", "reset_probe_cache", "run_freebuff", "model_available",
]
