from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules.command_registry import CanonicalRuntimeCapabilityRegistry
from modules.governance_core_integration import authorize_operator_command
from modules.governance_durable_adapter import (
    CoreDurableGovernanceAdapter,
    DurableGovernanceAdapterError,
    PROTECTED_POSITION_ID,
)
from modules.operator_commands import execute_operator_command


@pytest.fixture
def operator_core(monkeypatch):
    from modules.permission_manager import PermissionManager
    from modules import core_tool_runtime

    monkeypatch.setattr(PermissionManager, "check", lambda self, action: True)
    monkeypatch.setattr(core_tool_runtime, "_emit_command_event", lambda *args: None)
    calls = []
    registry = CanonicalRuntimeCapabilityRegistry()
    registry.register("example", lambda text: calls.append(text) or "mutated")
    core = SimpleNamespace(command_registry=registry, calls=calls)
    return core


def make_real_adapter(tmp_path, monkeypatch):
    from modules import approval_authority

    assert str(tmp_path).lower().startswith("d:\\")
    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit",
                        lambda *args, **kwargs: True)
    adapter = CoreDurableGovernanceAdapter(
        enabled=True,
        ledger_path=tmp_path / "durable" / "ledger.sqlite3",
        core_approval_authority=approval_authority,
    )
    return adapter, tmp_path / "core-approvals.sqlite3"


def test_operator_ui_confirmation_mirrors_consumes_then_mutates(
    operator_core, tmp_path, monkeypatch
):
    import modules.governance_core_integration as integration

    adapter, core_db = make_real_adapter(tmp_path, monkeypatch)
    monkeypatch.setattr(integration, "get_configured_adapter", lambda: adapter)
    result = execute_operator_command(
        operator_core, "example", {"text": "approved payload"},
        confirmed=True, root=tmp_path,
    )
    assert result["status"] == "success"
    assert operator_core.calls == ["approved payload"]
    assert result["governance"]["backend_default"] == "paper"
    assert result["governance"]["dispatched"] is False
    assert result["governance"]["order_dispatched"] is False
    assert result["governance"]["durable_governance"]["durable_consumed"] is True
    chain = adapter.verify_audit_chain()
    assert chain["valid"] is True
    assert chain["records"] == 2
    assert len(chain["head_hash"]) == 64
    with sqlite3.connect(core_db) as db:
        statuses = [row[0] for row in db.execute(
            "SELECT status FROM operator_approvals"
        )]
    assert statuses == ["consumed"]
    adapter.close()


def test_unconfirmed_operator_command_never_reaches_mutation(
    operator_core, monkeypatch
):
    import modules.governance_core_integration as integration

    monkeypatch.setattr(
        integration, "get_configured_adapter",
        lambda: pytest.fail("adapter must not be consulted before confirmation"),
    )
    result = execute_operator_command(
        operator_core, "example", {"text": "not approved"},
        confirmed=False, root=Path(r"D:\\NiblitAIOS"),
    )
    assert result["status"] == "rejected"
    assert operator_core.calls == []


def test_durable_adapter_refusal_fails_closed_before_handler(
    operator_core, tmp_path, monkeypatch
):
    import modules.governance_core_integration as integration
    from modules import approval_authority

    core_db = tmp_path / "core.sqlite3"
    monkeypatch.setattr(approval_authority, "_database_path", lambda: core_db)
    monkeypatch.setattr(approval_authority, "_record_core_audit",
                        lambda *args, **kwargs: True)

    class RefusingAdapter:
        enabled = True

        def record_operator_approval(self, **kwargs):
            raise DurableGovernanceAdapterError("core_approval_digest_mismatch")

    monkeypatch.setattr(integration, "get_configured_adapter",
                        lambda: RefusingAdapter())
    result = execute_operator_command(
        operator_core, "example", {"text": "payload"},
        confirmed=True, root=tmp_path,
    )
    assert result["status"] == "authorization_required"
    assert operator_core.calls == []


def test_digest_mismatch_fails_closed_before_handler(
    operator_core, tmp_path, monkeypatch
):
    import modules.governance_core_integration as integration
    from modules import approval_authority

    adapter, _ = make_real_adapter(tmp_path, monkeypatch)
    original_issue = approval_authority.issue_approval

    def mismatched_issue(**kwargs):
        approval = original_issue(**kwargs)
        approval["action_digest"] = "0" * 64
        return approval

    monkeypatch.setattr(approval_authority, "issue_approval", mismatched_issue)
    monkeypatch.setattr(integration, "get_configured_adapter", lambda: adapter)
    result = execute_operator_command(
        operator_core, "example", {"text": "payload"},
        confirmed=True, root=tmp_path,
    )
    assert result["status"] == "authorization_required"
    assert operator_core.calls == []
    assert adapter.verify_audit_chain()["records"] == 0
    adapter.close()


def test_protected_position_and_trading_are_refused_without_approval():
    class MustNotBeCalled:
        enabled = True

        def __getattr__(self, name):
            pytest.fail(f"adapter method {name} must not be called")

    adapter = MustNotBeCalled()
    protected = authorize_operator_command(
        adapter, command="trade", invocation=f"close {PROTECTED_POSITION_ID}",
        workspace_root=Path(r"D:\\NiblitAIOS"), operator_confirmed=True,
        risk_class="TRADING",
    )
    assert protected["reason"] == "protected_position_excluded"
    assert protected["dispatched"] is False
    trading = authorize_operator_command(
        adapter, command="trade", invocation="submit order",
        workspace_root=Path(r"D:\\NiblitAIOS"), operator_confirmed=True,
        risk_class="TRADING",
    )
    assert trading["reason"] == "trading_dispatch_not_authorized"
    assert trading["backend_default"] == "paper"
    assert trading["dispatched"] is False


def test_disabled_by_default_does_not_construct_adapter_or_open_ledger(monkeypatch):
    import modules.governance_core_integration as integration

    integration.close_configured_adapter()
    monkeypatch.delenv("NIBLIT_DURABLE_GOVERNANCE_ENABLED", raising=False)
    assert integration.get_configured_adapter() is None


def test_mcp_desktop_consumer_remains_core_only_and_cannot_mirror(
    monkeypatch
):
    from modules import approval_authority, core_tool_runtime, mcp_desktop_tools
    import modules.governance_core_integration as integration

    monkeypatch.setattr(
        integration, "authorize_operator_command",
        lambda *args, **kwargs: pytest.fail("MCP must not call the operator mirror seam"),
    )
    calls = []
    monkeypatch.setattr(mcp_desktop_tools, "_test_approval_mode", lambda: False)
    monkeypatch.setattr(core_tool_runtime, "current_command_scope",
                        lambda: {"actor_id": "external-client"})
    monkeypatch.setattr(approval_authority, "consume_approval",
                        lambda **kwargs: calls.append(kwargs))
    mcp_desktop_tools.consume_approval(
        "opaque-core-approval", "desktop_write_file",
        {"workspace_root": r"D:\\NiblitAIOS", "action": {"path_sha256": "a" * 64}},
    )
    assert len(calls) == 1
    assert calls[0]["principal_id"] == "external-client"
    assert calls[0]["approval_id"] == "opaque-core-approval"


def test_operator_http_confirmation_requires_trusted_ui_origin(monkeypatch):
    from fastapi import HTTPException
    import server

    monkeypatch.setattr(server, "_agent_operator_origin_allowed", lambda request: False)
    body = SimpleNamespace(confirmed=True)
    with pytest.raises(HTTPException) as error:
        server.api_operator_command_execute(body, request=object())
    assert error.value.status_code == 403


def test_dual_consumption_failure_blocks_operator_mutation(
    operator_core, tmp_path, monkeypatch
):
    import modules.governance_core_integration as integration
    from modules import approval_authority

    core_db = tmp_path / "core.sqlite3"
    monkeypatch.setattr(approval_authority, "_database_path", lambda: core_db)
    monkeypatch.setattr(approval_authority, "_record_core_audit",
                        lambda *args, **kwargs: True)

    class DurableConsumeFailure:
        enabled = True

        def record_operator_approval(self, **kwargs):
            return {"mirrored": True}

        def consume_approval(self, **kwargs):
            approval_authority.consume_approval(**kwargs)
            raise DurableGovernanceAdapterError("durable_approval_replayed_or_missing")

    monkeypatch.setattr(integration, "get_configured_adapter",
                        lambda: DurableConsumeFailure())
    result = execute_operator_command(
        operator_core, "example", {"text": "payload"},
        confirmed=True, root=tmp_path,
    )
    assert result["status"] == "authorization_required"
    assert operator_core.calls == []
    with sqlite3.connect(core_db) as db:
        states = [row[0] for row in db.execute(
            "SELECT status FROM operator_approvals"
        )]
    assert states == ["consumed"]

def test_remote_bridge_factory_requires_both_opt_in_flags(monkeypatch):
 import modules.governance_core_integration as integration
 monkeypatch.delenv("NIBLIT_DURABLE_GOVERNANCE_ENABLED",raising=False)
 monkeypatch.setenv("NIBLIT_REMOTE_OPERATOR_AUTH_ENABLED","1")
 assert integration.build_remote_operator_approval_bridge(registry=object(),core_operator_ui_confirmation=lambda *_:True,deliver_challenge=lambda *_:True,allowed_logins={"operator@example.com"}) is None
 monkeypatch.setenv("NIBLIT_DURABLE_GOVERNANCE_ENABLED","1")
 monkeypatch.setattr(integration,"get_configured_adapter",lambda:None)
 assert integration.build_remote_operator_approval_bridge(registry=object(),core_operator_ui_confirmation=lambda *_:True,deliver_challenge=lambda *_:True,allowed_logins={"operator@example.com"}) is None
