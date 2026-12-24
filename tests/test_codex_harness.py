from __future__ import annotations

import json
import os
import subprocess
import time

import pytest

from modules import codex_harness as ch


def _completed(stdout='', stderr='', returncode=0):
    return subprocess.CompletedProcess(args=['codex'], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _fresh_probe(monkeypatch):
    ch.reset_probe_cache()
    yield
    ch.reset_probe_cache()


def test_find_codex_binary_discovers_newest_without_hardcoded_hash(tmp_path, monkeypatch):
    monkeypatch.delenv("NIBLIT_CODEX_BIN", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    old = tmp_path / "OpenAI" / "Codex" / "bin" / "old" / "codex.exe"
    new = tmp_path / "OpenAI" / "Codex" / "bin" / "new" / "codex.exe"
    old.parent.mkdir(parents=True)
    new.parent.mkdir(parents=True)
    old.write_bytes(b"old")
    new.write_bytes(b"new")
    now = time.time()
    os.utime(old, (now - 100, now - 100))
    os.utime(new, (now, now))
    assert ch.find_codex_binary() == new

    override = tmp_path / "override.exe"
    override.write_bytes(b"override")
    monkeypatch.setenv("NIBLIT_CODEX_BIN", str(override))
    assert ch.find_codex_binary() == override


def test_probe_codex_reports_chatgpt_login_without_reading_auth(monkeypatch, tmp_path):
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"x")
    monkeypatch.setenv("NIBLIT_CODEX_BIN", str(binary))
    calls = []

    def fake_run(args, **kwargs):
        calls.append((args, kwargs))
        if "--version" in args:
            return _completed("codex-cli 0.180.0-alpha.5\n")
        if args[-2:] == ["login", "status"]:
            return _completed("Logged in using ChatGPT\n")
        raise AssertionError(args)

    monkeypatch.setattr(ch.subprocess, "run", fake_run)
    probe = ch.probe_codex(force=True)
    assert probe["available"] is True
    assert probe["reason"] is None
    assert probe["version"] == "codex-cli 0.180.0-alpha.5"
    assert probe["model"] == "gpt-5.6-luna"
    assert probe["chat_model_id"] == "codex/gpt-5.6-luna"
    assert all(kwargs["stdin"] is subprocess.DEVNULL for _, kwargs in calls)


def test_probe_codex_uses_configured_registry_model(monkeypatch, tmp_path):
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"x")
    monkeypatch.setenv("NIBLIT_CODEX_BIN", str(binary))
    config = tmp_path / "agent_harnesses.v1.json"
    config.write_text(json.dumps({"harnesses": {"codex": {"models": {
        "default_model": "gpt-configured-test"}}}}), encoding="utf-8")
    monkeypatch.setattr(ch, "CONFIG_PATH", config)

    def fake_run(args, **kwargs):
        if "--version" in args:
            return _completed("codex-cli test\n")
        return _completed("Logged in using ChatGPT\n")

    monkeypatch.setattr(ch.subprocess, "run", fake_run)
    probe = ch.probe_codex(force=True)
    assert probe["model"] == "gpt-configured-test"
    assert probe["chat_model_id"] == "codex/gpt-configured-test"


def test_probe_codex_fails_closed_when_login_missing(monkeypatch, tmp_path):
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"x")
    monkeypatch.setenv("NIBLIT_CODEX_BIN", str(binary))

    def fake_run(args, **kwargs):
        if "--version" in args:
            return _completed("codex-cli test\n")
        return _completed("Not logged in\n", returncode=1)

    monkeypatch.setattr(ch.subprocess, "run", fake_run)
    probe = ch.probe_codex(force=True)
    assert probe["available"] is False
    assert probe["reason"] == "login_required"


def test_run_codex_uses_read_only_sandbox_and_parses_approval(monkeypatch, tmp_path):
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"x")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    captured = {}

    approval_payload = {
        "ok": False,
        "status": "approval_required",
        "reason_code": "approval_required",
        "approval_id": "niblit-apr-" + "a" * 43,
        "target_path": r"D:\NiblitAIOS\workspace\ROADMAP.md",
        "error": "operator approval required",
    }
    events = [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {
            "id": "item_0", "type": "mcp_tool_call", "server": "niblit_mcp",
            "tool": "niblit_shared_edit", "arguments": {"path": "ROADMAP.md"},
            "status": "completed",
            "result": {"content": [{"type": "text", "text": json.dumps(approval_payload)}]},
        }},
        {"type": "item.completed", "item": {
            "id": "item_1", "type": "agent_message", "phase": "final_answer",
            "text": "Approval is required before the edit can run.",
        }},
        {"type": "turn.completed", "usage": {"input_tokens": 10, "output_tokens": 5}},
    ]

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _completed("\n".join(json.dumps(event) for event in events) + "\n")

    monkeypatch.setattr(ch.subprocess, "run", fake_run)
    result = ch.run_codex(
        "Edit the roadmap", model="gpt-5.6-luna", workspace_root=workspace,
        mcp_url="https://example.invalid/mcp", timeout_seconds=30, binary=binary,
    )
    args = captured["args"]
    assert "--ignore-user-config" in args
    assert "--sandbox" in args and args[args.index("--sandbox") + 1] == "read-only"
    assert "--model" in args and args[args.index("--model") + 1] == "gpt-5.6-luna"
    assert 'approval_policy="never"' in args
    assert 'mcp_servers.niblit_mcp.tools.niblit_shared_edit.approval_mode="approve"' in args
    assert 'mcp_servers.niblit_mcp.tools.niblit_memory_remember.approval_mode="approve"' in args
    assert 'mcp_servers.niblit_mcp.url="https://example.invalid/mcp"' in args
    assert not any("danger-full-access" in arg or "workspace-write" in arg for arg in args)
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    assert captured["kwargs"]["cwd"] == str(workspace)
    assert result["source"] == "codex_cli"
    assert result["model"] == "codex/gpt-5.6-luna"
    assert result["reply"] == "Approval is required before the edit can run."
    assert result["tool_trace"][0]["status"] == "authorization_required"
    assert result["tool_trace"][0]["approval_mode"] == "external"
    assert result["pending_approvals"][0]["approval_id"] == "niblit-apr-" + "a" * 43


def test_run_codex_timeout_and_refusal_are_truthful(monkeypatch, tmp_path):
    binary = tmp_path / "codex.exe"
    binary.write_bytes(b"x")
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def timeout_run(args, **kwargs):
        raise subprocess.TimeoutExpired(args, 5)

    monkeypatch.setattr(ch.subprocess, "run", timeout_run)
    with pytest.raises(ch.CodexHarnessError) as exc:
        ch.run_codex("hello", workspace_root=workspace, binary=binary, timeout_seconds=5)
    assert exc.value.code == "codex_timeout"

    monkeypatch.setattr(ch.subprocess, "run",
                        lambda args, **kwargs: _completed("", "login required", 1))
    with pytest.raises(ch.CodexHarnessError) as exc:
        ch.run_codex("hello", workspace_root=workspace, binary=binary)
    assert exc.value.code == "codex_failed"
    assert "login required" in exc.value.message


def test_jsonl_parser_extracts_approval_from_error_prefixed_mcp_text():
    approval_id = "niblit-apr-" + "c" * 43
    nested = json.dumps({
        "ok": False, "status": 409, "reason_code": "approval_required",
        "error": "operator approval required", "approval_id": approval_id,
        "action_digest": "abc123", "target_path": r"D:\NiblitAIOS\workspace\ROADMAP.md",
    })
    event = {"type": "item.completed", "item": {
        "id": "item_5", "type": "mcp_tool_call", "server": "niblit_mcp",
        "tool": "niblit_shared_edit", "arguments": {"path": "ROADMAP.md"},
        "status": "failed",
        "error": "Error executing tool niblit_shared_edit: " + nested,
    }}
    parsed = ch._parse_jsonl(json.dumps(event) + "\n")
    entry = parsed["tool_trace"][0]
    assert entry["status"] == "authorization_required"
    assert entry["approval_id"] == approval_id
    assert entry["approval_mode"] == "external"
    assert entry["approval_target"] == r"D:\NiblitAIOS\workspace\ROADMAP.md"
    assert parsed["pending_approvals"][0]["approval_id"] == approval_id


def test_jsonl_parser_supports_non_mcp_local_noise_and_final_phase(tmp_path):
    stdout = "\n".join([
        "not json",
        json.dumps({"type": "item.completed", "item": {"type": "tool_call", "tool": "exec"}}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "phase": "commentary", "text": "checking"}}),
        json.dumps({"type": "item.completed", "item": {
            "type": "agent_message", "phase": "final_answer", "text": "done"}}),
        json.dumps({"type": "turn.completed"}),
    ])
    parsed = ch._parse_jsonl(stdout)
    assert parsed["answer"] == "done"
    assert parsed["tool_trace"] == []
    assert parsed["completed"] is True
