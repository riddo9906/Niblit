from __future__ import annotations

from contextlib import contextmanager
from threading import RLock
from types import SimpleNamespace

from modules.agent_tool_approval import (
    consume_pending_approval, operator_origin_allowed, register_pending_approvals,
)


def test_authorization_trace_gets_core_digest_bound_approval(monkeypatch, tmp_path):
    from modules import approval_authority, workspace_selection

    name = "mcp_desktop_write_file"
    pending = {}
    issued = []
    root = str(tmp_path)
    monkeypatch.setattr(workspace_selection, "load_workspace_settings", lambda: {"test": True})
    monkeypatch.setattr(
        workspace_selection, "resolve_workspace_selection",
        lambda settings, explicit_workspace_id: {
            "workspace_id": explicit_workspace_id, "root_path": root,
        },
    )

    def issue(**kwargs):
        issued.append(kwargs)
        return {"approval_id": "niblit-apr-" + "a" * 43, "expires_at": 900.0}

    monkeypatch.setattr(approval_authority, "issue_approval", issue)
    trace = [{
        "tool_call_id": "call-write-1",
        "tool": name,
        "arguments": {"path": "notes.txt", "content": "hello"},
        "workspace_id": "chat",
        "status": "authorization_required",
        "error": "Layer 8 policy denied this capability: approval_required",
    }]
    principal = {
        "principal_id": "agent.niblit", "role": "niblit.engineering_operator",
        "scopes": ["niblit.engineering"], "workspaces": ["chat"],
        "auth_method": "core_agent",
    }
    register_pending_approvals(
        "request-r16-1", trace, pending, RLock(),
        {name: {"requires_authorization": True, "side_effect_level": "mutation"}},
        {name: "command.mcp.desktop.write_file"},
        principal_context=principal, default_workspace_id="chat",
    )
    approval_id = trace[0].get("approval_id")
    assert approval_id == "niblit-apr-" + "a" * 43
    assert pending[approval_id]["request_id"] == "request-r16-1"
    assert pending[approval_id]["tool"] == name
    assert pending[approval_id]["arguments"]["path"] == "notes.txt"
    assert pending[approval_id]["principal_id"] == "agent.niblit"
    assert pending[approval_id]["workspace_id"] == "chat"
    assert issued[0]["tool_name"] == "desktop_write_file"
    assert issued[0]["action"]["target_path"] == str(tmp_path / "notes.txt")
    assert trace[0]["approval_target"] == str(tmp_path / "notes.txt")


def test_approval_registry_ignores_unprotected_and_unknown_tools():
    pending = {}
    trace = [
        {"tool": "safe_read", "arguments": {}, "status": "authorization_required",
         "error": "approval_required"},
        {"tool": "unknown_write", "arguments": {}, "status": "authorization_required",
         "error": "approval_required"},
        {"tool": "approved_tool", "arguments": {}, "status": "success"},
    ]
    register_pending_approvals(
        "request", trace, pending, RLock(),
        {"safe_read": {"requires_authorization": False, "side_effect_level": "read_only"}},
        {"unknown_write": "command.unknown"},
        principal_context={"principal_id": "agent.niblit"},
    )
    assert pending == {}
    assert all("approval_id" not in item for item in trace)


def test_pending_approval_is_consumed_exactly_once():
    pending = {"a" * 32: {"tool": "write_file", "arguments": {"path": "safe.txt"}, "expires_at": 200}}
    lock = RLock()
    first, state = consume_pending_approval("a" * 32, pending, lock, now=100)
    second, second_state = consume_pending_approval("a" * 32, pending, lock, now=100)
    assert state == "consumed"
    assert first["tool"] == "write_file"
    assert second is None and second_state == "unavailable"
    assert pending == {}


def test_expired_approval_is_removed_without_execution():
    pending = {"b" * 32: {"tool": "write_file", "arguments": {}, "expires_at": 100}}
    item, state = consume_pending_approval("b" * 32, pending, RLock(), now=100)
    assert item is None and state == "expired"
    assert pending == {}


def test_core_not_ready_keeps_valid_approval_pending():
    pending = {"c" * 32: {"tool": "write_file", "arguments": {}, "expires_at": 200}}
    item, state = consume_pending_approval(
        "c" * 32, pending, RLock(), now=100, ready=lambda: False,
    )
    assert state == "not_ready"
    assert item["tool"] == "write_file"
    assert "c" * 32 in pending


def test_operator_origin_accepts_local_and_tailscale_clients_only():
    local = SimpleNamespace(
        headers={"origin": "tauri://localhost", "host": "127.0.0.1:5310"},
        client=SimpleNamespace(host="127.0.0.1"),
    )
    tailscale = SimpleNamespace(
        headers={"origin": "http://100.100.20.30:5202", "host": "100.100.20.30:5310"},
        client=SimpleNamespace(host="100.100.20.30"),
    )
    external = SimpleNamespace(
        headers={"origin": "https://example.com", "host": "203.0.113.10:5310"},
        client=SimpleNamespace(host="203.0.113.10"),
    )
    assert operator_origin_allowed(local)
    assert operator_origin_allowed(tailscale)
    assert not operator_origin_allowed(external)


def test_operator_origin_rejects_cross_host_trusted_origin_and_host():
    mismatched = SimpleNamespace(
        headers={"origin": "http://100.100.20.30:5202", "host": "localhost:8801"},
        client=SimpleNamespace(host="100.100.20.30"),
    )
    assert not operator_origin_allowed(mismatched)


def test_operator_origin_does_not_trust_forwarded_peer_headers():
    spoofed = SimpleNamespace(
        headers={
            "origin": "http://100.100.20.30:5202",
            "host": "100.100.20.30:8801",
            "x-forwarded-for": "100.100.20.30",
            "forwarded": "for=100.100.20.30;host=100.100.20.30",
        },
        client=SimpleNamespace(host="203.0.113.10"),
    )
    assert not operator_origin_allowed(spoofed)


def test_approve_once_records_core_decision_then_replays_exact_call(monkeypatch):
    import asyncio

    import server
    from modules import (
        agent_tool_approval, approval_authority, core_tool_runtime, workspace_tools,
    )

    approval_id = "niblit-apr-" + "a" * 43
    pending = {
        "request_id": "req-artifact",
        "tool": "mcp_bountyforge_submit",
        "approval_tool_name": "mcp_bountyforge_submit",
        "arguments": {"package_id": "pkg-123"},
        "action_binding": {
            "package_id": "pkg-123",
            "target_path": r"D:\BountyForge\bountyforge-0.2.0-windows",
        },
        "principal_id": "agent.niblit",
        "principal_context": {
            "principal_id": "agent.niblit",
            "role": "niblit.engineering_operator",
            "scopes": ["niblit.engineering"],
            "workspaces": ["bountyforge"],
            "auth_method": "core_agent",
        },
        "workspace_id": "bountyforge",
        "workspace_root": r"D:\BountyForge\bountyforge-0.2.0-windows",
        "core_approval_id": approval_id,
        "expires_at": 900.0,
    }
    core = object()
    invoked = []
    selected_workspaces = []
    scope_seen = {}
    decision_calls = []

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: True)
    monkeypatch.setattr(server, "get_core", lambda: core)
    monkeypatch.setitem(server._AGENT_TOOL_APPROVALS, approval_id, dict(pending))

    def consume(*args, **kwargs):
        item = dict(pending)
        return (item, "consumed") if kwargs["ready"]() else (item, "not_ready")

    monkeypatch.setattr(agent_tool_approval, "consume_pending_approval", consume)
    monkeypatch.setattr(
        approval_authority, "approve_approval",
        lambda **kwargs: decision_calls.append(kwargs) or {"approved": True},
    )
    monkeypatch.setattr(
        core_tool_runtime, "get_governed_tool_loop",
        lambda getter: SimpleNamespace(
            invoke=lambda tool, arguments: (
                invoked.append((tool, arguments))
                or {"status": "success", "result": {"submitted": True}}
            )
        ),
    )

    @contextmanager
    def selected_workspace(workspace_id):
        selected_workspaces.append(workspace_id)
        yield {"workspace_id": workspace_id}

    @contextmanager
    def command_context(**kwargs):
        scope_seen.update(kwargs)
        yield

    monkeypatch.setattr(workspace_tools, "workspace_context", selected_workspace)
    monkeypatch.setattr(core_tool_runtime, "command_scope", command_context)
    response = asyncio.run(server.approve_agent_tool_once(
        server.AgentToolApprovalBody(approval_id=approval_id, decision="approve_once"),
        request=SimpleNamespace(),
    ))

    assert response["status"] == "success"
    assert response["approval_scope"] == "single invocation"
    assert response["approval_recorded"] is True
    assert response["persistent_permission_changed"] is False
    assert selected_workspaces == ["bountyforge"]
    assert invoked == [("mcp_bountyforge_submit", pending["arguments"])]
    assert decision_calls[0]["approved_by"] == "human.local_operator"
    assert decision_calls[0]["approver_role"] == "niblit.operator"
    assert decision_calls[0]["channel"] == "operator_ui"
    assert scope_seen["approval_id"] == approval_id
    assert scope_seen["principal_context"]["principal_id"] == "agent.niblit"


def test_external_approval_decision_route_records_only_and_requires_operator(monkeypatch):
    import asyncio

    from fastapi import HTTPException

    import server
    from modules import approval_authority

    approval_id = "niblit-apr-" + "b" * 43
    calls = []
    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: True)
    monkeypatch.setattr(server, "_local_operator_principal_context", lambda request: {
        "principal_id": "human.local_operator", "role": "niblit.operator"})
    monkeypatch.setattr(
        approval_authority, "decide_agent_tool_approval",
        lambda *args, **kwargs: calls.append((args, kwargs)) or {"status": "approved"},
    )
    response = asyncio.run(server.operator_approval_decision(
        approval_id,
        server.OperatorApprovalDecisionBody(decision="approve_once"),
        request=SimpleNamespace(),
    ))
    assert response["status"] == "approved"
    assert response["executed"] is False
    assert response["retry_required"] is True
    assert response["approval_scope"] == "single invocation"
    assert calls[0][0] == (approval_id,)
    assert calls[0][1]["approve"] is True
    assert calls[0][1]["approved_by"] == "human.local_operator"
    assert calls[0][1]["approver_role"] == "niblit.operator"
    assert calls[0][1]["channel"] == "operator_ui"

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: False)
    try:
        asyncio.run(server.operator_approval_decision(
            approval_id,
            server.OperatorApprovalDecisionBody(decision="deny"),
            request=SimpleNamespace(),
        ))
        raise AssertionError("untrusted origin must be rejected")
    except HTTPException as exc:
        assert exc.status_code == 403
