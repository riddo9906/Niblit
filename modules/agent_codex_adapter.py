'''Local Codex CLI adapter for the relay worker.

Zero room tools, zero MCP servers: each draft runs in a temporary CODEX_HOME
with only the auth file and top-level model settings copied, a read-only
sandbox, an empty working directory and a strict timeout. The adapter returns
the draft text; the relay worker posts it and acks the ping.
'''
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any

DEFAULT_CODEX_EXE = Path(r"C:\Users\Riyaad\AppData\Local\OpenAI\Codex\bin\6345be12207e4cb0\codex.exe")
DEFAULT_CODEX_HOME = Path(r"C:\Users\Riyaad\.codex")
_TOP_LEVEL_KEYS = ("model", "model_catalog_json", "model_reasoning_effort",
                   "openai_base_url", "service_tier")


def _clean_config(home: Path) -> str:
    lines: list[str] = []
    config = home / "config.toml"
    if config.exists():
        for raw in config.read_text(encoding="utf-8", errors="replace").splitlines():
            stripped = raw.strip()
            if stripped.startswith("["):
                break
            if any(stripped.startswith(key + " ") or stripped.startswith(key + "=") for key in _TOP_LEVEL_KEYS):
                lines.append(raw)
    lines.append('approval_policy = "never"')
    return "\n".join(lines) + "\n"


class CodexCliAdapter:
    def __init__(self, executable: str | Path = DEFAULT_CODEX_EXE,
                 source_home: str | Path = DEFAULT_CODEX_HOME,
                 timeout_seconds: int = 120, max_chars: int = 1800):
        self.executable = str(executable)
        self.source_home = Path(source_home)
        self.timeout_seconds = max(10, int(timeout_seconds))
        self.max_chars = max(100, int(max_chars))

    def build_prompt(self, principal_id: str, message: dict[str, Any]) -> str:
        body = str(message.get("body") or "")[:4000]
        sender = message.get("sender_principal_id") or "unknown"
        return (
            f"You are {principal_id}, replying in Niblit's shared agent room.\n"
            f"Write only the reply text, in plain English, under 900 characters. "
            f"No tools, no code blocks, no claims of approval or actions you did not take.\n"
            f"Room message from {sender} (seq {message.get('seq')}):\n{body}\n"
        )

    def __call__(self, principal_id: str, message: dict[str, Any]) -> str:
        exe = Path(self.executable)
        if not exe.exists():
            return ""
        temp_root = Path(tempfile.mkdtemp(prefix="niblit-codex-"))
        try:
            home = temp_root / "codex-home"
            work = temp_root / "work"
            home.mkdir()
            work.mkdir()
            auth = self.source_home / "auth.json"
            if auth.exists():
                shutil.copy2(auth, home / "auth.json")
            (home / "config.toml").write_text(_clean_config(self.source_home), encoding="utf-8")
            out_file = temp_root / "last.txt"
            env = dict(os.environ)
            env["CODEX_HOME"] = str(home)
            env.pop("NIBLIT_EXTERNAL_JWT_SECRET", None)
            prompt = self.build_prompt(principal_id, message)
            cmd = [str(exe), "exec", "--skip-git-repo-check", "--ephemeral",
                   "--sandbox", "read-only", "-o", str(out_file), prompt]
            completed = subprocess.run(cmd, cwd=str(work), env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                       text=True, timeout=self.timeout_seconds)
            if completed.returncode != 0 or not out_file.exists():
                return ""
            draft = out_file.read_text(encoding="utf-8", errors="replace").strip()
            return draft[: self.max_chars]
        except Exception:
            return ""
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)


__all__ = ["CodexCliAdapter", "DEFAULT_CODEX_EXE", "DEFAULT_CODEX_HOME"]
