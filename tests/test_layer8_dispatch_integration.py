from __future__ import annotations

from pathlib import Path

import pytest

from modules import approval_authority
from modules.core_tool_runtime import command_scope, evaluate_layer8_tool


OPERATOR = {
    "principal_id": "human.local_operator",
    "role": "niblit.operator",
    "client_id": "niblit.local.ui",
    "scopes": [
        "niblit.read", "niblit.tasks.write", "niblit.approve",
        "niblit.engineering", "niblit.research.write", "niblit.trading.paper",
    ],
    "workspaces": ["code", "command", "chat", "bountyforge"],
    "auth_method": "local_operator_origin",
}


def _scope(*, principal=OPERATOR, workspace="code", approval_id=None):
    return command_scope(
        workspace_id=workspace,
        actor_id=principal.get("principal_id", ""),
        request_id="trace-layer8-dispatch-test",
        principal_context=principal,
        approval_id=approval_id,
    )


def _audit(_event):
    return None


def test_workspace_write_is_allowed_only_inside_core_resolved_workspace():
    with _scope():
        allowed = evaluate_layer8_tool(
            "workspace_write", {"path": "notes/layer8.txt", "content": "ok"},
            audit_sink=_audit,
        )
        denied = evaluate_layer8_tool(
            "workspace_write",
            {"path": r"D:\NiblitAIOS\secrets\private.txt", "content": "no"},
            audit_sink=_audit,
        )
    assert allowed.allow is True
    assert denied.allow is False


def test_mutation_without_verified_principal_fails_closed():
    with command_scope(workspace_id="code", request_id="trace-no-principal"):
        decision = evaluate_layer8_tool(
            "workspace_write", {"path": "notes.txt", "content": "no"},
            audit_sink=_audit,
        )
    assert decision.allow is False


def test_generic_mutation_requires_a_core_human_approval():
    with _scope():
        decision = evaluate_layer8_tool(
            "mcp_bountyforge_submit", {"package_id": "pkg-123"},
            audit_sink=_audit,
        )
    assert decision.allow is False
    assert decision.reason == "approval_required"


def test_generic_mutation_consumes_exact_core_approval_once(tmp_path, monkeypatch):
    db_path = tmp_path / "approvals.sqlite3"
    monkeypatch.setattr(approval_authority, "_database_path", lambda: db_path)
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *a, **k: True)
    action = {"package_id": "pkg-123"}
    from modules.workspace_selection import load_workspace_settings, resolve_workspace_selection
    selection = resolve_workspace_selection(
        load_workspace_settings(), explicit_workspace_id="bountyforge",
    )
    root = str(Path(selection["root_path"]).resolve())
    binding = {**action, "target_path": root}
    issued = approval_authority.issue_approval(
        principal_id=OPERATOR["principal_id"],
        tool_name="mcp_bountyforge_submit",
        workspace_root=root,
        action=binding,
        ttl_seconds=120,
    )
    approval_authority.approve_approval(
        approval_id=issued["approval_id"],
        principal_id=OPERATOR["principal_id"],
        tool_name="mcp_bountyforge_submit",
        workspace_root=root,
        action=binding,
        approved_by="human.local_operator",
        approver_role="niblit.operator",
        channel="desktop",
    )

    def consume(**kwargs):
        return approval_authority.consume_approval(**kwargs)

    with _scope(approval_id=issued["approval_id"]):
        allowed = evaluate_layer8_tool(
            "mcp_bountyforge_submit", action,
            audit_sink=_audit, approval_consumer_override=consume,
        )
        replay = evaluate_layer8_tool(
            "mcp_bountyforge_submit", action,
            audit_sink=_audit, approval_consumer_override=consume,
        )
    assert allowed.allow is True
    assert replay.allow is False
    assert replay.reason == "approval_replayed"


def test_gemini_collaborator_cannot_use_generic_mutation_approval():
    collaborator = {
        "principal_id": "gemini.collaborator",
        "role": "gemini.collaborator",
        "scopes": ["niblit.read", "niblit.engineering"],
        "workspaces": ["bountyforge"],
        "auth_method": "jwt",
    }
    with _scope(principal=collaborator):
        decision = evaluate_layer8_tool(
            "mcp_bountyforge_submit", {"package_id": "pkg-123"},
            audit_sink=_audit,
        )
    assert decision.allow is False
    assert decision.reason == "principal_action_denied"


def test_live_trading_remains_denied_at_dispatch_boundary():
    with _scope():
        decision = evaluate_layer8_tool(
            "trading.live.dispatch", {"order": {"symbol": "EURUSD"}},
            audit_sink=_audit,
        )
    assert decision.allow is False


def test_real_pdp_is_enforced_by_direct_tool_loop_before_handler(monkeypatch):
    from modules import policy_decision_point
    from modules.llm_tool_loop import LlmToolLoop

    monkeypatch.setattr(
        policy_decision_point, "_record_core_policy_audit", lambda _event: True,
    )
    schema = {
        "type": "function",
        "function": {
            "name": "workspace_write",
            "description": "test workspace write",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        },
    }
    writes = []
    loop = LlmToolLoop()
    loop.register_capability(
        "workspace_write",
        lambda **args: writes.append(args) or {"written": True},
        schema,
    )
    loop._layer8_policy_enforced = True

    with _scope():
        allowed = loop.invoke(
            "workspace_write",
            {"path": "notes/layer8.txt", "content": "inside workspace"},
        )
        denied = loop.invoke(
            "workspace_write",
            {"path": r"D:\\NiblitAIOS\\secrets\\outside.txt", "content": "no"},
        )

    assert allowed["status"] == "success"
    assert denied["status"] == "authorization_required"
    assert writes == [{"path": "notes/layer8.txt", "content": "inside workspace"}]
