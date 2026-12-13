from __future__ import annotations

import time
from pathlib import Path

import pytest

from modules.governance_durable_adapter import (
    CoreDurableGovernanceAdapter,
    DurableGovernanceAdapterError,
    PROTECTED_POSITION_ID,
)


class FakeCoreAuthority:
    def __init__(self):
        self.consumed = []

    @staticmethod
    def canonical_action_digest(*, principal_id, tool_name, workspace_root, action):
        from modules.approval_authority import canonical_action_digest
        return canonical_action_digest(
            principal_id=principal_id, tool_name=tool_name,
            workspace_root=workspace_root, action=action)

    def consume_approval(self, **kwargs):
        self.consumed.append(kwargs["approval_id"])
        return {"consumed": True, "action_digest": "a" * 64}


def make_adapter(tmp_path, authority=None):
    ledger = tmp_path / "governance" / "ledger.sqlite3"
    assert str(ledger).lower().startswith("d:\\")
    adapter = CoreDurableGovernanceAdapter(
        enabled=True, ledger_path=ledger,
        core_approval_authority=authority or FakeCoreAuthority(),
    )
    return adapter, ledger


def approval_record():
    from modules.approval_authority import canonical_action_digest
    now = time.time()
    action = {"tool": "niblit_system_status"}
    return {
        "approval_id": "niblit-apr-test-reference",
        "principal_id": "operator",
        "tool_name": "niblit_system_status",
        "workspace_root": r"D:\\NiblitAIOS",
        "created_at": now,
        "expires_at": now + 300,
        "action_digest": canonical_action_digest(
            principal_id="operator", tool_name="niblit_system_status",
            workspace_root=r"D:\\NiblitAIOS", action=action),
    }


def test_adapter_is_disabled_by_default_and_does_not_open_ledger():
    adapter = CoreDurableGovernanceAdapter()
    assert adapter.enabled is False
    with pytest.raises(DurableGovernanceAdapterError, match="adapter_disabled"):
        adapter.verify_audit_chain()


def test_mirror_requires_explicit_core_operator_confirmation(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    with pytest.raises(DurableGovernanceAdapterError, match="operator_approval_required"):
        adapter.record_operator_approval(
            core_approval=approval_record(), action="mcp.external.verify",
            scope="mcp verify", environment="infra", approver="operator",
            binding={"tool": "niblit_system_status"},
            operator_confirmed=False, issuer_channel="external_mcp",
        )
    assert adapter.verify_audit_chain()["records"] == 0
    adapter.close()


def test_core_approval_mirrored_and_consumed_once_with_hash_chained_audit(tmp_path):
    authority = FakeCoreAuthority()
    adapter, _ = make_adapter(tmp_path, authority)
    mirrored = adapter.record_operator_approval(
        core_approval=approval_record(), action="mcp.external.verify",
        scope="mcp verify", environment="infra", approver="operator",
        binding={"tool": "niblit_system_status"},
        operator_confirmed=True, issuer_channel="core_operator_ui",
    )
    assert mirrored["mirrored"] is True
    assert mirrored["authority"] == "core_approval_authority"
    with pytest.raises(DurableGovernanceAdapterError, match="approval_mirror_already_exists"):
        adapter.record_operator_approval(
            core_approval=approval_record(), action="mcp.external.verify",
            scope="mcp verify", environment="infra", approver="operator",
            binding={"tool": "niblit_system_status"},
            operator_confirmed=True, issuer_channel="core_operator_ui",
        )
    result = adapter.consume_approval(
        approval_id="niblit-apr-test-reference", principal_id="operator",
        tool_name="niblit_system_status", workspace_root="D:\\NiblitAIOS",
        action={"tool": "niblit_system_status"},
    )
    assert result["consumed"] is True
    assert result["durable_consumed"] is True
    assert authority.consumed == ["niblit-apr-test-reference"]
    chain = adapter.verify_audit_chain()
    assert chain["valid"] is True
    assert chain["records"] == 2
    with pytest.raises(DurableGovernanceAdapterError, match="approval_mirror_already_exists"):
        adapter.record_operator_approval(
            core_approval=approval_record(), action="mcp.external.verify",
            scope="mcp verify", environment="infra", approver="operator",
            binding={"tool": "niblit_system_status"},
            operator_confirmed=True, issuer_channel="core_operator_ui",
        )
    with pytest.raises(DurableGovernanceAdapterError, match="durable_approval_replayed_or_missing"):
        adapter.consume_approval(
            approval_id="niblit-apr-test-reference", principal_id="operator",
            tool_name="niblit_system_status", workspace_root="D:\\NiblitAIOS",
            action={"tool": "niblit_system_status"},
        )
    adapter.close()


def test_adapter_integrates_with_real_core_approval_authority(tmp_path, monkeypatch):
    from modules import approval_authority

    core_db = tmp_path / "core-approvals.sqlite3"
    monkeypatch.setattr(approval_authority, "_database_path", lambda: core_db)
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    action = {"capability": "niblit_system_status"}
    core_approval = approval_authority.issue_approval(
        principal_id="operator", tool_name="niblit_system_status",
        workspace_root=r"D:\\NiblitAIOS", action=action, ttl_seconds=300,
    )
    approval_authority.approve_approval(
        approval_id=core_approval["approval_id"], principal_id="operator",
        tool_name="niblit_system_status", workspace_root=r"D:\\NiblitAIOS",
        action=action, approved_by="human.operator",
        approver_role="niblit.operator", channel="desktop",
    )
    adapter, _ = make_adapter(tmp_path, approval_authority)
    adapter.record_operator_approval(
        core_approval=core_approval, action="mcp.external.verify",
        scope="mcp verify", environment="infra", approver="operator",
        binding=action, operator_confirmed=True, issuer_channel="core_operator_ui",
    )
    consumed = adapter.consume_approval(
        approval_id=core_approval["approval_id"], principal_id="operator",
        tool_name="niblit_system_status", workspace_root=r"D:\\NiblitAIOS",
        action=action,
    )
    assert consumed["consumed"] is True
    assert adapter.verify_audit_chain()["valid"] is True
    adapter.close()


def test_restart_plan_is_pinned_and_mismatch_is_not_authorized(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    correct = {
        "niblit-core": {"port": 8801, "pid": 18468},
        "niblit-mcp-gateway": {"port": 8794, "pid": 4404},
    }
    manifest = adapter.build_restart_plan(observed_services=correct, change_id="core-adapter-test")
    assert manifest["manifest_valid"] is True
    assert manifest["execution_authorized"] is False
    assert manifest["restart_allowed"] is False
    changed = dict(correct)
    changed["niblit-core"] = {"port": 8801, "pid": 99999}
    mismatch = adapter.build_restart_plan(observed_services=changed, change_id="core-adapter-test")
    assert mismatch["manifest_valid"] is False
    assert mismatch["pid_port_set_matches"] is False
    adapter.close()


def test_trading_defaults_and_protected_position_exclusion():
    ordinary = CoreDurableGovernanceAdapter.trading_posture({"position_id": "123"})
    assert ordinary == {
        "backend_default": "paper", "dispatched": False,
        "dispatch_authorized": False,
        "excluded_position_id": PROTECTED_POSITION_ID,
        "request_excluded": False,
    }
    protected = CoreDurableGovernanceAdapter.trading_posture(
        {"position_id": PROTECTED_POSITION_ID})
    assert protected["request_excluded"] is True
    assert protected["dispatched"] is False
    assert protected["backend_default"] == "paper"


def test_mcp_401_is_pending_not_authenticated_and_probe_can_verify(tmp_path):
    adapter, _ = make_adapter(tmp_path)
    pending = adapter.verify_mcp_handshake(
        endpoint_url="https://mcp.example.test/mcp",
        public_health_status=200, unauthenticated_mcp_status=401,
        www_authenticate='Bearer resource_metadata="https://mcp.example.test/.well-known/oauth-protected-resource"',
    )
    assert pending["status"] == "oauth_handshake_pending"
    assert pending["authenticated"] is False
    verified = adapter.verify_mcp_handshake(
        endpoint_url="https://mcp.example.test/mcp",
        public_health_status=200, unauthenticated_mcp_status=401,
        authenticated_probe=lambda: {
            "authenticated": True,
            "tools": [{"name": "niblit_system_status"}],
            "system_status": {"ok": True},
        },
    )
    assert verified["status"] == "authenticated_mcp_verified"
    assert verified["authenticated"] is True
    adapter.close()
