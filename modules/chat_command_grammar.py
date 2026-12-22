"""One-line command grammar for the chat tool stage.

A small local model writes one short line such as ``read docs/x.md`` or
``run git status``. This pure parser turns that line into the same tool
request the JSON path builds. It grants nothing: the governed loop, Layer 8
policy, workspace jail and one-time approval store still check every call.
"""

from __future__ import annotations

import re
from typing import Any

from modules.llm_tool_contract import COMMAND_SPECS

COMMAND_SPECS_BY_VERB = {spec["verb"]: spec for spec in COMMAND_SPECS}
COMMAND_VERBS = tuple(COMMAND_SPECS_BY_VERB)
RUN_TOOL = "mcp_desktop_run_bounded_command"
PATH_TOOLS = frozenset({
    spec["tool"] for spec in COMMAND_SPECS if spec["arg"] == "path"
})
NO_TOOL_WORDS = frozenset({"none", "no tool", "no_tool"})
_FENCE_RE = re.compile(r"^```(?:[a-zA-Z]+)?\s*(.*?)\s*```$", re.S)
_VERB_LIKE_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


def _verbs_text() -> str:
    return ", ".join(COMMAND_VERBS)


def _usage_error(spec: dict[str, Any]) -> str:
    return f"Usage: {spec['usage']}."


def _is_unsafe_path(text: str) -> bool:
    """Absolute, drive-qualified or parent-traversal paths stay refused."""
    value = text.strip()
    if not value:
        return False
    if value.startswith(("/", "\\", "~")):
        return True
    if re.match(r"^[A-Za-z]:[\\/]", value):
        return True
    return bool(re.search(r"(^|[\/])\.\.([\/]|$)", value))


def _strip_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in ("'", '"'):
        return text[1:-1].strip()
    return text


def is_tool_command_line(content: Any) -> bool:
    """True when the text is one valid grammar command line."""
    request, reason, _ = parse_tool_command_line(content)
    return request is not None and reason == ""


def parse_tool_command_line(content: Any) -> tuple[dict[str, Any] | None, str, str]:
    """Parse one command line into ``(request, reason, message)``.

    ``reason`` is ``""`` on success, ``no_tool`` when the model replied with
    ``none`` or ordinary prose, or a refusal reason. Refusal messages are
    short, clear and safe to show to the user.
    """
    text = str(content or "").strip()
    if not text:
        return None, "parse_error", (
            "the model did not return a tool request. Use one command line "
            f"({_verbs_text()}), none, or JSON.")
    fence = _FENCE_RE.match(text)
    if fence:
        text = fence.group(1).strip()
    if text.lower() in NO_TOOL_WORDS:
        return None, "no_tool", ""
    if any(mark in text for mark in ("\n", "\r", "\x00")):
        return None, "invalid_line", (
            "Refused: a command must be one line under 300 characters.")

    token, _, rest = text.partition(" ")
    verb = token.lower()
    spec = COMMAND_SPECS_BY_VERB.get(verb)
    if spec is None:
        if text.startswith(("{", "[", '"')):
            return None, "parse_error", (
                "the model did not return a valid tool request. Use one "
                f"command line ({_verbs_text()}), none, or JSON.")
        # A lowercase "verb argument" line that names no known verb is an
        # unknown command. Ordinary prose (capitalised or a sentence) is
        # not a tool request.
        if (_VERB_LIKE_RE.match(token) and rest.strip()
                and not re.search(r"[.?!]$", text)):
            return None, "unknown_command", (
                f"Unknown command: {token}. Use one of: {_verbs_text()}. Or use JSON.")
        return None, "parse_error", (
            "the model did not return a valid tool request. Use one command "
            f"line ({_verbs_text()}), none, or JSON.")

    limit = int(spec["max_chars"])
    if len(text) > limit:
        return None, "invalid_line", (
            f"Refused: a command must be one line under {limit} characters.")
    argument = _strip_quotes(rest.strip())
    if not argument and not spec["arg_optional"]:
        return None, "usage_error", _usage_error(spec)
    if spec["tool"] in PATH_TOOLS and argument and _is_unsafe_path(argument):
        return None, "invalid_arguments", (
            "Refused: paths must stay inside the workspace. Use a relative path.")

    if spec["tool"] == RUN_TOOL:
        arguments: dict[str, Any] = {
            "command_id": "workspace_command", "argv": [argument],
        }
    else:
        arguments = {spec["arg"]: argument}
    return {"tool": spec["tool"], "arguments": arguments}, "", ""


__all__ = [
    "COMMAND_SPECS_BY_VERB", "COMMAND_VERBS", "PATH_TOOLS", "RUN_TOOL",
    "is_tool_command_line", "parse_tool_command_line",
]
