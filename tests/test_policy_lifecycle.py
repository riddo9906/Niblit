"""Policy lifecycle: legal transitions, approval separation and durability."""

from __future__ import annotations

import pytest

from modules import policy_lifecycle as lifecycle


def _store(tmp_path):
    return lifecycle.PolicyStore(tmp_path / "policies.sqlite3")


def _created(store, **overrides):
    arguments = {"policy_id": "portfolio-risk-policy", "owner": "risk-owner",
                 "scope": {"environment": "demo"}, "rules": {"max_position_notional": 10_000},
                 "actor": "risk-owner"}
    arguments.update(overrides)
    return store.create(**arguments)


def test_legal_path_reaches_active(tmp_path):
    store = _store(tmp_path)
    assert _created(store)["status"] == lifecycle.DRAFT
    validated = store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    assert validated["status"] == lifecycle.VALIDATED
    approved = store.transition("portfolio-risk-policy", lifecycle.APPROVED, actor="approver")
    assert approved["approved_by"] == "approver"
    active = store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")
    assert active["status"] == lifecycle.ACTIVE
    assert active["allowed_transitions"] == ["revised", "revoked", "suspended"]


def test_revoked_policy_cannot_become_active(tmp_path):
    store = _store(tmp_path)
    _created(store)
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    store.transition("portfolio-risk-policy", lifecycle.REVOKED, actor="approver")
    with pytest.raises(lifecycle.InvalidPolicyTransition):
        store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="approver")
    assert store.get("portfolio-risk-policy")["status"] == lifecycle.REVOKED
    assert store.get("portfolio-risk-policy")["allowed_transitions"] == []


def test_draft_cannot_skip_validation(tmp_path):
    store = _store(tmp_path)
    _created(store)
    with pytest.raises(lifecycle.InvalidPolicyTransition):
        store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")


def test_owner_cannot_approve_their_own_policy(tmp_path):
    store = _store(tmp_path)
    _created(store)
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="risk-owner")
    with pytest.raises(lifecycle.PolicyValidationError):
        store.transition("portfolio-risk-policy", lifecycle.APPROVED, actor="risk-owner")


def test_revision_requires_re_approval_before_reactivation(tmp_path):
    store = _store(tmp_path)
    _created(store)
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    store.transition("portfolio-risk-policy", lifecycle.APPROVED, actor="approver")
    store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")
    store.transition("portfolio-risk-policy", lifecycle.REVISED, actor="owner",
                     rules={"max_position_notional": 5_000})
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    # Activation is structurally unreachable without APPROVED, which is why a
    # revision cannot silently keep its old approval.
    with pytest.raises(lifecycle.InvalidPolicyTransition):
        store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")
    # Re-approval restores the path.
    store.transition("portfolio-risk-policy", lifecycle.APPROVED, actor="approver")
    assert store.transition("portfolio-risk-policy", lifecycle.ACTIVE,
                            actor="operator")["status"] == lifecycle.ACTIVE


def test_suspended_policy_can_resume(tmp_path):
    store = _store(tmp_path)
    _created(store)
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    store.transition("portfolio-risk-policy", lifecycle.APPROVED, actor="approver")
    store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")
    store.transition("portfolio-risk-policy", lifecycle.SUSPENDED, actor="operator")
    resumed = store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")
    assert resumed["status"] == lifecycle.ACTIVE
    assert [row["to_state"] for row in store.history("portfolio-risk-policy")][-2:] == [
        "suspended", "active"]


def test_revision_bumps_version_and_clears_approval(tmp_path):
    store = _store(tmp_path)
    _created(store)
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    store.transition("portfolio-risk-policy", lifecycle.APPROVED, actor="approver")
    store.transition("portfolio-risk-policy", lifecycle.ACTIVE, actor="operator")
    revised = store.transition("portfolio-risk-policy", lifecycle.REVISED, actor="owner",
                               reason="tighten the limit",
                               rules={"max_position_notional": 5_000})
    assert revised["version"] == "1.0.1"
    assert revised["revision"] == 2
    assert revised["approved_by"] is None
    assert revised["rules"] == {"max_position_notional": 5_000}
    history = store.history("portfolio-risk-policy")
    # The old document is still readable: history is append-only.
    assert history[1]["document"]["rules"] == {"max_position_notional": 10_000}
    assert [row["to_state"] for row in history] == [
        "draft", "validated", "approved", "active", "revised"]


def test_policy_survives_store_restart(tmp_path):
    path = tmp_path / "policies.sqlite3"
    store = lifecycle.PolicyStore(path)
    _created(store)
    store.transition("portfolio-risk-policy", lifecycle.VALIDATED, actor="validator")
    reopened = lifecycle.PolicyStore(path)
    restored = reopened.get("portfolio-risk-policy")
    assert restored["status"] == lifecycle.VALIDATED
    assert len(reopened.history("portfolio-risk-policy")) == 2


def test_duplicate_policy_id_is_refused(tmp_path):
    store = _store(tmp_path)
    _created(store)
    with pytest.raises(lifecycle.PolicyConflict):
        _created(store)


def test_empty_rules_are_refused(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(lifecycle.PolicyValidationError):
        _created(store, rules={})


def test_unknown_policy_is_reported(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(lifecycle.PolicyNotFound):
        store.get("does-not-exist")
