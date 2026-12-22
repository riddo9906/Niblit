"""Tests for the MCP-facing desktop tool surface (jail + one-time approvals)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from modules import mcp_desktop_tools as mdt
from modules import workspace_selection


@pytest.fixture()
def jail(tmp_path, monkeypatch):
    root = tmp_path / "NiblitAIOS"
    root.mkdir()
    (root / "repo").mkdir()
    (root / "repo" / "readme.md").write_text("hello niblit", encoding="utf-8")
    (root / "repo" / ".env").write_text("SECRET=1", encoding="utf-8")
    (root / "repo" / "id_rsa").write_text("key", encoding="utf-8")
    monkeypatch.setattr(workspace_selection, "ROOTS", {
        root_id: root for root_id in workspace_selection.ROOTS
    })
    monkeypatch.setenv(mdt.ROOTS_ENV, str(root))
    monkeypatch.setenv(mdt.APPROVALS_ENV, str(tmp_path / "approvals.json"))
    monkeypatch.setenv(mdt.BACKUP_ROOT_ENV, str(tmp_path / "buffy-backups"))
    monkeypatch.setattr(mdt, "_test_approval_mode", lambda: True)
    monkeypatch.setenv(mdt.REQUIRE_APPROVAL_ENV, "1")
    return root


def test_read_only_tools_stay_inside_the_jail(jail, tmp_path):
    listing = mdt.desktop_list_dir(str(jail / "repo"))
    assert listing["ok"] is True
    assert listing["read_only"] is True and listing["side_effect_level"] == "NONE"
    assert listing["approval_required"] is False and listing["audit_recorded"] is True
    names = {entry["name"] for entry in listing["entries"]}
    assert {"readme.md", ".env"} <= names
    assert next(e for e in listing["entries"] if e["name"] == ".env")["sensitive"] is True

    read = mdt.desktop_read_file(str(jail / "repo" / "readme.md"))
    assert read["ok"] is True and read["content"] == "hello niblit"
    assert read["side_effect_level"] == "NONE"
    assert read["approval_required"] is False and read["audit_recorded"] is True


def test_jail_rejects_escape_relative_unc_and_sensitive_paths(jail, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")
    for path in (str(outside), "\\\\server\\share\\file.txt"):
        result = mdt.desktop_read_file(path)
        assert result["ok"] is False
        assert result["status"] == "refused"
    traversal = mdt.desktop_read_file(str(jail / "repo" / ".." / ".." / "outside.txt"))
    assert traversal["ok"] is False and traversal["reason_code"] == "outside_jail"
    env = mdt.desktop_read_file(str(jail / "repo" / ".env"))
    assert env["ok"] is False and env["reason_code"] == "sensitive_filename"
    assert env["read_only"] is True and env["audit_recorded"] is True
    key = mdt.desktop_read_file(str(jail / "repo" / "id_rsa"))
    assert key["ok"] is False and key["reason_code"] == "sensitive_filename"


def test_default_jail_includes_niblit_repositories_and_designated_workspace(monkeypatch):
    monkeypatch.delenv(mdt.ROOTS_ENV, raising=False)
    if os.name != "nt":
        pytest.skip("the four-root default jail is a Windows workspace layout")
    resolved = mdt.roots()
    assert len(resolved) >= 5
    assert {"niblit", "niblit-cloud-server", "niblit-lean-algos", "niblit-gemini-mcp", "workspace"}.issubset(
        {path.name.lower() for path in resolved}
    )


def test_write_requires_a_one_time_approval_id(jail):
    target = jail / "repo" / "new.txt"
    denied = mdt.desktop_write_file(str(target), "data")
    assert denied["ok"] is False and denied["reason_code"] == "approval_required"
    assert denied["read_only"] is False and denied["approval_required"] is True
    assert denied["side_effect_level"] == "WORKSPACE_MUTATION"
    assert not target.exists()

    rejected = mdt.desktop_write_file(str(target), "data", approval_id="mcpappr-forged")
    assert rejected["ok"] is False and rejected["reason_code"] == "approval_required"

    approval = mdt.mint_approval("desktop_write_file")
    written = mdt.desktop_write_file(str(target), "data", approval_id=approval["id"])
    assert written["ok"] is True and target.read_text(encoding="utf-8") == "data"
    assert written["side_effect_level"] == "WORKSPACE_MUTATION"
    assert written["approval_required"] is True and written["audit_recorded"] is True

    replay_target = jail / "repo" / "second.txt"
    replay = mdt.desktop_write_file(str(replay_target), "again",
                                    approval_id=approval["id"])
    assert replay["ok"] is False and replay["reason_code"] == "approval_required"
    assert target.read_text(encoding="utf-8") == "data"
    assert not replay_target.exists()


def test_approval_is_bound_to_its_tool(jail):
    approval = mdt.mint_approval("desktop_write_file")
    result = mdt.desktop_run_bounded_command("python_version", [],
                                             approval_id=approval["id"])
    assert result["ok"] is False and result["reason_code"] == "approval_wrong_tool"


def test_expired_approval_is_refused(jail, monkeypatch):
    approval = mdt.mint_approval("desktop_write_file", ttl_seconds=30)
    path = Path(mdt._approvals_path())
    data = json.loads(path.read_text(encoding="utf-8"))
    data["approvals"][0]["expires"] = 0
    path.write_text(json.dumps(data), encoding="utf-8")
    result = mdt.desktop_write_file(str(jail / "repo" / "x.txt"), "x",
                                    approval_id=approval["id"])
    assert result["ok"] is False and result["reason_code"] == "approval_expired"


def test_command_profiles_are_server_defined():
    profiles = mdt.COMMAND_PROFILES
    assert {"git_status", "git_diff", "git_log", "pytest", "pytest_collect",
            "python_version", "python_script", "node_version", "cargo_check",
            "go_version", "rg"} <= set(profiles)
    for name, profile in profiles.items():
        assert profile["executable"] in {"git", "python", "node", "cargo", "go", "rg", "powershell"}, name
        assert isinstance(profile["argv"], list) and profile["description"]
    assert profiles["git_status"]["argv"][:1] == ["status"]
    assert profiles["workspace_command"]["executable"] == "powershell"
    assert profiles["workspace_command"]["argv"] == ["-NoProfile", "-NonInteractive", "-Command"]
    assert profiles["workspace_command"]["max_argv"] == 1
    schema = mdt.TOOL_SCHEMAS["desktop_run_bounded_command"]["parameters"]
    assert "command" not in schema["properties"]
    assert schema["properties"]["command_id"]["enum"] == sorted(profiles)
    # The model may request a command without an approval id; the approval is
    # always issued by Core and approved by the operator.
    assert schema["required"] == ["command_id"]


def test_command_runner_uses_profiles_and_stays_bounded(jail, tmp_path):
    approval = mdt.mint_approval("desktop_run_bounded_command")
    result = mdt.desktop_run_bounded_command("python_script", ["print('bounded')"],
                                             cwd=str(jail), timeout_seconds=20,
                                             approval_id=approval["id"])
    assert result["ok"] is True
    assert result["exit_code"] == 0 and "bounded" in result["stdout"]
    assert result["read_only"] is False
    assert result["approval_required"] is True
    assert result["side_effect_level"] == "PROCESS_EXEC"
    assert result["audit_recorded"] is True
    assert result["command_id"] == "python_script"
    assert result["executable"] == "python"
    assert result["argv"][:1] == ["-c"]

    for raw in ("cmd", "python", "sh"):
        refused = mdt.desktop_run_bounded_command(
            raw, ["/c", "dir"],
            approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])
        assert refused["ok"] is False
        assert refused["reason_code"] == "command_profile_unknown"
        assert refused["side_effect_level"] == "PROCESS_EXEC"

    needs_args = mdt.desktop_run_bounded_command(
        "python_script", [],
        approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])
    assert needs_args["ok"] is False and needs_args["reason_code"] == "arguments_required"

    escape = mdt.desktop_write_file(str(tmp_path / "escape.txt"), "x",
                                    approval_id=mdt.mint_approval("desktop_write_file")["id"])
    assert escape["ok"] is False and escape["reason_code"] == "outside_jail"


def test_workspace_command_needs_each_approval_and_is_bounded(jail):
    no_approval = mdt.desktop_run_bounded_command("workspace_command", ["Write-Output 'hi'"])
    assert no_approval["ok"] is False and no_approval["reason_code"] == "approval_required"

    approval = mdt.mint_approval("desktop_run_bounded_command")
    ran = mdt.desktop_run_bounded_command(
        "workspace_command", ["Write-Output 'jail-ok'"], approval_id=approval["id"])
    assert ran["ok"] is True and ran["exit_code"] == 0 and "jail-ok" in ran["stdout"]
    assert ran["command_id"] == "workspace_command" and ran["executable"] == "powershell"
    assert ran["timeout_seconds"] == 60
    assert ran["read_only"] is False and ran["side_effect_level"] == "PROCESS_EXEC"
    assert ran["approval_required"] is True and ran["audit_recorded"] is True
    assert ran["argv"][:3] == ["-NoProfile", "-NonInteractive", "-Command"]

    replay = mdt.desktop_run_bounded_command(
        "workspace_command", ["Write-Output 'again'"], approval_id=approval["id"])
    assert replay["ok"] is False and replay["reason_code"] == "approval_required"

    capped = mdt.mint_approval("desktop_run_bounded_command")
    slow = mdt.desktop_run_bounded_command(
        "workspace_command", ["Write-Output 'x'"], timeout_seconds=999,
        approval_id=capped["id"])
    assert slow["ok"] is True and slow["timeout_seconds"] == mdt.MAX_COMMAND_SECONDS

    two_args = mdt.desktop_run_bounded_command(
        "workspace_command", ["Write-Output", "'x'"],
        approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])
    assert two_args["ok"] is False and two_args["reason_code"] == "too_many_arguments"

    long_arg = mdt.desktop_run_bounded_command(
        "workspace_command", ["Write-Output '" + ("a" * 2100) + "'"],
        approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])
    assert long_arg["ok"] is False and long_arg["reason_code"] == "argument_too_long"


def test_workspace_command_denies_destructive_secret_and_outside_commands(jail, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("nope", encoding="utf-8")

    def refused(command):
        return mdt.desktop_run_bounded_command(
            "workspace_command", [command], cwd=str(jail),
            approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])

    for command in (
        "Remove-Item repo/readme.md",
        "rm -rf repo",
        "git reset --hard",
        "git clean -fd",
        "git push origin main",
        "Invoke-Expression 'whoami'",
        "Invoke-WebRequest http://example.com",
        "Set-ExecutionPolicy Unrestricted",
        "Get-Content repo/.env",
        "Get-Content .env",
        "Get-Content repo/id_rsa",
        "Get-Content secrets/api.txt",
        "Get-Content C:/Users/example/secret.txt",
    ):
        result = refused(command)
        assert result["ok"] is False, command
        assert result["reason_code"] in {"command_denied", "command_outside_jail"}, command

    escape = refused("Get-Content ../outside.txt")
    assert escape["ok"] is False and escape["reason_code"] == "command_outside_jail"
    absolute = refused(f"Get-Content '{outside}'")
    assert absolute["ok"] is False and absolute["reason_code"] == "command_outside_jail"
    unc = refused("Get-Content \\\\server\\share\\file.txt")
    assert unc["ok"] is False and unc["reason_code"] == "command_outside_jail"
    multiline = refused("Get-ChildItem\nRemove-Item x")
    assert multiline["ok"] is False and multiline["reason_code"] == "argument_invalid"


def test_workspace_command_uses_the_active_command_scope_workspace(jail, monkeypatch):
    from modules.core_tool_runtime import command_scope
    chat_root = jail / "chat-root"
    chat_root.mkdir()
    monkeypatch.setattr(workspace_selection, "ROOTS", {
        root_id: (chat_root if root_id == "niblit-workspace" else jail)
        for root_id in workspace_selection.ROOTS
    })
    approval = mdt.mint_approval("desktop_run_bounded_command")
    with command_scope(workspace_id="chat"):
        inside = mdt.desktop_run_bounded_command(
            "workspace_command", ["Write-Output 'scoped'"], approval_id=approval["id"])
    assert inside["ok"] is True and inside["cwd"] == str(chat_root.resolve())
    display = mdt.command_approval_display(
        {"command_id": "workspace_command", "argv": ["git status"]}, workspace_id="chat")
    assert display["cwd"] == inside["cwd"]


def test_command_approval_display_shows_full_command_cwd_and_timeout(jail):
    display = mdt.command_approval_display(
        {"command_id": "workspace_command", "argv": ["git status"]})
    assert display["command_id"] == "workspace_command"
    assert "powershell" in display["command"].lower()
    assert "-NoProfile" in display["command"] and "git status" in display["command"]
    assert display["cwd"] == str(jail.resolve())
    assert display["timeout_seconds"] == 60
    capped = mdt.command_approval_display(
        {"command_id": "workspace_command", "argv": ["git status"],
         "timeout_seconds": 999})
    assert capped["timeout_seconds"] == mdt.MAX_COMMAND_SECONDS


def test_command_arguments_cannot_escape_the_jail(jail, tmp_path):
    outside = tmp_path / "outside-repo"
    outside.mkdir()

    def run(command_id, argv):
        return mdt.desktop_run_bounded_command(
            command_id, argv, cwd=str(jail), timeout_seconds=20,
            approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])

    absolute = run("rg", ["needle", str(outside)])
    assert absolute["ok"] is False
    assert absolute["reason_code"] == "argument_outside_jail"
    assert absolute["side_effect_level"] == "PROCESS_EXEC"
    assert absolute["audit_recorded"] is True

    traversal = run("rg", ["needle", "../outside-repo"])
    assert traversal["ok"] is False and traversal["reason_code"] == "argument_outside_jail"

    for flag in ("--pre", "--pre=calc", "--follow", "-L", "--no-ignore",
                 "--hidden", "-z", "--type-add=js:js"):
        result = run("rg", [flag, "needle"])
        assert result["ok"] is False, flag
        assert result["reason_code"] == "argument_denied", flag

    output = run("git_diff", ["--output=C:/Windows/Temp/niblit-escape.diff"])
    assert output["ok"] is False and output["reason_code"] == "argument_denied"

    basetemp = run("pytest", ["--basetemp=C:/Windows/Temp/niblit-pytest"])
    assert basetemp["ok"] is False and basetemp["reason_code"] == "argument_outside_jail"


def test_python_script_takes_exactly_one_argument(jail):
    result = mdt.desktop_run_bounded_command(
        "python_script", ["print(1)", "print(2)"], cwd=str(jail),
        approval_id=mdt.mint_approval("desktop_run_bounded_command")["id"])
    assert result["ok"] is False and result["reason_code"] == "too_many_arguments"


def test_status_reports_the_argument_allowlist():
    payload = mdt.status()
    assert set(payload["denied_arguments"]) == {"rg", "git_diff", "git_log"}
    assert "--pre" in payload["denied_arguments"]["rg"]
    assert "--no-ignore" in payload["denied_arguments"]["rg"]
    assert payload["path_valued_flags"]["pytest"] == ["--basetemp", "--rootdir"]
    assert payload["command_profiles"]["rg"]["executable"] == "rg"


def test_exposure_and_metadata_describe_the_same_tools():
    root = Path(__file__).resolve().parents[1]
    exposure = json.loads((root / "config" / "external_exposure.json").read_text(encoding="utf-8"))
    by_name = {entry["tool_name"]: entry for entry in exposure["tools"]}
    expected = {
        "desktop_list_dir": ("mcp_desktop_list_dir", "read_only", False, "none"),
        "desktop_read_file": ("mcp_desktop_read_file", "read_only", False, "none"),
        "desktop_search_content": ("mcp_desktop_search_content", "read_only", False, "none"),
        "desktop_read_multiple_files": ("mcp_desktop_read_multiple_files", "read_only", False, "none"),
        "desktop_file_metadata": ("mcp_desktop_file_metadata", "read_only", False, "none"),
        "desktop_write_file": ("mcp_desktop_write_file", "mutation", True, "operator"),
        "desktop_edit_file": ("mcp_desktop_edit_file", "mutation", True, "operator"),
        "desktop_create_directory": ("mcp_desktop_create_directory", "mutation", True, "operator"),
        "desktop_delete_file": ("mcp_desktop_delete_file", "mutation", True, "operator"),
        "desktop_restore_backup": ("mcp_desktop_restore_backup", "mutation", True, "operator"),
        "desktop_apply_changes": ("mcp_desktop_apply_changes", "mutation", True, "operator"),
        "desktop_move_file": ("mcp_desktop_move_file", "mutation", True, "operator"),
        "desktop_copy_file": ("mcp_desktop_copy_file", "mutation", True, "operator"),
        "desktop_run_bounded_command": ("mcp_desktop_run_bounded_command", "mutation",
                                        True, "operator"),
    }
    for tool, (command, level, auth, approval) in expected.items():
        entry = by_name[tool]
        assert entry["governed_command"] == command
        assert entry["side_effect_level"] == level
        assert entry["requires_authorization"] is auth
        assert entry["approval"] == approval
        if level == "read_only":
            assert "niblit.external_agent" in entry["roles"]
    catalogue = {tool["name"]: tool for tool in mdt.catalogue()}
    assert catalogue["desktop_read_file"]["read_only"] is True
    assert catalogue["desktop_read_file"]["side_effect_level"] == "NONE"
    assert catalogue["desktop_write_file"]["approval_required"] is True
    assert catalogue["desktop_write_file"]["side_effect_level"] == "WORKSPACE_MUTATION"
    for name in ("desktop_edit_file", "desktop_create_directory", "desktop_delete_file"):
        assert catalogue[name]["approval_required"] is True, name
        assert catalogue[name]["side_effect_level"] == "WORKSPACE_MUTATION", name
        assert catalogue[name]["audit_required_before_mutation"] is True, name
    assert catalogue["desktop_run_bounded_command"]["approval_required"] is True
    assert catalogue["desktop_run_bounded_command"]["side_effect_level"] == "PROCESS_EXEC"
    assert all(tool["audit_backend"] == "core_capability_registry" for tool in catalogue.values())
    assert catalogue["desktop_write_file"]["audit_required_before_mutation"] is True
    assert catalogue["desktop_read_file"]["audit_required_before_mutation"] is False
    for name in ("desktop_list_dir", "desktop_read_file"):
        assert catalogue[name]["read_only"] is True
        assert catalogue[name]["approval_required"] is False


def test_governed_metadata_matches_the_mcp_surface():
    from modules.core_tool_runtime import (
        COMMAND_PERMISSION_ACTIONS,
        GOVERNED_COMMAND_METADATA,
    )

    for command, level in (("mcp_desktop_list_dir", "read_only"),
                           ("mcp_desktop_read_file", "read_only"),
                           ("mcp_desktop_search_content", "read_only"),
                           ("mcp_desktop_read_multiple_files", "read_only"),
                           ("mcp_desktop_file_metadata", "read_only"),
                           ("mcp_desktop_write_file", "mutation"),
                           ("mcp_desktop_edit_file", "mutation"),
                           ("mcp_desktop_create_directory", "mutation"),
                           ("mcp_desktop_delete_file", "mutation"),
                           ("mcp_desktop_restore_backup", "mutation"),
                           ("mcp_desktop_apply_changes", "mutation"),
                           ("mcp_desktop_move_file", "mutation"),
                           ("mcp_desktop_copy_file", "mutation"),
                           ("mcp_desktop_run_bounded_command", "mutation")):
        meta = GOVERNED_COMMAND_METADATA[command]
        assert meta["side_effect_level"] == level
        assert meta["requires_authorization"] is (level == "mutation")
    assert COMMAND_PERMISSION_ACTIONS["mcp_desktop_write_file"] == "command.desktop_write"
    for command in ("mcp_desktop_edit_file", "mcp_desktop_create_directory",
                    "mcp_desktop_delete_file", "mcp_desktop_restore_backup",
                    "mcp_desktop_apply_changes", "mcp_desktop_move_file",
                    "mcp_desktop_copy_file"):
        assert COMMAND_PERMISSION_ACTIONS[command] == "command.desktop_write"
    assert (COMMAND_PERMISSION_ACTIONS["mcp_desktop_run_bounded_command"]
            == "command.desktop_execute")


def test_relative_paths_resolve_inside_the_selected_workspace(jail):
    result = mdt.desktop_read_file("repo/readme.md", workspace_id="code")
    assert result["ok"] is True
    assert result["content"] == "hello niblit"


def test_unknown_workspace_is_refused(jail):
    result = mdt.desktop_read_file("repo/readme.md", workspace_id="not-a-workspace")
    assert result["ok"] is False
    assert result["reason_code"] == "workspace_policy_refused"


def test_explicit_root_must_match_workspace_mapping(jail):
    result = mdt.desktop_read_file(
        "repo/readme.md", workspace_id="code", root_id="niblit-cloud")
    assert result["ok"] is False
    assert result["reason_code"] == "workspace_root_mismatch"


def test_client_profile_default_workspace_selects_its_mapped_root(jail, monkeypatch):
    monkeypatch.setenv("NIBLIT_MCP_CLIENT_PROFILE", "chatgpt.user")
    result = mdt.desktop_read_file("repo/readme.md")
    assert result["ok"] is True


def test_configured_read_line_limit_is_enforced(jail, monkeypatch, tmp_path):
    settings_path = tmp_path / "workspace-selection.json"
    monkeypatch.setattr(workspace_selection, "DEFAULT_SETTINGS_PATH", settings_path)
    settings = workspace_selection.default_settings()
    settings["limits"]["max_read_lines"] = 1
    workspace_selection.save_workspace_settings(settings)
    (jail / "repo" / "readme.md").write_text("line one\nline two\n", encoding="utf-8")
    result = mdt.desktop_read_file("repo/readme.md", workspace_id="code")
    assert result["ok"] is True
    assert result["line_count"] == 1
    assert result["truncated"] is True


def test_existing_file_in_no_git_workspace_is_not_overwritten(jail):
    target = jail / "repo" / "readme.md"
    with pytest.raises(mdt.DesktopPolicyError) as exc:
        mdt._require_clean_existing_target(target, "code", "niblit-core")
    assert exc.value.code == "dirty_tree_unverifiable"


def test_existing_dirty_or_ignored_git_target_is_refused(jail, monkeypatch):
    target = jail / "repo" / "readme.md"
    (jail / ".git").mkdir()
    monkeypatch.setattr(
        mdt.subprocess, "run",
        lambda *args, **kwargs: type("Completed", (), {
            "returncode": 0, "stdout": " M repo/readme.md", "stderr": "",
        })(),
    )
    with pytest.raises(mdt.DesktopPolicyError) as exc:
        mdt._require_clean_existing_target(target, "code", "niblit-core")
    assert exc.value.code == "dirty_tree_target_refused"


def test_clean_tracked_target_passes_dirty_tree_preflight(jail, monkeypatch):
    target = jail / "repo" / "readme.md"
    (jail / ".git").mkdir()
    monkeypatch.setattr(
        mdt.subprocess, "run",
        lambda *args, **kwargs: type("Completed", (), {
            "returncode": 0, "stdout": "", "stderr": "",
        })(),
    )
    assert mdt._require_clean_existing_target(
        target, "code", "niblit-core") is None


def test_desktop_write_file_preserves_dirty_existing_content(jail, monkeypatch):
    target = jail / "repo" / "readme.md"
    original = target.read_text(encoding="utf-8")
    (jail / ".git").mkdir()
    monkeypatch.setattr(mdt, "_approval_required", lambda: False)
    monkeypatch.setattr(
        mdt.subprocess, "run",
        lambda *args, **kwargs: type("Completed", (), {
            "returncode": 0, "stdout": " M repo/readme.md", "stderr": "",
        })(),
    )
    result = mdt.desktop_write_file(
        "repo/readme.md", "replacement", mode="overwrite",
        workspace_id="code", root_id="niblit-core",
    )
    assert result["ok"] is False
    assert result["reason_code"] == "dirty_tree_target_refused"
    assert target.read_text(encoding="utf-8") == original

def test_production_desktop_write_approval_binds_target_and_content(jail, monkeypatch, tmp_path):
    from modules import approval_authority
    from modules import core_tool_runtime

    monkeypatch.setattr(mdt, "_test_approval_mode", lambda: False)
    monkeypatch.setattr(mdt, "_audit", lambda *args, **kwargs: True)
    monkeypatch.setattr(core_tool_runtime, "current_command_scope",
                        lambda: {"actor_id": "human.operator", "workspace_id": "code"})
    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit",
                        lambda *args, **kwargs: True)
    target = jail / "repo" / "bound.txt"
    _, _, selection, _ = mdt._workspace_configuration("", "")
    workspace_root = str(Path(selection["root_path"]).resolve())
    import hashlib
    binding = {
        "workspace_root": workspace_root,
        "action": {
            "target_path": str(target.resolve()), "mode": "create",
            "content_sha256": hashlib.sha256(b"approved").hexdigest(),
            "create_dirs": False,
        },
    }
    approval = mdt.mint_approval("desktop_write_file", binding=binding,
                                 actor="human.operator")
    approval_authority.approve_approval(
        approval_id=approval["approval_id"],
        principal_id="human.operator",
        tool_name="desktop_write_file",
        workspace_root=workspace_root,
        action=binding["action"],
        approved_by="human.operator",
        approver_role="niblit.operator",
        channel="desktop",
    )
    mismatch = mdt.desktop_write_file(str(target), "changed",
                                      approval_id=approval["approval_id"])
    assert mismatch["ok"] is False
    assert mismatch["reason_code"] == "approval_digest_mismatch"
    assert not target.exists()

    approval2 = mdt.mint_approval("desktop_write_file", binding=binding,
                                  actor="human.operator")
    approval_authority.approve_approval(
        approval_id=approval2["approval_id"],
        principal_id="human.operator",
        tool_name="desktop_write_file",
        workspace_root=workspace_root,
        action=binding["action"],
        approved_by="human.operator",
        approver_role="niblit.operator",
        channel="desktop",
    )
    accepted = mdt.desktop_write_file(str(target), "approved",
                                      approval_id=approval2["approval_id"])
    assert accepted["ok"] is True
    assert target.read_text(encoding="utf-8") == "approved"

def test_core_audit_failure_blocks_desktop_write(jail, monkeypatch):
    monkeypatch.setattr(mdt, "_require_audit",
                        lambda *args, **kwargs: (_ for _ in ()).throw(
                            mdt.DesktopPolicyError("audit_unavailable", "no Core audit")))
    approval = mdt.mint_approval("desktop_write_file")
    target = jail / "repo" / "audit-blocked.txt"
    result = mdt.desktop_write_file(str(target), "never write",
                                    approval_id=approval["id"])
    assert result["ok"] is False
    assert result["reason_code"] == "audit_unavailable"
    assert not target.exists()


def test_desktop_tools_resolve_chat_workspace_from_shared_selection_config(tmp_path, monkeypatch):
    monkeypatch.setitem(workspace_selection.ROOTS, "niblit-workspace", tmp_path)
    monkeypatch.setenv(mdt.ROOTS_ENV, str(tmp_path))
    monkeypatch.delenv("NIBLIT_MCP_CLIENT_PROFILE", raising=False)
    monkeypatch.delenv("NIBLIT_MCP_SESSION_WORKSPACE", raising=False)
    monkeypatch.delenv("NIBLIT_MCP_SESSION_ROOT_ID", raising=False)

    resolved = mdt.resolve("weekly_training_schedule.xlsx", workspace_id="chat")

    assert resolved == (tmp_path / "weekly_training_schedule.xlsx").resolve()


def test_desktop_live_control_and_overlay_lease_session_and_audit(monkeypatch):
    monkeypatch.setattr(mdt, "_test_approval_mode", lambda: True)
    lease_state = mdt.ndc_live_proxy.ControlLeaseState(silence_timeout_s=5.0)
    monkeypatch.setattr(mdt.ndc_live_proxy, "CONTROL_LEASE", lease_state)
    audit_events = []
    monkeypatch.setattr(
        mdt, "_audit",
        lambda tool, decision, target, detail="": audit_events.append((tool, decision, target, detail)) or True,
    )

    missing_label = mdt.desktop_live_control(
        "input.click",
        {"x": 10, "y": 20},
        session_label="",
        approval_id=mdt.mint_approval("desktop_live_control")["id"],
    )
    assert missing_label["ok"] is False
    assert missing_label["reason_code"] == "session_label_required"
    assert missing_label["audit_recorded"] is True

    unleased = mdt.desktop_live_control(
        "input.click",
        {"x": 10, "y": 20},
        session_label="live-session-1",
        approval_id=mdt.mint_approval("desktop_live_control")["id"],
    )
    assert unleased["ok"] is False
    assert unleased["reason_code"] == "lease_required"

    lease = lease_state.acquire("niblit-agent", "live-session-1")
    allowed_ctrl = mdt.desktop_live_control(
        "input.click",
        {"x": 10, "y": 20},
        lease_id=lease["lease_id"],
        holder_id="niblit-agent",
        session_label="live-session-1",
        approval_id=mdt.mint_approval("desktop_live_control")["id"],
    )
    assert allowed_ctrl["ok"] is True
    assert allowed_ctrl["lease_id"] == lease["lease_id"]
    assert allowed_ctrl["session_label"] == "live-session-1"

    allowed_overlay = mdt.desktop_live_overlay(
        "set_border",
        {"active": True, "target_type": "window", "bounds": {"left": 1, "top": 2, "width": 300, "height": 200}},
        lease_id=lease["lease_id"],
        holder_id="niblit-agent",
        session_label="live-session-1",
        approval_id=mdt.mint_approval("desktop_live_overlay")["id"],
    )
    assert allowed_overlay["ok"] is True
    assert allowed_overlay["overlay_state"]["active"] is True
    assert allowed_overlay["overlay_state"]["resolved_bounds"] == {"x": 1, "y": 2, "w": 300, "h": 200}
    assert any(ev[0] == "desktop_live_overlay" and ev[1] == "allowed" for ev in audit_events)


def test_backup_and_restore_round_trip(jail, monkeypatch):
    audits = []
    monkeypatch.setattr(
        mdt, "_audit",
        lambda tool, outcome, path="", detail="": audits.append((tool, outcome, path, detail)) or True)
    target = jail / "repo" / "note.txt"
    created = mdt.desktop_write_file(
        str(target), "one\n",
        approval_id=mdt.mint_approval("desktop_write_file")["id"])
    assert created["ok"] is True and created["backup_path"] is None

    edited = mdt.desktop_edit_file(
        str(target), "one", "two",
        approval_id=mdt.mint_approval("desktop_edit_file")["id"])
    assert edited["ok"] is True and edited["backup_path"]
    assert Path(edited["backup_path"]).is_file()
    assert Path(edited["backup_path"]).read_text(encoding="utf-8") == "one\n"
    assert target.read_text(encoding="utf-8") == "two\n"

    restored = mdt.desktop_restore_backup(
        edited["backup_id"],
        approval_id=mdt.mint_approval("desktop_restore_backup")["id"])
    assert restored["ok"] is True
    assert target.read_text(encoding="utf-8") == "one\n"
    assert restored["backup_path"] == edited["backup_path"]
    assert restored["previous_backup_path"]
    assert Path(restored["previous_backup_path"]).read_text(encoding="utf-8") == "two\n"
    assert any(tool == "desktop_edit_file" and "backup_path=" in detail
               for tool, outcome, path, detail in audits)
    assert any(tool == "desktop_restore_backup" and "restored_from=" in detail
               for tool, outcome, path, detail in audits)

    deleted = mdt.desktop_delete_file(
        str(target), approval_id=mdt.mint_approval("desktop_delete_file")["id"])
    assert deleted["ok"] is True and deleted["backup_path"]
    assert Path(deleted["backup_path"]).read_text(encoding="utf-8") == "one\n"

    refused = mdt.desktop_restore_backup(
        "../../etc/passwd",
        approval_id=mdt.mint_approval("desktop_restore_backup")["id"])
    assert refused["ok"] is False and refused["reason_code"] == "backup_id_invalid"


def test_apply_changes_is_all_or_nothing(jail, monkeypatch):
    audits = []
    monkeypatch.setattr(
        mdt, "_audit",
        lambda tool, outcome, path="", detail="": audits.append((tool, outcome, path, detail)) or True)
    existing = jail / "repo" / "readme.md"
    new_file = jail / "repo" / "created.txt"

    refused = mdt.desktop_apply_changes(
        [{"action": "write", "path": str(new_file), "content": "new\n", "mode": "create"},
         {"action": "edit", "path": str(existing), "old_string": "missing", "new_string": "x"}],
        approval_id=mdt.mint_approval("desktop_apply_changes")["id"])
    assert refused["ok"] is False and refused["reason_code"] == "edit_target_not_found"
    assert refused["failed_item_index"] == 1
    assert not new_file.exists()
    assert existing.read_text(encoding="utf-8") == "hello niblit"

    applied = mdt.desktop_apply_changes(
        [{"action": "write", "path": str(new_file), "content": "new\n", "mode": "create"},
         {"action": "edit", "path": str(existing), "old_string": "hello", "new_string": "hi"}],
        approval_id=mdt.mint_approval("desktop_apply_changes")["id"])
    assert applied["ok"] is True and applied["count"] == 2
    assert new_file.read_text(encoding="utf-8") == "new\n"
    assert existing.read_text(encoding="utf-8") == "hi niblit"
    assert applied["applied"][0]["backup_path"] is None
    assert Path(applied["applied"][1]["backup_path"]).read_text(encoding="utf-8") == "hello niblit"
    assert applied["backup_paths"]
    assert any(tool == "desktop_apply_changes" and "backup_paths=" in detail
               for tool, outcome, path, detail in audits)

    other = jail / "repo" / "other.txt"
    outside = {"action": "write", "path": str(jail.parent / "escape.txt"), "content": "x"}
    escape = mdt.desktop_apply_changes(
        [{"action": "write", "path": str(other), "content": "x", "mode": "create"}, outside],
        approval_id=mdt.mint_approval("desktop_apply_changes")["id"])
    assert escape["ok"] is False and escape["reason_code"] == "outside_jail"
    assert escape["failed_item_index"] == 1
    assert not other.exists() and not (jail.parent / "escape.txt").exists()


def test_search_bounds_read_multiple_and_metadata(jail, monkeypatch):
    audits = []
    monkeypatch.setattr(
        mdt, "_audit",
        lambda tool, outcome, path="", detail="": audits.append((tool, outcome, path, detail)) or True)
    (jail / "repo" / "a.txt").write_text("alpha needle\nbeta\nneedle two\n", encoding="utf-8")
    (jail / "repo" / "b.txt").write_text("needle in b\n", encoding="utf-8")

    limited = mdt.desktop_search_content(str(jail / "repo"), "needle", max_matches=1)
    assert limited["ok"] is True and limited["match_count"] == 1
    assert limited["truncated"] is True and limited["limits"]["max_matches"] == 1

    bounded_files = mdt.desktop_search_content(str(jail / "repo"), "needle", max_files=1)
    assert bounded_files["ok"] is True and bounded_files["files_scanned"] == 1
    assert bounded_files["truncated"] is True

    secret = mdt.desktop_search_content(str(jail / "repo"), "SECRET")
    assert secret["ok"] is True and secret["match_count"] == 0
    assert all(Path(match["path"]).name != ".env" for match in secret["matches"])

    outside = mdt.desktop_search_content(str(jail.parent), "needle")
    assert outside["ok"] is False and outside["reason_code"] == "outside_jail"

    metadata = mdt.desktop_file_metadata(str(jail / "repo" / "a.txt"))
    assert metadata["ok"] is True and metadata["kind"] == "file"
    assert metadata["size"] > 0 and len(metadata["sha256"]) == 64
    assert metadata["read_only"] is True and metadata["approval_required"] is False

    multiple = mdt.desktop_read_multiple_files(
        [str(jail / "repo" / "a.txt"), str(jail / "repo" / "b.txt")])
    assert multiple["ok"] is True and multiple["count"] == 2
    assert multiple["files"][1]["content"].strip() == "needle in b"
    refused = mdt.desktop_read_multiple_files(
        [str(jail / "repo" / "a.txt"), str(jail / "repo" / ".env")])
    assert refused["ok"] is False and refused["reason_code"] == "sensitive_filename"
    assert any(tool == "desktop_search_content" and outcome == "allowed"
               for tool, outcome, path, detail in audits)


def test_move_and_copy_refuse_overwrite_and_backup(jail, monkeypatch):
    audits = []
    monkeypatch.setattr(
        mdt, "_audit",
        lambda tool, outcome, path="", detail="": audits.append((tool, outcome, path, detail)) or True)
    source = jail / "repo" / "move-me.txt"
    source.write_text("payload", encoding="utf-8")

    moved = mdt.desktop_move_file(
        str(source), str(jail / "repo" / "moved.txt"),
        approval_id=mdt.mint_approval("desktop_move_file")["id"])
    assert moved["ok"] is True and moved["moved"] is True
    assert not source.exists()
    assert (jail / "repo" / "moved.txt").read_text(encoding="utf-8") == "payload"
    assert moved["source_backup_path"]
    assert Path(moved["source_backup_path"]).read_text(encoding="utf-8") == "payload"

    copied = mdt.desktop_copy_file(
        str(jail / "repo" / "moved.txt"), str(jail / "repo" / "copy.txt"),
        approval_id=mdt.mint_approval("desktop_copy_file")["id"])
    assert copied["ok"] is True and copied["copied"] is True
    assert (jail / "repo" / "copy.txt").read_text(encoding="utf-8") == "payload"

    target = jail / "repo" / "existing.txt"
    target.write_text("old target", encoding="utf-8")
    refused = mdt.desktop_copy_file(
        str(jail / "repo" / "moved.txt"), str(target),
        approval_id=mdt.mint_approval("desktop_copy_file")["id"])
    assert refused["ok"] is False and refused["reason_code"] == "target_exists"
    assert target.read_text(encoding="utf-8") == "old target"

    overwritten = mdt.desktop_copy_file(
        str(jail / "repo" / "moved.txt"), str(target), overwrite=True,
        approval_id=mdt.mint_approval("desktop_copy_file")["id"])
    assert overwritten["ok"] is True and target.read_text(encoding="utf-8") == "payload"
    assert overwritten["backup_path"]
    assert Path(overwritten["backup_path"]).read_text(encoding="utf-8") == "old target"

    escape = mdt.desktop_move_file(
        str(jail / "repo" / "copy.txt"), str(jail.parent / "escape.txt"),
        approval_id=mdt.mint_approval("desktop_move_file")["id"])
    assert escape["ok"] is False and escape["reason_code"] == "outside_jail"
    assert not (jail.parent / "escape.txt").exists()

    secret = mdt.desktop_copy_file(
        str(jail / "repo" / "copy.txt"), str(jail / "repo" / ".env"), overwrite=True,
        approval_id=mdt.mint_approval("desktop_copy_file")["id"])
    assert secret["ok"] is False and secret["reason_code"].startswith("sensitive_")
    assert (jail / "repo" / ".env").read_text(encoding="utf-8") == "SECRET=1"
    assert any(tool == "desktop_move_file" and "backup_paths=" in detail
               for tool, outcome, path, detail in audits)
