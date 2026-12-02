from modules.core_pending_command_binding import CorePendingCommandRegistry


def _register(registry):
    created = registry.register_pending_command(
        command="workspace create", invocation="workspace create alpha",
        action_payload={"operation": "workspace.create", "name": "alpha"},
        scope="operator.command.execute", workspace_root="D:/NiblitAIOS",
        operator_identity="operator@example.com", operator_node_id="node-1",
    )
    assert created["ok"]
    assert registry.bind_challenge(pending_id=created["pending_id"], challenge_id="test-challenge-1")["ok"]
    return created


def _assertion(pending):
    return {"challenge_id": pending["challenge_id"], "operator_confirmed": True, "single_use": True,
            "issuer_channel": "core_operator_ui",
            "action_digest": pending["action_digest"],
            "scope": pending["scope"], "workspace_root": pending["workspace_root"],
            "operator_identity": "operator@example.com", "tailscale_node_id": "node-1"}


def test_verified_assertion_executes_only_core_stored_payload():
    registry = CorePendingCommandRegistry()
    created = _register(registry)
    pending = registry.get_pending(created["pending_id"])
    executed, durable = [], []
    result = registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"], assertion=_assertion(pending),
        durable_consumer=lambda record: durable.append(record) or {"ok": True},
        executor=lambda record: executed.append(record) or {"ok": True},
    )
    assert result["ok"] and result["dispatched"] is False
    assert len(durable) == len(executed) == 1
    assert executed[0]["action_payload"] == {"operation": "workspace.create", "name": "alpha"}
    assert registry.get_pending(created["pending_id"])["status"] == "consumed"


def test_rejects_phone_command_override_digest_scope_and_replay():
    registry = CorePendingCommandRegistry()
    created = _register(registry)
    pending = registry.get_pending(created["pending_id"])
    executed = []
    altered = {**_assertion(pending), "command": "delete all", "arguments": {"force": True}}
    denied = registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"], assertion=altered,
        durable_consumer=lambda _: {"ok": True}, executor=lambda row: executed.append(row) or {"ok": True})
    assert denied["reason"] == "android_command_override_rejected"
    assert executed == []
    bad = {**_assertion(pending), "action_digest": "0" * 64}
    assert registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"], assertion=bad,
        durable_consumer=lambda _: {"ok": True}, executor=lambda row: executed.append(row) or {"ok": True}
    )["reason"] == "action_digest_mismatch"
    ok = registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"], assertion=_assertion(pending),
        durable_consumer=lambda _: {"ok": True}, executor=lambda row: executed.append(row) or {"ok": True})
    assert ok["ok"]
    assert registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"], assertion=_assertion(pending),
        durable_consumer=lambda _: {"ok": True}, executor=lambda row: executed.append(row) or {"ok": True}
    )["reason"] == "pending_command_already_resolved"
    assert len(executed) == 1


def test_fail_closed_durable_failure_and_forbidden_payloads():
    registry = CorePendingCommandRegistry()
    created = _register(registry)
    pending = registry.get_pending(created["pending_id"])
    executed = []
    result = registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"], assertion=_assertion(pending),
        durable_consumer=lambda _: {"ok": False}, executor=lambda row: executed.append(row) or {"ok": True})
    assert result["reason"] == "durable_consumption_failed"
    assert executed == []
    assert registry.get_pending(created["pending_id"])["status"] == "refused"
    assert registry.register_pending_command(
        command="trade", invocation="trade", action_payload={"nested": [{"position_id": "622748453"}]},
        scope="operator.command.execute", workspace_root="D:/NiblitAIOS",
        operator_identity="operator@example.com", operator_node_id="node-1",
    )["reason"] == "protected_position_excluded"
    assert registry.register_pending_command(
        command="approve", invocation="approve", action_payload={"op": "read"},
        scope="niblit.approve", workspace_root="D:/NiblitAIOS",
        operator_identity="operator@example.com", operator_node_id="node-1",
    )["reason"] == "scope_not_eligible_for_remote_operator_approval"


def test_digest_binds_command_invocation_and_payload_and_checks_exact_challenge():
    registry = CorePendingCommandRegistry()
    created = _register(registry)
    pending = registry.get_pending(created["pending_id"])
    assert pending["action_binding"] == {
        "command": "workspace create",
        "invocation": "workspace create alpha",
        "action_payload": {"operation": "workspace.create", "name": "alpha"},
    }
    assert pending["action_digest"] == created["action_digest"]
    assert registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"],
        assertion={**_assertion(pending), "challenge_id": "another-challenge"},
        durable_consumer=lambda _: {"ok": True}, executor=lambda _: {"ok": True},
    )["reason"] == "challenge_id_mismatch"
    assert registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"],
        assertion={**_assertion(pending), "scope": "NIBLIT.APPROVE"},
        durable_consumer=lambda _: {"ok": True}, executor=lambda _: {"ok": True},
    )["reason"] == "scope_mismatch"


def test_protected_position_is_rejected_even_when_embedded_in_free_text():
    registry = CorePendingCommandRegistry()
    result = registry.register_pending_command(
        command="notes", invocation="notes inspect 622748453",
        action_payload={"description": "ordinary-looking text"},
        scope="operator.command.execute", workspace_root="D:/NiblitAIOS",
        operator_identity="operator@example.com", operator_node_id="node-1")
    assert result["reason"] == "protected_position_excluded"
    assert registry.register_pending_command(
        command="approve", invocation="approve",
        action_payload={"operation": "read"}, scope="NIBLIT.APPROVE",
        workspace_root="D:/NiblitAIOS", operator_identity="operator@example.com",
        operator_node_id="node-1")["reason"] == "scope_not_eligible_for_remote_operator_approval"



def test_unbound_pending_command_cannot_be_consumed_with_empty_challenge_assertion():
    registry = CorePendingCommandRegistry()
    created = registry.register_pending_command(
        command="workspace create", invocation="workspace create alpha",
        action_payload={"operation": "workspace.create", "name": "alpha"},
        scope="operator.command.execute", workspace_root="D:/NiblitAIOS",
        operator_identity="operator@example.com", operator_node_id="node-1",
    )
    assert created["ok"]
    executed = []
    result = registry.bind_and_consume_verified_assertion(
        pending_id=created["pending_id"],
        assertion={
            "challenge_id": "", "operator_confirmed": True, "single_use": True,
            "issuer_channel": "core_operator_ui", "action_digest": created["action_digest"],
            "scope": "operator.command.execute", "workspace_root": "D:\\NiblitAIOS",
            "operator_identity": "operator@example.com", "tailscale_node_id": "node-1",
        },
        durable_consumer=lambda _: {"ok": True},
        executor=lambda row: executed.append(row) or {"ok": True},
    )
    assert result["reason"] == "challenge_not_bound"
    assert executed == []
    assert registry.get_pending(created["pending_id"])["status"] == "pending"
