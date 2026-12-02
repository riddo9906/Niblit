"""Tests for the abstain-only market reasoning proposal advisor."""

import pytest

from modules.market_reasoning_proposal import CONTRACT, apply, validate
from modules.strategy_manager import assess_with_context

NOW = 1_800_000_000.0


def proposal(**overrides):
    base = {
        'contract': CONTRACT,
        'proposal_id': 'proposal-1',
        'model_id': 'qwen2.5-coder-3b',
        'input_evidence_ids': [],
        'proposed_side': 'buy',
        'confidence': 0.6,
        'rationale': 'Range breakout with declining volatility.',
        'created_at': NOW - 1,
        'expires_at': NOW + 60,
        'producer': 'tests',
        'abstained': False,
    }
    base.update(overrides)
    return base


def decision(**overrides):
    base = {
        'side': 'buy',
        'signal': 'BUY',
        'strategy': 'trend_v1',
        'observation_id': 'obs-1',
        'candidates': [],
        'selection_reason': 'Only this strategy currently meets its entry conditions.',
    }
    base.update(overrides)
    return base


def candles(count=60, step=1.0):
    rows = []
    price = 100.0
    for index in range(count):
        price += step
        rows.append({
            'timestamp': 1_700_000_000 + index * 300,
            'open': price - 0.5,
            'high': price + 1.0,
            'low': price - 1.5,
            'close': price,
        })
    return rows


def test_absent_proposal_returns_same_object():
    given = decision()
    assert apply(given, None) is given


def test_valid_proposal_grants_no_authority():
    result = apply(decision(), proposal(), now=NOW)
    assert result['side'] == 'buy'
    assert result['reasoning_proposal']['applied'] == 'none'
    assert result['reasoning_proposal']['policy'] == 'advisor_abstain_only'


def test_expired_proposal_forces_abstention():
    result = apply(decision(), proposal(created_at=NOW - 120, expires_at=NOW - 1), now=NOW)
    assert result['side'] == 'wait'
    assert result['abstain_reason'] == 'advisor_proposal_expired'
    assert result['reasoning_proposal']['applied'] == 'abstain'


def test_evidence_mismatch_forces_abstention():
    result = apply(decision(), proposal(input_evidence_ids=['other-obs']), now=NOW)
    assert result['side'] == 'wait'
    assert result['abstain_reason'] == 'advisor_evidence_mismatch'


def test_cited_evidence_matches():
    result = apply(decision(), proposal(input_evidence_ids=['obs-1']), now=NOW)
    assert result['side'] == 'buy'


def test_contradiction_forces_abstention():
    result = apply(decision(), proposal(proposed_side='sell'), now=NOW)
    assert result['side'] == 'wait'
    assert result['abstain_reason'] == 'advisor_contradiction'


def test_proposal_cannot_upgrade_a_wait_decision():
    given = decision(side='wait', signal='HOLD')
    result = apply(given, proposal(proposed_side='buy'), now=NOW)
    assert result['side'] == 'wait'
    assert result['reasoning_proposal']['applied'] == 'abstain'


def test_producer_failure_is_abstention_not_silence():
    result = apply(decision(), {'proposal_id': 'broken'}, now=NOW)
    assert result['side'] == 'wait'
    assert result['abstain_reason'] == 'advisor_incomplete_proposal'


def test_contract_mismatch_is_refused():
    result = apply(decision(), proposal(contract='niblit.market-reasoning-proposal/2'), now=NOW)
    assert result['abstain_reason'] == 'advisor_contract_mismatch'


def test_validate_rejects_unsorted_window():
    verdict = validate(proposal(created_at=NOW, expires_at=NOW), now=NOW)
    assert verdict['valid'] is False


def test_deterministic_path_is_unchanged_without_producer():
    rows = candles()
    baseline = assess_with_context(rows)
    explicit_none = assess_with_context(rows, None, None)
    assert baseline == explicit_none
    assert 'reasoning_proposal' not in baseline


def test_assess_observation_accepts_an_advisor_without_new_authority():
    rows = candles()
    comparison = assess_with_context(rows, reasoning_proposal=proposal(proposed_side='wait'))
    assert comparison['side'] == 'wait'
    assert comparison['reasoning_proposal']['policy'] == 'advisor_abstain_only'


@pytest.mark.parametrize('reason', ['advisor_abstained', 'advisor_invalid_proposal'])
def test_invalid_proposals_abstain(reason):
    bad = proposal(proposed_side='hold') if reason == 'advisor_abstained' else 'not-a-dict'
    result = apply(decision(), bad, now=NOW)
    assert result['side'] == 'wait'
    assert result['abstain_reason'] == reason
