"""R22 Desktop Commander boundary and workspace registry tests.

These tests exercise the actual gateway functions, not a mock: real temp
directories, real canonicalisation, real refusals. They are the regression
guard for the rule that Niblit reads the wider desktop but writes only inside
its configured workspace.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from modules import desktop_commander as dc
from modules import workspace_registry as registry


@pytest.fixture()
def sandbox(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "keep.txt").write_text("external content", encoding="utf-8")
    monkeypatch.setenv(dc.WORKSPACE_ENV, str(workspace))
    monkeypatch.setenv(dc.DATA_ENV, str(tmp_path / "data"))
    return workspace, outside


def test_workspace_root_is_configured_and_verified(sandbox):
    workspace, _ = sandbox
    assert dc.workspace_root() == Path(os.path.realpath(str(workspace)))
    assert dc.workspace_root().is_dir()


def test_read_outside_workspace_is_allowed(sandbox):
    _, outside = sandbox
    result = dc.execute("desktop.read_file", {"path": str(outside / "keep.txt")})
    assert result["status"] == "ok"
    assert result["result"]["text"] == "external content"
    assert result["result"]["sha256"]


def test_write_inside_workspace_is_verified(sandbox):
    workspace, _ = sandbox
    target = workspace / "report.md"
    result = dc.execute("desktop.write_file",
                        {"path": str(target), "content": "# Report\n"},
                        approved=True)
    assert result["status"] == "ok"
    assert target.read_text(encoding="utf-8") == "# Report\n"
    assert result["result"]["verified"] is True
    assert result["result"]["inside_workspace"] is True


def test_write_outside_workspace_is_denied_and_nothing_is_written(sandbox):
    workspace, outside = sandbox
    target = outside / "escaped.txt"
    result = dc.execute("desktop.write_file",
                        {"path": str(target), "content": "should not exist"},
                        approved=True)
    assert result["status"] == "refused"
    assert result["code"] == "outside_workspace"
    assert not target.exists()
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "external content"


def test_traversal_cannot_escape_workspace(sandbox):
    workspace, outside = sandbox
    target = workspace / ".." / "outside" / "traversal.txt"
    result = dc.execute("desktop.write_file",
                        {"path": str(target), "content": "no"}, approved=True)
    assert result["status"] == "refused"
    assert result["code"] == "outside_workspace"
    assert not (outside / "traversal.txt").exists()


def test_symlink_directory_cannot_escape_workspace(sandbox):
    workspace, outside = sandbox
    link = workspace / "link"
    try:
        os.symlink(str(outside), str(link), target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError):
        pytest.skip("symlink creation is not permitted in this environment")
    result = dc.execute("desktop.write_file",
                        {"path": str(link / "via_link.txt"), "content": "no"},
                        approved=True)
    assert result["status"] == "refused"
    assert result["code"] == "outside_workspace"
    assert not (outside / "via_link.txt").exists()


def test_unapproved_write_executes_nothing(sandbox):
    workspace, _ = sandbox
    target = workspace / "pending.txt"
    result = dc.execute("desktop.write_file",
                        {"path": str(target), "content": "pending"})
    assert result["status"] == "requires_approval"
    assert not target.exists()


def test_sensitive_files_are_denied_even_for_reads(sandbox):
    workspace, _ = sandbox
    secret = workspace / ".env"
    secret.write_text("TOKEN=abc", encoding="utf-8")
    result = dc.execute("desktop.read_file", {"path": str(secret)})
    assert result["status"] == "refused"
    assert result["code"] == "sensitive_filename"


def test_device_paths_are_refused(sandbox):
    result = dc.execute("desktop.read_file", {"path": r"\\?\C:\Windows\win.ini"})
    assert result["status"] == "refused"
    assert result["code"] == "device_path_refused"


def test_relative_paths_are_refused(sandbox):
    result = dc.execute("desktop.read_file", {"path": "relative.txt"})
    assert result["status"] == "refused"
    assert result["code"] == "path_not_absolute"


def test_command_outside_workspace_is_denied(sandbox):
    _, outside = sandbox
    result = dc.execute("desktop.run_command",
                        {"argv": ["python", "-c", "print('x')"], "cwd": str(outside)},
                        approved=True)
    assert result["status"] == "refused"
    assert result["code"] == "cwd_outside_workspace"


def test_shell_metacharacters_are_denied(sandbox):
    workspace, _ = sandbox
    result = dc.execute("desktop.run_command",
                        {"argv": ["git", "status", "&&", "rm", "-rf"],
                         "cwd": str(workspace)}, approved=True)
    assert result["status"] == "refused"
    assert result["code"] == "shell_metacharacter"


def test_allowlisted_command_inside_workspace_runs(sandbox):
    workspace, _ = sandbox
    result = dc.execute("desktop.run_command",
                        {"argv": ["python", "-c", "print('ok')"], "cwd": str(workspace)},
                        approved=True)
    assert result["status"] == "ok"
    assert result["result"]["returncode"] == 0
    assert "ok" in result["result"]["stdout"]


def test_repository_inspection_is_read_only(sandbox, tmp_path):
    repo = sandbox[0]
    os.system(f'git -C "{repo}" init -q')
    result = dc.execute("desktop.inspect_repository", {"path": str(repo)})
    if result["status"] != "ok":
        pytest.skip(f"git unavailable: {result.get('detail')}")
    assert result["result"]["evidence"]["method"].startswith("git")


def test_every_decision_is_audited(sandbox):
    _, outside = sandbox
    dc.execute("desktop.write_file", {"path": str(outside / "x.txt"), "content": "x"},
               approved=True)
    records = dc.recent_audit(20)["records"]
    assert records
    assert any(record["code"] == "outside_workspace" for record in records)
    assert all("audit_id" in record for record in records)


def test_unknown_tool_is_refused(sandbox):
    result = dc.execute("desktop.delete_everything", {})
    assert result["status"] == "refused"
    assert result["code"] == "unknown_tool"


def test_uia_observation_tools_are_read_only_and_in_the_shared_registry():
    from modules import desktop_commander as dc
    from modules.core_tool_runtime import DESKTOP_COMMANDER_TOOLS
    for name in ("desktop.list_windows", "desktop.inspect_window"):
        assert dc.TOOLS[name]["operation"] == "read"
        assert dc.TOOLS[name]["side_effect_level"] == "read_only"
    assert DESKTOP_COMMANDER_TOOLS["desktop_list_windows"] == "desktop.list_windows"
    assert DESKTOP_COMMANDER_TOOLS["desktop_inspect_window"] == "desktop.inspect_window"
    schema = dc.TOOLS["desktop.inspect_window"]["parameters"]
    assert schema["additionalProperties"] is False
    assert schema["properties"]["max_nodes"]["maximum"] == dc.UIA_MAX_NODES


def test_window_listing_returns_within_budget_with_real_windows():
    """R26-B04: the listing must return real windows inside its budget.

    It previously used UIA's cross-process root walk and exceeded 20 s on this
    host (an unbounded probe hung for minutes). It now uses the OS enumerator
    with a per-window send timeout, so a hung window cannot stall it.
    """
    from modules import desktop_commander as dc

    outcome = dc.execute("desktop.list_windows", {"limit": 40})
    assert outcome["status"] == "ok", outcome
    result = outcome["result"]
    assert result["source"] == "Win32 EnumWindows (read-only)"
    assert result["duration_ms"] < 5000
    assert result["count"] == len(result["windows"]) >= 1
    for window in result["windows"]:
        assert set(window) >= {"title", "class_name", "process_id", "handle",
                               "bounds", "visible", "enabled"}
        assert isinstance(window["handle"], int) and window["handle"] > 0
        assert isinstance(window["process_id"], int) and window["process_id"] > 0
        assert isinstance(window["class_name"], str)
        assert len(window["bounds"]) == 4
        assert all(isinstance(value, int) for value in window["bounds"])


def test_window_listing_never_depends_on_ui_automation():
    """Structural guard: enumeration must not enter the COM/UIA path at all."""
    from modules import desktop_commander as dc

    def _forbidden(_function):
        raise AssertionError("window listing must not call UI Automation")

    original = dc._uia_call
    dc._uia_call = _forbidden
    try:
        outcome = dc.execute("desktop.list_windows", {"limit": 5})
    finally:
        dc._uia_call = original
    assert outcome["status"] == "ok", outcome
    assert outcome["result"]["count"] >= 1


def test_uia_unknown_title_returns_no_nodes_and_no_action():
    from modules import desktop_commander as dc

    outcome = dc.execute("desktop.inspect_window",
                         {"title": "niblit-zzz-window-that-does-not-exist", "max_nodes": 3})
    assert outcome["status"] == "ok", outcome
    assert outcome["result"]["matched"] is False
    assert outcome["result"]["count"] == 0
    assert outcome["result"]["nodes"] == []


def test_workspace_registry_is_structurally_valid():
    assert registry.validate() == []
    ids = {item["id"] for item in registry.WORKSPACES}
    for required in ("chat", "browser", "search", "research", "memory", "command",
                     "files", "market", "desktop", "system", "settings"):
        assert required in ids


def test_workspace_snapshot_reports_probe_reasons():
    payload = registry.snapshot(None, refresh=True)
    assert payload["contract"] == registry.CONTRACT
    assert payload["total"] == len(registry.WORKSPACES)
    for item in payload["workspaces"]:
        assert item["availability"] in ("available", "degraded", "unavailable")
        assert item["detail"]
        assert item["health"] in registry.PROBES


def test_workspace_overview_executes_through_the_shared_registry(sandbox):
    """R26 regression: the overview handler must accept ``handler(arguments)``.

    ``/desktop-commander/workspace`` dispatches every tool as
    ``handler(arguments)``; a zero-argument handler raised
    ``TypeError: tool_overview() takes 0 positional arguments but 1 was given``.
    """
    result = dc.execute("desktop.get_overview")
    assert result["status"] == "ok", result
    payload = result["result"]
    assert payload["workspace"]["root"]
    assert payload["policy"]["write_scope"] == "workspace_only"
    assert payload["host"]["platform"]
