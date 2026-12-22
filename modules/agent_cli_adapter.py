'''Local Gemini CLI and Claude Code CLI adapters for the relay worker.

Both run headless in an empty temp folder with tools restricted, stdin
closed and a strict timeout. They return only the draft reply text.
'''
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

GEMINI_CMD = Path(r"C:\Users\Riyaad\AppData\Roaming\npm\gemini.cmd")
CLAUDE_CMD = Path(r"C:\Users\Riyaad\AppData\Roaming\npm\claude.cmd")


def build_room_prompt(principal_id: str, message: dict[str, Any]) -> str:
    body = str(message.get("body") or "")[:4000]
    sender = message.get("sender_principal_id") or "unknown"
    return (
        f"You are {principal_id}, replying in Niblit's shared agent room.\n"
        f"Write only the reply text, in plain English, under 900 characters. "
        f"Do not call any tools. No code blocks, no claims of approval or actions you did not take.\n"
        f"Room message from {sender} (seq {message.get('seq')}):\n{body}\n"
    )


class _CliAdapter:
    def __init__(self, executable: str | Path, timeout_seconds: int = 110, max_chars: int = 1800):
        self.executable = str(executable)
        self.timeout_seconds = max(10, int(timeout_seconds))
        self.max_chars = max(100, int(max_chars))

    def build_prompt(self, principal_id: str, message: dict[str, Any]) -> str:
        return build_room_prompt(principal_id, message)

    def _command(self, prompt: str) -> list[str]:
        raise NotImplementedError

    def __call__(self, principal_id: str, message: dict[str, Any]) -> str:
        exe = Path(self.executable)
        if not exe.exists():
            return ""
        temp_root = Path(tempfile.mkdtemp(prefix="niblit-cli-"))
        try:
            env = dict(os.environ)
            for key in ("NIBLIT_EXTERNAL_JWT_SECRET", "NIBLIT_EXTERNAL_JWT_SECRET_FILE"):
                env.pop(key, None)
            prompt = self.build_prompt(principal_id, message)
            completed = subprocess.run(self._command(prompt), cwd=str(temp_root), env=env,
                                       stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                       timeout=self.timeout_seconds)
            if completed.returncode != 0:
                return ""
            draft = (completed.stdout or "").strip()
            return draft[: self.max_chars]
        except Exception:
            return ""
        finally:
            shutil.rmtree(temp_root, ignore_errors=True)


class GeminiCliAdapter(_CliAdapter):
    def __init__(self, executable: str | Path = GEMINI_CMD, **kwargs: Any):
        super().__init__(executable, **kwargs)

    def _command(self, prompt: str) -> list[str]:
        return ["cmd", "/c", self.executable, "-p", prompt, "-o", "text", "--approval-mode", "plan"]


class ClaudeCliAdapter(_CliAdapter):
    def __init__(self, executable: str | Path = CLAUDE_CMD, **kwargs: Any):
        super().__init__(executable, **kwargs)

    def _command(self, prompt: str) -> list[str]:
        return ["cmd", "/c", self.executable, "-p", prompt, "--output-format", "text",
                "--tools", "", "--permission-mode", "plan"]


__all__ = ["GeminiCliAdapter", "ClaudeCliAdapter", "build_room_prompt",
           "GEMINI_CMD", "CLAUDE_CMD"]
