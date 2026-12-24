"""Approval-gated canonical memory writes: exact binding, single use and audit."""
from __future__ import annotations

import contextlib
import json

import pytest

from modules import approval_authority, memory_write, workspace_selection
from modules.core_tool_runtime import command_scope


class FakeBridge:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def write_note(self, **kwargs):
        self.calls.append(kwargs)
        return {"ok": True, "record_id": "mem-test-1", "subject": kwargs["subject"]}


class FakeRegistry:
    def __init__(self) -> None:
        self.audits: list[tuple] = []
        self.executions: list[tuple] = []

    def record_execution(self, **kwargs):
        self.executions.append(kwargs)

    def record_audit(self, event, subject, outcome, detail):
        self.audits.append((event, subject, outcome, json.loads(detail)))


@pytest.fixture
def memory_env(tmp_path, monkeypatch):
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
    approval_audits: list[tuple] = []

    def fake_core_audit(action, outcome, principal, tool, root_path, digest, **kwargs):
        approval_audits.append({"action": action, "outcome": outcome,
                                "principal": principal, "tool": tool, **kwargs})
        return True

    monkeypatch.setattr(approval_authority, "_record_core_audit", fake_core_audit)
    registry = FakeRegistry()
    from modules import capability_registry
    monkeypatch.setattr(capability_registry, "get_capability_registry", lambda: registry)
    bridge = FakeBridge()
    from modules import native_evidence_learning
    monkeypatch.setattr(native_evidence_learning, "NativeMemoryBridge", lambda: bridge)
    return ws, bridge, registry, approval_audits


@contextlib.contextmanager
def _scope(actor="chatgpt.user"):
    with command_scope(
        workspace_id="chat",
        actor_id=actor,
        request_id="test-memory",
        principal_context={"principal_id": actor, "role": "niblit.engineering_operator"},
    ):
        yield


def _approve(approval_id: str) -> None:
    decided = approval_authority.decide_agent_tool_approval(
        approval_id, approve=True, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")
    assert decided["approved"] is True


def test_memory_write_requires_exact_args_once_and_audits_principal_and_approval(memory_env):
    _ws, bridge, registry, approval_audits = memory_env
    with _scope():
        request = memory_write.memory_remember(
            "Harness summary", "Codex inspected the shared roadmap.",
            kind="task_summary", sources=["docs/CODEX_HARNESS.md"])
    assert request["ok"] is False and request["status"] == "approval_required"
    assert request["approval_id"].startswith("niblit-apr-")
    assert request["target_path"] == "memory://task_summary/Harness summary"
    assert bridge.calls == []
    pending = approval_authority.pending_agent_tool_approvals(("niblit_memory_remember",))
    entry = next(item for item in pending if item["approval_id"] == request["approval_id"])
    assert entry["principal_id"] == "chatgpt.user"
    assert entry["target_path"] == "memory://task_summary/Harness summary"
    assert entry["preview"]["content_preview"] == "Codex inspected the shared roadmap."
    assert entry["preview"]["sources"] == ["docs/CODEX_HARNESS.md"]
    _approve(request["approval_id"])

    with _scope():
        wrong_subject = memory_write.memory_remember(
            "Other summary", "Codex inspected the shared roadmap.",
            kind="task_summary", sources=["docs/CODEX_HARNESS.md"],
            approval_id=request["approval_id"])
        wrong_content = memory_write.memory_remember(
            "Harness summary", "Tampered content.",
            kind="task_summary", sources=["docs/CODEX_HARNESS.md"],
            approval_id=request["approval_id"])
        wrong_kind = memory_write.memory_remember(
            "Harness summary", "Codex inspected the shared roadmap.",
            kind="workspace_note", sources=["docs/CODEX_HARNESS.md"],
            approval_id=request["approval_id"])
        wrong_sources = memory_write.memory_remember(
            "Harness summary", "Codex inspected the shared roadmap.",
            kind="task_summary", sources=["other.md"],
            approval_id=request["approval_id"])
    for denied in (wrong_subject, wrong_content, wrong_kind, wrong_sources):
        assert denied["ok"] is False and denied["status"] == "denied"
    assert bridge.calls == []

    with _scope():
        applied = memory_write.memory_remember(
            "Harness summary", "Codex inspected the shared roadmap.",
            kind="task_summary", sources=["docs/CODEX_HARNESS.md"],
            approval_id=request["approval_id"])
    assert applied["ok"] is True and applied["written"] is True
    assert len(bridge.calls) == 1
    call = bridge.calls[0]
    assert call["subject"] == "Harness summary"
    assert call["kind"] == "task_summary"
    assert call["sources"] == ["docs/CODEX_HARNESS.md"]
    assert "approval_id" not in applied
    assert applied["audit_recorded"] is True

    allowed = [detail for _event, _subject, outcome, detail in registry.audits
               if outcome == "allowed"]
    assert allowed and allowed[-1]["principal_id"] == "chatgpt.user"
    assert allowed[-1]["approval_id"] == request["approval_id"]
    assert any(item.get("approval_id") == request["approval_id"]
               and item.get("principal") == "chatgpt.user"
               for item in approval_audits)

    with _scope():
        replay = memory_write.memory_remember(
            "Harness summary", "Codex inspected the shared roadmap.",
            kind="task_summary", sources=["docs/CODEX_HARNESS.md"],
            approval_id=request["approval_id"])
    assert replay["ok"] is False and replay["reason_code"] == "approval_replayed"
    assert len(bridge.calls) == 1


def test_memory_write_validates_inputs(memory_env):
    _ws, bridge, _registry, _approval_audits = memory_env
    with _scope():
        assert memory_write.memory_remember("", "content")["reason_code"] == "subject_required"
        assert memory_write.memory_remember("subject", "")["reason_code"] == "content_required"
        assert memory_write.memory_remember("subject", "content", kind="bad")["reason_code"] == "kind_invalid"
        assert memory_write.memory_remember("subject", "content", sources="bad")["reason_code"] == "sources_invalid"
    assert bridge.calls == []


def test_memory_write_profile_scope_and_handler_gate():
    from modules.external_capability_facade import HANDLER_APPROVAL_TOOLS, load_exposure
    from modules.mcp_profile_policy import get_profile

    assert "niblit_memory_remember" in HANDLER_APPROVAL_TOOLS
    record = next(item for item in load_exposure() if item["tool_name"] == "niblit_memory_remember")
    assert record["side_effect_level"] == "mutation"
    assert record["requires_authorization"] is True
    for profile_id in ("chatgpt.user", "antigravity.user", "freebuff.user"):
        profile = get_profile(profile_id)
        assert "niblit_memory_remember" in profile["tool_allowlist"]
        assert profile["expected_tool_count"] == len(profile["tool_allowlist"]) == 36
    repo_list = next(item for item in load_exposure() if item["tool_name"] == "niblit_list_repositories")
    assert {"chatgpt.user", "antigravity.user", "freebuff.user"} <= set(repo_list["denied_principals"])
