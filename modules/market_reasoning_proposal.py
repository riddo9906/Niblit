"""Advisor-only consumer for model reasoning proposals.

Contract: ``niblit.market-reasoning-proposal/1``.

A proposal is evidence about the market, never an execution grant. This module
can only narrow the deterministic decision: an eligible rule set may be
downgraded to ABSTAIN. It can never create a signal, change size, set a stop,
or reach risk authorisation or the execution gateway.

Absence of a proposal leaves the deterministic decision byte-identical, and the
decision object is returned unchanged rather than copied.

A configured producer that fails is not "no advice": it is a refusal, so
``abstain()`` withdraws the decision and records why. :func:`abstain` never
invents a proposal document; it records the transport failure itself.
"""
import copy
import math
import re
import time

CONTRACT = 'niblit.market-reasoning-proposal/1'
SIDES = ('buy', 'sell')
REQUIRED = ('proposal_id', 'model_id', 'proposed_side', 'confidence',
            'rationale', 'created_at', 'expires_at', 'producer',
            'input_evidence_ids', 'abstained')
#: Only producer-owned codes may reach the decision record, so a model response
#: can never write free-form text into an audit trail.
REASON_PATTERN = re.compile(r'^advisor_[a-z_]{1,64}$')


def _finite(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and math.isfinite(value))


def validate(proposal, *, now=None):
    """Check shape, provenance window and abstention state of a proposal."""
    if not isinstance(proposal, dict):
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    if proposal.get('contract') not in (None, CONTRACT):
        return {'valid': False, 'reason': 'advisor_contract_mismatch'}
    missing = [key for key in REQUIRED if key not in proposal]
    if missing:
        return {'valid': False, 'reason': 'advisor_incomplete_proposal',
                'missing': missing}
    if not isinstance(proposal['proposal_id'], str) or not proposal['proposal_id'].strip():
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    if not isinstance(proposal['model_id'], str) or not proposal['model_id'].strip():
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    if not _finite(proposal['created_at']) or not _finite(proposal['expires_at']):
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    if proposal['expires_at'] <= proposal['created_at']:
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    clock = time.time() if now is None else now
    if not _finite(clock):
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    if clock >= proposal['expires_at']:
        return {'valid': False, 'reason': 'advisor_proposal_expired'}
    if proposal.get('abstained') is True:
        # The producer states its own cause; anything outside the advisor
        # namespace is replaced with the generic code.
        claimed = proposal.get('abstain_reason')
        reason = (claimed if isinstance(claimed, str) and REASON_PATTERN.match(claimed)
                  else 'advisor_abstained')
        return {'valid': False, 'reason': reason}
    if proposal['proposed_side'] not in SIDES:
        return {'valid': False, 'reason': 'advisor_abstained'}
    if not _finite(proposal['confidence']) or not 0.0 <= proposal['confidence'] <= 1.0:
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    ids = proposal['input_evidence_ids']
    if not isinstance(ids, (list, tuple)) or not all(isinstance(i, str) for i in ids):
        return {'valid': False, 'reason': 'advisor_invalid_proposal'}
    return {'valid': True, 'reason': 'advisor_proposal_valid'}


def known_evidence_ids(decision):
    """Evidence identifiers a proposal may legitimately cite."""
    ids = set()
    if not isinstance(decision, dict):
        return ids
    for key in ('observation_id', 'decision_trace_id', 'evidence_id'):
        value = decision.get(key)
        if isinstance(value, str) and value:
            ids.add(value)
    thesis = decision.get('market_thesis')
    if isinstance(thesis, dict):
        for key in ('evidence_id', 'thesis_id'):
            value = thesis.get(key)
            if isinstance(value, str) and value:
                ids.add(value)
    for candidate in decision.get('candidates') or ():
        if isinstance(candidate, dict):
            value = candidate.get('snapshot_id')
            if isinstance(value, str) and value:
                ids.add(value)
    # Quantitative evidence produced by the Lean computation service, so a
    # proposal may cite the features and signals it was shown.
    quantitative = decision.get('quantitative_analysis')
    if isinstance(quantitative, dict):
        for value in quantitative.get('evidence_ids') or ():
            if isinstance(value, str) and value:
                ids.add(value)
    value = decision.get('quantitative_evidence_id')
    if isinstance(value, str) and value:
        ids.add(value)
    return ids


def abstain(decision, reason, *, detail=''):
    """Withdraw an eligible decision because the advisory edge failed.

    Used when a configured producer could not deliver a usable proposal. It
    records the transport-level failure and does not fabricate a proposal.
    """
    if not isinstance(decision, dict):
        return decision
    if not isinstance(reason, str) or not REASON_PATTERN.match(reason):
        reason = 'advisor_producer_unavailable'
    result = copy.deepcopy(decision)
    result['side'] = 'wait'
    if 'signal' in result:
        result['signal'] = 'ABSTAIN'
    result['abstain_reason'] = reason
    result['selection_reason'] = (
        'Model reasoning proposal unavailable: '
        + reason.replace('advisor_', '').replace('_', ' ')
        + (f' ({detail}).' if detail else '.')
        + ' The deterministic rules are not executed without their advisory check.')
    result['reasoning_proposal'] = {
        'proposal_id': None,
        'model_id': None,
        'applied': 'abstain',
        'policy': 'advisor_abstain_only',
        'reason': reason}
    return result


def provenance(proposal):
    """The model-runtime provenance a decision must retain.

    Without these fields a decision records *that* a model agreed but not
    *which* runtime, weights or prompt produced the agreement, so the record
    cannot be reconstructed. Only non-secret identifiers and digests are kept.
    """
    if not isinstance(proposal, dict):
        return {}
    keys = ('contract', 'validation_id', 'status', 'abstained', 'abstain_reason',
            'rationale', 'created_at', 'expires_at', 'prompt_sha256',
            'response_sha256', 'weights_sha256', 'input_evidence_ids',
            'correlation_id', 'producer')
    return {key: proposal[key] for key in keys if key in proposal}


def apply(decision, proposal, *, now=None):
    """Return the decision, downgraded to ABSTAIN only where warranted.

    ``proposal is None`` returns the same object: the deterministic path is
    untouched when no producer is wired.
    """
    if proposal is None:
        return decision
    if not isinstance(decision, dict):
        return decision
    verdict = validate(proposal, now=now)
    if verdict['valid']:
        supplied = set(proposal['input_evidence_ids'])
        known = known_evidence_ids(decision)
        if supplied and known and not (supplied & known):
            verdict = {'valid': False, 'reason': 'advisor_evidence_mismatch'}
    side = decision.get('side')
    if verdict['valid'] and proposal['proposed_side'] != side:
        # Includes a WAIT decision: proposing a trade never creates one.
        verdict = {'valid': False, 'reason': 'advisor_contradiction'}
    if verdict['valid']:
        # Agreement carries no authority: the deterministic selection stands.
        result = copy.deepcopy(decision)
        result['reasoning_proposal'] = {
            'proposal_id': proposal['proposal_id'],
            'model_id': proposal['model_id'],
            'proposed_side': proposal['proposed_side'],
            'confidence': proposal['confidence'],
            'applied': 'none',
            'policy': 'advisor_abstain_only',
            'reason': 'Proposal agrees with the deterministic selection; no authority granted.',
            **provenance(proposal)}
        return result
    result = copy.deepcopy(decision)
    result['side'] = 'wait'
    if 'signal' in result:
        result['signal'] = 'ABSTAIN'
    result['abstain_reason'] = verdict['reason']
    result['selection_reason'] = ('Model reasoning proposal withheld execution: '
                                  + verdict['reason'].replace('advisor_', '')
                                  + '; no rule may be upgraded by a proposal.')
    result['reasoning_proposal'] = {
        'proposal_id': proposal.get('proposal_id') if isinstance(proposal, dict) else None,
        'model_id': proposal.get('model_id') if isinstance(proposal, dict) else None,
        'applied': 'abstain',
        'policy': 'advisor_abstain_only',
        'reason': verdict['reason'],
        **provenance(proposal)}
    return result
