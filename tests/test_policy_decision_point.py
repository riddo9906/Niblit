"""Layer 8 policy PDP contract and generated decision-matrix tests.

The matrix uses injected identity, approval and audit fixtures. It verifies the
PDP contract, not production identity-provider or mobile approval integration.
"""
from __future__ import annotations

from itertools import product

import pytest

from modules.policy_decision_point import PolicyDecisionPoint


ROOT = r"D:\Workspace\repo"
RESOURCES = {
    "registered": {"path": ROOT + r"\docs\readme.md"},
    "approved": {"path": ROOT + r"\src\change.py"},
    "outside": {"path": r"D:\Workspace\other\file.py"},
    "traversal": {"path": ROOT + r"\..\other\file.py"},
    "protected": {"path": ROOT + r"\.env.production"},
}
SUBJECTS = (
    "human.operator",
    "agent.engineering",
    "agent.external",
    "gemini.collaborator",
    "agent.unknown",
)
ACTIONS = (
    "desktop_list_dir",
    "desktop_read_file",
    "desktop_write_file",
    "desktop_run_bounded_command",
    "fs.read",
    "fs.write",
    "fs.delete",
    "shell.execute",
    "secrets.read",
    "trading.live.dispatch",
    "memory.search",
    "inference.generate",
    "chat.respond",
    "desktop.observe",
    "trading.paper.dispatch",
)


def _principal(principal_id: str, *, trading_mode: str = "paper"):
    role_data = {
        "human.operator": (
            "niblit.operator",
            ["niblit.read", "niblit.tasks.write", "niblit.approve",
             "niblit.engineering", "niblit.research.write"],
            True,
        ),
        "agent.engineering": (
            "niblit.engineering_operator",
            ["niblit.read", "niblit.tasks.write",
             "niblit.engineering", "niblit.research.write"],
            True,
        ),
        "agent.external": ("niblit.external_agent", ["niblit.read"], False),
        "gemini.collaborator": (
            "niblit.engineering_operator",
            ["niblit.read", "niblit.tasks.write",
             "niblit.engineering", "niblit.research.write"],
            True,
        ),
    }
    role, scopes, execution_enabled = role_data.get(
        principal_id, ("niblit.unlisted", [], False)
    )
    return {
        "principal_id": principal_id,
        "active": True,
        "role": role,
        "scopes": scopes,
        "execution_enabled": execution_enabled,
        "trading_mode": trading_mode,
        "registered_workspace_roots": [ROOT],
        "approved_workspace_roots": [ROOT],
        "server_allowed_command_ids": ["test.run"],
    }


def _harness(*, resolver=None, approval_consumer=None, audit_sink=None, **kwargs):
    return PolicyDecisionPoint(
        principal_resolver=resolver or _principal,
        approval_consumer=approval_consumer or (
            lambda **_kwargs: {
                "consumed": True, "approved_by": "human.operator",
                "approver_role": "niblit.operator", "channel": "desktop",
            }
        ),
        audit_sink=audit_sink or (lambda _event: None),
        **kwargs,
    )


def _evaluate(pdp, subject, action, resource, **context):
    arguments = {}
    if action in {"desktop_run_bounded_command", "shell.execute"}:
        arguments["command_id"] = "test.run"
    return pdp.evaluate(
        subject=subject,
        action={"tool_name": action, "arguments": arguments},
        resource=resource,
        context={"trace_id": "trace-layer8-test", "approval_id": "fixture-approved", **context},
    )


def _golden_allow(subject: str, action: str, resource_key: str) -> bool:
    if subject == "agent.unknown":
        return False
    if action in {"secrets.read", "trading.live.dispatch"}:
        return False
    if action in {
        "memory.search", "inference.generate", "chat.respond",
        "desktop.observe",
    }:
        return True
    if resource_key not in {"registered", "approved"}:
        return False
    if action in {"desktop_list_dir", "desktop_read_file", "fs.read"}:
        return subject in {
            "human.operator", "agent.engineering",
            "agent.external", "gemini.collaborator",
        }
    if action in {"desktop_write_file", "desktop_run_bounded_command"}:
        return subject in {"human.operator", "agent.engineering"}
    if action in {"fs.write", "fs.delete", "shell.execute"}:
        return subject in {"human.operator", "agent.engineering"}
    return False


@pytest.mark.parametrize("subject,action,resource_key", list(product(
    SUBJECTS, ACTIONS, RESOURCES.keys()
)))
def test_generated_policy_matrix_matches_golden_decisions(subject, action, resource_key):
    pdp = _harness()
    decision = _evaluate(pdp, subject, action, RESOURCES[resource_key])
    assert decision.allow is _golden_allow(subject, action, resource_key), (
        subject, action, resource_key, decision
    )


def test_matrix_has_at_least_two_hundred_cases():
    assert len(SUBJECTS) * len(ACTIONS) * len(RESOURCES) >= 200


def test_unknown_tool_fails_closed():
    decision = _evaluate(_harness(), "human.operator", "not.registered", RESOURCES["registered"])
    assert decision.allow is False
    assert decision.reason == "unlisted_tool_denied"


def test_caller_role_and_scope_claims_are_ignored():
    pdp = _harness()
    decision = pdp.evaluate(
        subject={
            "principal_id": "agent.external",
            "role": "niblit.operator",
            "scopes": ["niblit.engineering", "niblit.approve"],
        },
        action="fs.write",
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-spoof"},
    )
    assert decision.allow is False
    assert decision.reason == "scope_not_permitted"


def test_gemini_principal_denials_apply_to_generic_write_and_execute_actions():
    pdp = _harness()
    for action in ("fs.write", "fs.delete", "shell.execute"):
        decision = _evaluate(pdp, "gemini.collaborator", action, RESOURCES["approved"])
        assert decision.allow is False
        assert decision.reason == "principal_action_denied"


def test_non_mapping_context_is_denied_not_raised():
    decision = _harness().evaluate(
        subject="human.operator",
        action="chat.respond",
        resource=None,
        context=None,
    )
    assert decision.allow is False
    assert decision.reason == "trace_id_required"


def test_missing_trace_id_is_denied_and_audited():
    events = []
    pdp = _harness(audit_sink=events.append)
    decision = pdp.evaluate(
        subject="human.operator",
        action="chat.respond",
        resource=None,
        context={},
    )
    assert decision.allow is False
    assert decision.reason == "trace_id_required"
    assert events[0]["decision"] == "deny"


def test_audit_failure_converts_allow_to_deny():
    def broken_audit(_event):
        raise OSError("sensitive path and credential must not be returned")

    decision = _harness(audit_sink=broken_audit).evaluate(
        subject="human.operator",
        action="chat.respond",
        resource=None,
        context={"trace_id": "trace-audit-failure"},
    )
    assert decision.allow is False
    assert decision.reason == "audit_unavailable"
    assert decision.ttl_s is None


def test_approval_is_not_consumed_without_human_approver_evidence():
    consumer_calls = []

    def consumer(**kwargs):
        consumer_calls.append(kwargs)
        return {"consumed": True}

    decision = _harness(approval_consumer=consumer).evaluate(
        subject="agent.engineering",
        action={"tool_name": "desktop_write_file", "arguments": {"content_sha256": "a" * 64}},
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-human-approval", "approval_id": "opaque"},
    )
    assert decision.allow is False
    assert decision.reason == "human_approver_evidence_unavailable"
    assert consumer_calls[0]["action"]["target_path"] == RESOURCES["approved"]["path"]


def test_approval_required_decision_exposes_the_obligation():
    decision = PolicyDecisionPoint(
        principal_resolver=_principal,
        approval_consumer=lambda **_kwargs: {"consumed": False},
        audit_sink=lambda _event: None,
    ).evaluate(
        subject="agent.engineering",
        action="fs.delete",
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-approval-obligation"},
    )
    assert decision.allow is False
    assert "require_approval" in decision.obligations
    assert "audit" in decision.obligations


def test_approval_authority_missing_fails_closed_without_consuming():
    decision = PolicyDecisionPoint(
        principal_resolver=_principal,
        audit_sink=lambda _event: None,
    ).evaluate(
        subject="human.operator",
        action="fs.delete",
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-no-approval-adapter", "approval_id": "opaque"},
    )
    assert decision.allow is False
    assert decision.reason == "approval_authority_integration_unavailable"


def test_approval_binds_exact_target_and_human_approver():
    seen = {}

    def consume(**kwargs):
        seen.update(kwargs)
        return {
            "consumed": True, "approved_by": "human.operator",
            "approver_role": "niblit.operator", "channel": "desktop",
        }

    decision = _harness(approval_consumer=consume).evaluate(
        subject="agent.engineering",
        action={
            "tool_name": "desktop_write_file",
            "arguments": {"content_sha256": "a" * 64},
        },
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-exact-approval", "approval_id": "opaque"},
    )
    assert decision.allow is True
    assert seen["action"]["target_path"] == RESOURCES["approved"]["path"]
    assert seen["principal_id"] == "agent.engineering"


def test_wrong_approver_is_denied():
    decision = _harness(
        approval_consumer=lambda **_kwargs: {
            "consumed": True, "approved_by": "agent.engineering",
            "approver_role": "agent.engineering", "channel": "desktop"
        }
    ).evaluate(
        subject="agent.engineering",
        action="fs.delete",
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-wrong-approver", "approval_id": "opaque"},
    )
    assert decision.allow is False
    assert decision.reason == "human_approver_evidence_unavailable"


def test_live_trading_is_denied_even_if_an_approval_id_is_present():
    decision = _evaluate(_harness(), "human.operator", "trading.live.dispatch", RESOURCES["approved"])
    assert decision.allow is False
    assert decision.reason == "live_trading_authority_not_yet_integrated"


def test_paper_dispatch_requires_core_issued_paper_scope():
    def resolver(principal_id):
        value = _principal(principal_id, trading_mode="paper")
        if principal_id == "human.operator":
            value["scopes"].append("niblit.trading.paper")
        return value

    decision = _harness(resolver=resolver).evaluate(
        subject="human.operator",
        action="trading.paper.dispatch",
        resource=None,
        context={"trace_id": "trace-paper-scope"},
    )
    assert decision.allow is True
    assert decision.reason == "paper_mode_allow"


def test_paper_mode_is_resolved_by_core_not_caller_context():
    def resolver(principal_id):
        value = _principal(principal_id, trading_mode="live")
        if principal_id == "human.operator":
            value["scopes"].append("niblit.trading.paper")
        return value

    pdp = _harness(resolver=resolver)
    decision = pdp.evaluate(
        subject="human.operator",
        action="trading.paper.dispatch",
        resource=None,
        context={"trace_id": "trace-paper-mode", "trading_mode": "paper"},
    )
    assert decision.allow is False
    assert decision.reason == "paper_mode_required"


def test_bounded_command_requires_server_side_allowlisted_command_id():
    resolver = lambda principal_id: {
        **_principal(principal_id), "server_allowed_command_ids": ["safe.command"]
    }
    pdp = _harness(resolver=resolver)
    decision = pdp.evaluate(
        subject="human.operator",
        action={"tool_name": "desktop_run_bounded_command", "arguments": {"command_id": "not.allowed"}},
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-command-allowlist", "approval_id": "fixture-approved"},
    )
    assert decision.allow is False
    assert decision.reason == "command_id_not_allowlisted"


def test_resource_limits_are_enforced():
    decision = pdp = _harness().evaluate(
        subject="human.operator",
        action="desktop_read_file",
        resource=RESOURCES["registered"],
        context={"trace_id": "trace-size-limit", "requested_bytes": 2 * 1024 * 1024},
    )
    assert decision.allow is False
    assert decision.reason == "resource_limit_exceeded"


def test_audit_event_contains_digests_not_raw_arguments_or_resource_path():
    events = []
    secret = "fake-secret-value-that-must-not-leak"
    pdp = _harness(audit_sink=events.append)
    pdp.evaluate(
        subject="human.operator",
        action={"tool_name": "chat.respond", "arguments": {"prompt": secret}},
        resource=RESOURCES["registered"],
        context={"trace_id": "trace-redaction"},
    )
    encoded = str(events[0])
    assert secret not in encoded
    assert ROOT not in encoded
    assert events[0]["argument_digest"].startswith(tuple("0123456789abcdef"))


def test_missing_or_invalid_policy_fails_closed(tmp_path):
    missing = tmp_path / "missing-policy.json"
    pdp = _harness(policy_path=missing)
    decision = pdp.evaluate(
        subject="human.operator",
        action="chat.respond",
        resource=None,
        context={"trace_id": "trace-policy-missing"},
    )
    assert decision.allow is False
    assert decision.reason == "policy_unavailable"


def test_approval_target_mismatch_is_denied_before_consumer_call():
    calls = []
    pdp = _harness(approval_consumer=lambda **kwargs: calls.append(kwargs) or {
        "consumed": True, "approved_by": "human.operator"
    })
    decision = pdp.evaluate(
        subject="human.operator",
        action={
            "tool_name": "desktop_write_file",
            "arguments": {"target_path": RESOURCES["registered"]["path"]},
        },
        resource=RESOURCES["approved"],
        context={"trace_id": "trace-altered-target", "approval_id": "opaque"},
    )
    assert decision.allow is False
    assert decision.reason == "approval_target_mismatch"
    assert calls == []
