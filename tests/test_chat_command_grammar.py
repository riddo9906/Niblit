"""One-line command grammar for the chat tool stage."""
from __future__ import annotations

from pathlib import Path

from modules.chat_command_grammar import parse_tool_command_line
from modules.llm_tool_contract import COMMAND_SPECS, TOOL_COMMAND_MANUAL, TOOL_USE_GUIDE


def test_each_verb_maps_to_the_existing_tool():
    expected = {
        "list .": ("workspace_list", {"path": "."}),
        "list": ("workspace_list", {"path": ""}),
        "list docs": ("workspace_list", {"path": "docs"}),
        "read docs/x.md": ("workspace_read", {"path": "docs/x.md"}),
        "search niblit": ("workspace_search", {"query": "niblit"}),
        "pdf docs/x.pdf": ("workspace_read_pdf", {"path": "docs/x.pdf"}),
        "py modules/x.py": ("workspace_inspect_python", {"path": "modules/x.py"}),
        "run git status": ("mcp_desktop_run_bounded_command",
                           {"command_id": "workspace_command", "argv": ["git status"]}),
    }
    for line, (tool, arguments) in expected.items():
        request, reason, message = parse_tool_command_line(line)
        assert reason == "" and message == "", line
        assert request == {"tool": tool, "arguments": arguments}, line

    quoted = parse_tool_command_line('read "docs/my file.md"')
    assert quoted[0] == {"tool": "workspace_read", "arguments": {"path": "docs/my file.md"}}
    fenced = parse_tool_command_line("```text\nlist .\n```")
    assert fenced[0] == {"tool": "workspace_list", "arguments": {"path": "."}}
    caps = parse_tool_command_line("Read README.md")
    assert caps[0] == {"tool": "workspace_read", "arguments": {"path": "README.md"}}


def test_none_and_prose_are_no_tool():
    for content in ("none", "None", "no tool", "no_tool", "", "hello", "I will check the status.",
                    "Tell me a joke"):
        request, reason, message = parse_tool_command_line(content)
        assert request is None, content
        assert reason in {"no_tool", "parse_error"}, content
        if content == "":
            assert reason == "parse_error" and "one command line" in message
        elif reason == "no_tool":
            assert message == ""
        else:
            assert reason == "parse_error" and message


def test_unknown_usage_and_bad_lines_are_refused_with_clear_text():
    request, reason, message = parse_tool_command_line("frobnicate file")
    assert request is None and reason == "unknown_command"
    assert message == ("Unknown command: frobnicate. Use one of: list, read, search, "
                       "pdf, py, run. Or use JSON.")

    for line, usage in (("read", "Usage: read <path>."), ("search", "Usage: search <text>."),
                        ("pdf", "Usage: pdf <path>."), ("py", "Usage: py <path>."),
                        ("run", "Usage: run <command>.")):
        request, reason, message = parse_tool_command_line(line)
        assert request is None and reason == "usage_error" and message == usage, line

    request, reason, message = parse_tool_command_line("read a\nb")
    assert request is None and reason == "invalid_line"
    assert message == "Refused: a command must be one line under 300 characters."

    request, reason, message = parse_tool_command_line("read " + ("a" * 320))
    assert request is None and reason == "invalid_line"
    assert "under 300 characters" in message

    request, reason, message = parse_tool_command_line("run " + ("a" * 2100))
    assert request is None and reason == "invalid_line"
    assert "under 2000 characters" in message

    request, reason, message = parse_tool_command_line("{bad json")
    assert request is None and reason == "parse_error"
    assert "one command line" in message


def test_unsafe_paths_are_refused_before_any_tool_call():
    for line in ("read /etc/passwd", r"read C:\Windows\win.ini", "read ../secret.txt",
                 "read docs/../../x", "pdf /tmp/a.pdf", r"py \\server\share\x.py",
                 "list ~"):
        request, reason, message = parse_tool_command_line(line)
        assert request is None, line
        assert reason == "invalid_arguments", line
        assert message == ("Refused: paths must stay inside the workspace. "
                           "Use a relative path."), line


def test_model_cannot_supply_approval_id_in_the_grammar():
    request, reason, _ = parse_tool_command_line("run git status approval_id=forged")
    assert reason == ""
    assert request["tool"] == "mcp_desktop_run_bounded_command"
    assert set(request["arguments"]) == {"command_id", "argv"}
    assert "approval_id" not in request["arguments"]
    # The whole text after "run" is the command string, passed safely to the
    # workspace_command profile, which has no approval_id argument at all.
    assert request["arguments"]["argv"] == ["git status approval_id=forged"]


def test_manual_lists_every_command_and_matches_the_operator_doc():
    for spec in COMMAND_SPECS:
        assert spec["usage"] in TOOL_COMMAND_MANUAL
        assert f"Example: {spec['example']}" in TOOL_COMMAND_MANUAL
        assert spec["usage"] in TOOL_USE_GUIDE
    doc = (Path(__file__).resolve().parents[1] / "docs" / "tool-command-grammar.md").read_text(
        encoding="utf-8")
    assert TOOL_COMMAND_MANUAL in doc
    for text in ("Unknown command:", "Refused: paths must stay inside the workspace.",
                 "Approve once", "Command:", "Working folder:", "Timeout:"):
        assert text in doc
