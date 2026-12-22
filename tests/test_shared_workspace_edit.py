"""First slice of the shared-workspace write design: approval-gated shared edits."""
from __future__ import annotations

import contextlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules import approval_authority, shared_workspace_edit as swe, workspace_selection
from modules import workspace_tools as wt
from modules.core_tool_runtime import command_scope, evaluate_layer8_tool
from modules.core_tool_runtime import GOVERNED_COMMAND_METADATA


@pytest.fixture(autouse=True)
def _reset_singleton():
    from modules.core_tool_runtime import reset_governed_tool_loop
    reset_governed_tool_loop()
    yield
    reset_governed_tool_loop()


@pytest.fixture
def shared_jail(tmp_path, monkeypatch):
    root = tmp_path / "NiblitAIOS"
    ws = root / "workspace"
    ws.mkdir(parents=True)
    (root / "repo").mkdir()
    monkeypatch.setattr(workspace_selection, "ROOTS", {
        root_id: root for root_id in workspace_selection.ROOTS
    })
    monkeypatch.setitem(workspace_selection.ROOTS, "niblit-workspace", ws)
    monkeypatch.setenv("NIBLIT_WORKSPACE_ROOT", str(ws))
    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit",
                        lambda *a, **k: True)
    monkeypatch.setattr(swe, "_audit", lambda *a, **k: True)
    return ws


@contextlib.contextmanager
def _scope():
    with command_scope(
        workspace_id="chat",
        actor_id="gemini.collaborator",
        request_id="test-shared-edit",
        principal_context={"principal_id": "gemini.collaborator",
                           "role": "niblit.engineering_operator"},
    ):
        yield


def _approve(approval_id: str) -> None:
    decided = approval_authority.decide_agent_tool_approval(
        approval_id, approve=True, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")
    assert decided["approved"] is True


def test_shared_edit_requests_approval_then_applies_exact_once_with_backup(shared_jail):
    target = shared_jail / "ROADMAP.md"
    target.write_text("alpha\nbeta\n", encoding="utf-8")
    with _scope():
        request = swe.shared_edit("ROADMAP.md", "beta", "gamma")
    assert request["ok"] is False
    assert request["status"] == "approval_required"
    assert request["approval_id"].startswith("niblit-apr-")
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n"
    pending = approval_authority.pending_agent_tool_approvals(("niblit_shared_edit",))
    entry = next(item for item in pending
                 if item["approval_id"] == request["approval_id"])
    assert entry["principal_id"] == "gemini.collaborator"
    assert entry["target_path"] == str(target.resolve())
    assert "-beta" in entry["preview"]["diff"]
    assert "+gamma" in entry["preview"]["diff"]

    _approve(request["approval_id"])
    with _scope():
        applied = swe.shared_edit("ROADMAP.md", "beta", "gamma",
                                  approval_id=request["approval_id"])
    assert applied["ok"] is True, applied
    assert applied["edited"] is True and applied["audit_recorded"] is True
    assert applied["backup_path"] and Path(applied["backup_path"]).exists()
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"

    with _scope():
        replay = swe.shared_edit("ROADMAP.md", "gamma", "delta",
                                 approval_id=request["approval_id"])
    assert replay["ok"] is False
    assert target.read_text(encoding="utf-8") == "alpha\ngamma\n"


def test_shared_edit_approval_is_bound_to_exact_path_and_text(shared_jail):
    docs = shared_jail / "docs"
    docs.mkdir()
    guide = docs / "guide.md"
    guide.write_text("one\ntwo\n", encoding="utf-8")
    roadmap = shared_jail / "ROADMAP.md"
    roadmap.write_text("one\ntwo\n", encoding="utf-8")
    with _scope():
        request = swe.shared_edit("docs/guide.md", "one", "ONE")
    _approve(request["approval_id"])
    # Different path, different old text and different new text must not consume it.
    with _scope():
        wrong_path = swe.shared_edit("ROADMAP.md", "one", "ONE",
                                     approval_id=request["approval_id"])
        wrong_old = swe.shared_edit("docs/guide.md", "two", "TWO",
                                    approval_id=request["approval_id"])
        wrong_new = swe.shared_edit("docs/guide.md", "one", "ONE!\n",
                                    approval_id=request["approval_id"])
    for result in (wrong_path, wrong_old, wrong_new):
        assert result["ok"] is False
    assert roadmap.read_text(encoding="utf-8") == "one\ntwo\n"
    assert guide.read_text(encoding="utf-8") == "one\ntwo\n"
    # The original approval is still valid for the exact bound request.
    with _scope():
        applied = swe.shared_edit("docs/guide.md", "one", "ONE",
                                  approval_id=request["approval_id"])
    assert applied["ok"] is True
    assert guide.read_text(encoding="utf-8") == "ONE\ntwo\n"


def test_shared_edit_path_allowlist_rejects_outside_and_non_markdown(shared_jail):
    docs = shared_jail / "docs"
    docs.mkdir()
    (shared_jail / "notes.md").write_text("old\n", encoding="utf-8")
    (docs / "guide.md").write_text("old\n", encoding="utf-8")
    (docs / "image.pdf").write_text("not markdown\n", encoding="utf-8")
    (shared_jail.parent / "outside.md").write_text("old\n", encoding="utf-8")
    refused = [
        "../outside.md", "/abs.md", "docs/../ROADMAP.md", "notes.md",
        "docs/image.pdf", "docs/.env.md", "README.md", "",
    ]
    with _scope():
        for path in refused:
            result = swe.shared_edit(path, "old", "new")
            assert result["ok"] is False, path
            assert result["status"] == "denied", path
    assert (shared_jail / "notes.md").read_text(encoding="utf-8") == "old\n"
    assert (docs / "guide.md").read_text(encoding="utf-8") == "old\n"
    assert (shared_jail.parent / "outside.md").read_text(encoding="utf-8") == "old\n"

    with _scope():
        allowed = swe.shared_edit("docs/guide.md", "old", "new")
    assert allowed["status"] == "approval_required"


def test_shared_edit_is_registered_on_governed_loop_and_handler_gate():
    from modules.external_capability_facade import CapabilityFacade
    from modules.core_tool_runtime import build_governed_tool_loop

    assert GOVERNED_COMMAND_METADATA["shared_edit"]["side_effect_level"] == "mutation"
    assert GOVERNED_COMMAND_METADATA["shared_edit"]["requires_authorization"] is True
    assert evaluate_layer8_tool("shared_edit", {}) is None
    principal = SimpleNamespace(principal_id="gemini.collaborator",
                                has_scope=lambda scope: scope == "niblit.read")
    record = {"approval": "operator", "tool_name": "niblit_shared_edit"}
    assert CapabilityFacade._requires_approval(principal, record, {}) is False
    loop = build_governed_tool_loop(lambda: None)
    assert "shared_edit" in loop.allowed_tool_names()
    profiles = json.loads((Path(__file__).resolve().parents[1] /
                           "config/mcp_client_profiles.v1.json").read_text(encoding="utf-8"))["profiles"]
    for pid in ("gemini.collaborator", "chatgpt.user", "freebuff.agent", "claude-svc-01",
                "gordon.collaborator", "buffy.agent", "unity.agent"):
        assert "niblit_shared_edit" in profiles[pid]["tool_allowlist"], pid
        assert profiles[pid]["expected_tool_count"] == len(profiles[pid]["tool_allowlist"]), pid
    for pid in ("freebuff.engineering_operator", "localmodel.agent", "niblit.gguf.local",
                "external.readonly"):
        assert "niblit_shared_edit" not in profiles[pid]["tool_allowlist"], pid
