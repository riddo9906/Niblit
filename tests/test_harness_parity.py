"""Antigravity and Freebuff harness adapters: truthful probes and clean refusals."""
from __future__ import annotations

import json
import subprocess

import pytest

from modules import antigravity_harness as ah
from modules import freebuff_harness as fh


def _completed(stdout="", stderr="", returncode=0, args=None):
    return subprocess.CompletedProcess(args=args or ["agy"], returncode=returncode,
                                       stdout=stdout, stderr=stderr)


@pytest.fixture(autouse=True)
def _fresh_caches():
    ah.reset_probe_cache()
    fh.reset_probe_cache()
    yield
    ah.reset_probe_cache()
    fh.reset_probe_cache()


def _antigravity_binary(tmp_path, monkeypatch):
    binary = tmp_path / "agy.exe"
    binary.write_bytes(b"x")
    monkeypatch.setenv("NIBLIT_ANTIGRAVITY_BIN", str(binary))
    return binary


def test_antigravity_probe_lists_models_redacts_login_and_never_reads_auth(monkeypatch, tmp_path):
    _antigravity_binary(tmp_path, monkeypatch)
    calls = []

    def fake_run(args, **kwargs):
        calls.append(args)
        if "--version" in args:
            return _completed("1.6.3\n")
        if args[-2:] == ["login", "--status"]:
            return _completed("Signed in as riyaad@example.com (Google OAuth).\n")
        if args[-1] == "models":
            return _completed(
                "Fetching available models...\n"
                "gemini-helium-low\tGemini Helium (Low)\n"
                "gemini-4-hydrogen-high\tGemini Hydrogen (High)\n")
        if args[-2:] == ["mcp", "list"]:
            return _completed("NAME\tTYPE\tSTATUS\tCOMMAND/URL\n"
                              "niblit\thttp\tenabled\thttps://example.test/mcp\n")
        raise AssertionError(args)

    monkeypatch.setattr(ah.subprocess, "run", fake_run)
    monkeypatch.setattr(ah, "_mcp_tool_cache_present", lambda: False)
    probe = ah.probe_antigravity(force=True)
    assert probe["available"] is True
    assert probe["reason"] is None
    assert probe["version"] == "1.6.3"
    assert "riyaad@example.com" not in probe["login_status"]
    assert "[redacted-email]" in probe["login_status"]
    assert probe["models"] == ["gemini-helium-low", "gemini-4-hydrogen-high"]
    assert probe["model"] == "gemini-helium-low"
    assert probe["chat_model_id"] == "antigravity/gemini-helium-low"
    assert probe["identity"] == "antigravity.user"
    assert probe["mcp_configured"] is True
    assert probe["mcp_tools_cached"] is False
    assert probe["runnable"] is False
    assert all(call[0].lower().endswith("agy.exe") for call in calls)


def test_antigravity_run_refuses_cleanly_when_mcp_not_connected(monkeypatch, tmp_path):
    _antigravity_binary(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(ah, "_mcp_configured", lambda binary: True)
    monkeypatch.setattr(ah, "_mcp_tool_cache_present", lambda: False)
    called = []

    def fake_run(args, **kwargs):
        called.append(args)
        raise AssertionError("run must refuse before invoking the model")

    monkeypatch.setattr(ah.subprocess, "run", fake_run)
    with pytest.raises(ah.AntigravityHarnessError) as exc:
        ah.run_antigravity("hello", workspace_root=workspace)
    assert exc.value.code == "antigravity_mcp_unavailable"
    assert exc.value.status == 503
    assert "/mcp" in exc.value.message
    assert called == []


def test_antigravity_run_uses_sandbox_mcp_only_and_parses_niblit_trace(monkeypatch, tmp_path):
    _antigravity_binary(tmp_path, monkeypatch)
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    monkeypatch.setattr(ah, "_mcp_configured", lambda binary: True)
    monkeypatch.setattr(ah, "_mcp_tool_cache_present", lambda: True)
    captured = {}
    events = [
        {"event": "init", "conversation_id": "conv-1",
         "init": {"cwd": str(workspace), "tools": ["call_mcp_tool", "run_command"],
                  "permission_mode": "request-review"}},
        {"event": "step_update", "step_update": {
            "step_index": 2, "state": "DONE", "step_type": "tool",
            "tool_name": "call_mcp_tool",
            "tool_info": {"name": "call_mcp_tool",
                          "parameters": {"ServerName": "niblit",
                                         "ToolName": "niblit_shared_read",
                                         "Arguments": {"path": "ROADMAP.md"}},
                          "output": json.dumps({"ok": True, "status": "ok",
                                                "result": {"content": "roadmap"}})}}},
        {"event": "result", "result": {
            "conversation_id": "conv-1", "status": "SUCCESS",
            "response": "Read ROADMAP.md through Niblit."}},
    ]
    stdout = "\n".join(json.dumps(event) for event in events) + "\n"

    def fake_run(args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return _completed(stdout, args=args)

    monkeypatch.setattr(ah.subprocess, "run", fake_run)
    outcome = ah.run_antigravity("read the roadmap", workspace_root=workspace,
                                 model="gemini-4-hydrogen-low")
    assert outcome["ok"] is True
    assert outcome["model"] == "antigravity/gemini-4-hydrogen-low"
    assert outcome["reply"] == "Read ROADMAP.md through Niblit."
    assert outcome["tool_count"] == 1
    assert outcome["tool_trace"][0]["tool"] == "niblit_shared_read"
    assert outcome["tool_trace"][0]["status"] == "success"
    args = captured["args"]
    assert "-p" in args
    assert "--output-format" in args and "stream-json" in args
    assert "--sandbox" in args
    assert "--dangerously-skip-permissions" not in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["permissions"]["allow"] == ["mcp(niblit/*)"]
    for rule in ("command(*)", "write_file(*)", "read_url(*)", "execute_url(*)", "unsandboxed(*)"):
        assert rule in settings["permissions"]["deny"]
    assert captured["kwargs"]["cwd"] == str(workspace)


def test_antigravity_trace_marks_pending_approval():
    payload = {
        "ok": False, "status": "approval_required", "reason_code": "approval_required",
        "approval_id": "niblit-apr-" + "b" * 43,
        "target_path": "memory://task_summary/demo",
        "error": "operator approval required",
    }
    entry = ah._trace_from_tool(
        "call_mcp_tool",
        {"ServerName": "niblit", "ToolName": "niblit_memory_remember",
         "Arguments": {"subject": "demo", "content": "x"}},
        json.dumps(payload), None)
    assert entry is not None
    assert entry["status"] == "authorization_required"
    assert entry["approval_id"] == payload["approval_id"]
    assert entry["approval_mode"] == "external"
    assert entry["approval_target"] == "memory://task_summary/demo"


def test_freebuff_refuses_desktop_missing_cli_missing_and_headless_unsupported(monkeypatch, tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    binary = tmp_path / "freebuff.cmd"
    binary.write_bytes(b"x")

    monkeypatch.setattr(fh, "desktop_running", lambda: False)
    monkeypatch.setattr(fh, "find_freebuff_binary", lambda: binary)
    probe = fh.probe_freebuff(force=True)
    assert probe["available"] is False and probe["runnable"] is False
    assert probe["reason"] == "freebuff_desktop_not_running"
    with pytest.raises(fh.FreebuffHarnessError) as exc:
        fh.run_freebuff("hello", workspace_root=workspace)
    assert exc.value.code == "freebuff_desktop_not_running"
    assert exc.value.status == 503

    monkeypatch.setattr(fh, "desktop_running", lambda: True)
    monkeypatch.setattr(fh, "find_freebuff_binary", lambda: None)
    probe = fh.probe_freebuff(force=True)
    assert probe["reason"] == "freebuff_cli_not_installed"
    with pytest.raises(fh.FreebuffHarnessError) as exc:
        fh.run_freebuff("hello", workspace_root=workspace)
    assert exc.value.code == "freebuff_cli_not_installed"
    assert exc.value.status == 503

    monkeypatch.setattr(fh, "find_freebuff_binary", lambda: binary)
    monkeypatch.setattr(fh, "_cli_version", lambda path: "freebuff test")
    probe = fh.probe_freebuff(force=True)
    assert probe["desktop_running"] is True and probe["cli_found"] is True
    assert probe["reason"] == "freebuff_headless_unsupported"
    with pytest.raises(fh.FreebuffHarnessError) as exc:
        fh.run_freebuff("hello", workspace_root=workspace)
    assert exc.value.code == "freebuff_headless_unsupported"
    assert exc.value.status == 409


def test_core_model_list_entries_expose_identities_and_harness_flag(monkeypatch):
    import server

    monkeypatch.setattr(ah, "probe_antigravity", lambda **kwargs: {
        "available": True, "models": ["gemini-helium-low"], "mcp_tools_cached": False})
    antigravity = server._configured_antigravity_models()
    assert antigravity == [{
        "id": "antigravity/gemini-helium-low",
        "object": "model",
        "owned_by": "antigravity",
        "availability": "cli_ready_mcp_unavailable",
        "source": "antigravity_cli",
        "harness_backed": True,
        "raw_model_api": False,
        "identity": "antigravity.user",
        "chat_model_id": "antigravity/gemini-helium-low",
    }]
    monkeypatch.setattr(fh, "probe_freebuff", lambda **kwargs: {
        "available": False, "runnable": False,
        "models": ["efficient"]})
    assert server._configured_freebuff_models() == []
