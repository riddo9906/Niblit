"""Core producer for the model reasoning advisory edge.

Core owns the decision and its evidence; Cloud owns the model. This module is
the only place the two meet, and it keeps the direction of authority explicit:
the request carries Core's own deterministic decision plus the ids of the
evidence behind it, and the response is evidence that may only withdraw that
decision.

Failure policy is fail-closed *for the advisory edge*: once an endpoint is
configured, an unreachable, unauthenticated, slow, off-contract or mismatched
response abstains the decision instead of silently reverting to "no advice".
When no endpoint is configured nothing is sent and the decision object is
returned unchanged, so the deterministic path is byte-identical to the system
before this integration existed.

Transport details that matter here:

* explicit connect/read timeouts, never an unbounded model call;
* a correlation id on every request, echoed into the decision record;
* the response is validated against the shared JSON Schema before it is read;
* the response must cite the ``decision_id`` that was asked about, so a stale
  or replayed document cannot be attached to a different decision;
* the bearer token is read from the environment and never logged.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

CONTRACT = 'niblit.market-reasoning-proposal/1'
PRODUCER = 'niblit.core.market_reasoning_producer/1'
ENDPOINT_ENV = 'NIBLIT_REASONING_ADVISOR_URL'
TOKEN_ENV = 'NIBLIT_TRADING_SERVICE_TOKEN'
TIMEOUT_ENV = 'NIBLIT_REASONING_ADVISOR_TIMEOUT'
DEFAULT_CONNECT_TIMEOUT = 2.0
DEFAULT_READ_TIMEOUT = 8.0
SCHEMA_PATH = Path(__file__).resolve().parents[1] / 'contracts' / 'market_reasoning_proposal.schema.json'

STATUS_DISABLED = 'disabled'
STATUS_OK = 'ok'
STATUS_UNAVAILABLE = 'unavailable'
STATUS_INVALID = 'invalid_response'
STATUS_INFERENCE_ERROR = 'inference_error'
STATUS_REJECTED = 'rejected'

_PROBLEM_JSON = 'application/problem+json'

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ProducerResult:
    """Outcome of one advisory request, including its own provenance."""

    status: str
    reason: str
    correlation_id: str = ''
    proposal: dict[str, Any] | None = None
    latency_ms: float = 0.0
    http_status: int = 0
    body_sha256: str = ''
    endpoint_host: str = ''
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return self.status != STATUS_DISABLED

    def trace(self) -> dict[str, Any]:
        """Non-secret producer record for the decision evidence trail."""
        return {
            'schema': 'niblit.reasoning-producer-trace/1',
            'producer': PRODUCER,
            'contract': CONTRACT,
            'status': self.status,
            'reason': self.reason,
            'correlation_id': self.correlation_id,
            'latency_ms': round(self.latency_ms, 2),
            'http_status': self.http_status,
            'body_sha256': self.body_sha256,
            'endpoint_host': self.endpoint_host,
            **({'problem': self.detail} if self.detail else {}),
        }


@lru_cache(maxsize=1)
def _validator():
    from jsonschema import Draft202012Validator

    with open(SCHEMA_PATH, encoding='utf-8') as handle:
        schema = json.load(handle)
    if schema.get('properties', {}).get('contract', {}).get('const') != CONTRACT:
        raise RuntimeError('contract schema id disagrees with the producer constant')
    return Draft202012Validator(schema)


def contract_violations(document: Any) -> list[str]:
    """Contract check on the Core side, using the shared schema."""
    violations = []
    for error in sorted(_validator().iter_errors(document), key=lambda e: list(e.path)):
        location = '$' + ''.join(f"[{part!r}]" for part in error.absolute_path)
        violations.append(f'{location}: {error.message}')
    return violations


def endpoint() -> str:
    return (os.environ.get(ENDPOINT_ENV) or '').strip().rstrip('/')


def enabled() -> bool:
    return bool(endpoint())


def _timeout() -> tuple[float, float]:
    raw = (os.environ.get(TIMEOUT_ENV) or '').strip()
    try:
        read = float(raw) if raw else DEFAULT_READ_TIMEOUT
    except ValueError:
        read = DEFAULT_READ_TIMEOUT
    return DEFAULT_CONNECT_TIMEOUT, max(1.0, min(read, 60.0))


def _host(url: str) -> str:
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        return f'{parts.scheme}://{parts.hostname}' + (f':{parts.port}' if parts.port else '')
    except (ValueError, AttributeError):
        return ''


def _evidence_ids(decision: dict[str, Any]) -> list[str]:
    from modules.market_reasoning_proposal import known_evidence_ids

    ordered = sorted(known_evidence_ids(decision))
    return ordered[:64]


def _bars(candles: Any, limit: int = 60) -> list[dict[str, float]]:
    rows: list[dict[str, float]] = []
    if not isinstance(candles, (list, tuple)):
        return rows
    for candle in list(candles)[-limit:]:
        if not isinstance(candle, dict):
            continue
        try:
            row = {
                'timestamp': float(candle['timestamp']),
                'open': float(candle['open']),
                'high': float(candle['high']),
                'low': float(candle['low']),
                'close': float(candle['close']),
            }
        except (KeyError, TypeError, ValueError):
            continue
        if min(row['open'], row['high'], row['low'], row['close']) <= 0:
            continue
        volume = candle.get('volume')
        if isinstance(volume, (int, float)) and not isinstance(volume, bool) and volume >= 0:
            row['volume'] = float(volume)
        rows.append(row)
    return rows


def _trend(context: Any, frame: str, default: str = 'neutral') -> str:
    if not isinstance(context, dict):
        return default
    for candidate in (frame, 'H1', 'M15', 'M5'):
        summary = context.get(candidate)
        if isinstance(summary, dict) and isinstance(summary.get('trend'), str):
            return summary['trend'][:40]
    return default


def build_request(
    decision: dict[str, Any],
    *,
    symbol: str,
    adapter: str,
    account: str,
    environment: str,
    candles: Any = None,
    market_context: Any = None,
    decision_id: str = '',
    correlation_id: str = '',
) -> dict[str, Any] | None:
    """Build the request document, or ``None`` when there is nothing to ask."""
    if not isinstance(decision, dict):
        return None
    side = decision.get('side')
    if side not in ('buy', 'sell'):
        # The advisor is asked only about an eligible deterministic selection:
        # it must never be invited to invent a direction.
        return None
    regime_evidence = decision.get('regime_evidence')
    regime = decision.get('regime')
    if not isinstance(regime, str) and isinstance(regime_evidence, dict):
        regime = regime_evidence.get('regime')
    thesis = decision.get('market_thesis')
    if not decision_id:
        decision_id = str(decision.get('decision_trace_id') or '')
    if not decision_id:
        # A deterministic identity, so the same assessment asks the same
        # question and a replayed response can be matched to it.
        material = json.dumps(
            {'ids': _evidence_ids(decision), 'bar': decision.get('bar'),
             'side': side, 'symbol': symbol},
            sort_keys=True, default=str)
        decision_id = hashlib.sha256(material.encode()).hexdigest()[:32]
    return {
        'contract': CONTRACT,
        'decision_id': decision_id,
        'correlation_id': correlation_id or uuid.uuid4().hex,
        # The identity of the validation record that authorised this decision,
        # if one exists. Nothing is invented here: the advisory stage carries
        # an explicit empty string when there is no validation, and Cloud must
        # echo exactly this value back (checked below).
        'validation_id': _originating_validation_id(decision),
        'symbol': symbol,
        'side': side,
        'confidence': float(decision.get('confidence') or 0.5)
        if isinstance(decision.get('confidence'), (int, float)) else 0.5,
        'rationale': str(decision.get('selection_reason', ''))[:1000],
        'input_evidence_ids': _evidence_ids(decision),
        'market': {
            'symbol': symbol,
            'timeframe': '5m',
            'candles': _bars(candles),
            'regime': (regime if isinstance(regime, str) and regime else 'unknown')[:40],
            'trend': _trend(market_context, 'M15'),
            'momentum': _trend(market_context, 'M5'),
            'volatility': (
                str(decision.get('volatility'))[:40]
                if isinstance(decision.get('volatility'), str) else 'unknown'
            ),
            'confidence': 0.5,
            'thesis': (json.dumps(thesis, sort_keys=True, default=str)[:1000]
                       if isinstance(thesis, dict) else f'{adapter}:{account}:{environment}'),
        },
    }


def _originating_validation_id(decision: Any) -> str:
    """The validation identity behind a decision, or an explicit empty string.

    ADR 2026-11-28 decision 5 requires the originating validation identity to
    be preserved end to end. Core therefore reports the identity it actually
    has and never substitutes a fresh random id.
    """
    if not isinstance(decision, dict):
        return ''
    for key in ('validation_id', 'gguf_validation_id', 'source_validation_id'):
        value = decision.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:128]
    return ''


def _headers(correlation: str, token: str) -> dict[str, str]:
    """Outbound headers, including W3C trace context when Core is tracing."""
    headers = {
        'Authorization': f'Bearer {token}',
        'X-Request-Id': correlation,
        'Accept': 'application/json, application/problem+json',
    }
    try:
        from modules import telemetry

        telemetry.inject(headers)
    except Exception:
        pass
    return headers


def _problem_detail(response: Any) -> dict[str, Any]:
    try:
        body = response.json()
    except (ValueError, TypeError):
        return {}
    if isinstance(body, dict) and body.get('type', '').startswith('https://niblit.local/problems/'):
        return {'code': body.get('code', ''), 'detail': str(body.get('detail', ''))[:200]}
    return {}


def consult(
    decision: dict[str, Any],
    *,
    symbol: str,
    adapter: str = '',
    account: str = '',
    environment: str = '',
    candles: Any = None,
    market_context: Any = None,
    clock: float | None = None,
) -> ProducerResult:
    """Ask Cloud for a reasoning proposal. Never raises."""
    url = endpoint()
    if not url:
        return ProducerResult(STATUS_DISABLED, 'advisor_not_configured')
    request = build_request(
        decision, symbol=symbol, adapter=adapter, account=account,
        environment=environment, candles=candles, market_context=market_context,
    )
    if request is None:
        return ProducerResult(STATUS_DISABLED, 'advisor_no_eligible_decision')
    token = (os.environ.get(TOKEN_ENV) or '').strip()
    started = time.perf_counter()
    correlation = request['correlation_id']
    host = _host(url)
    if not token:
        return ProducerResult(
            STATUS_UNAVAILABLE, 'advisor_auth_unconfigured', correlation,
            endpoint_host=host,
        )
    import httpx

    try:
        with httpx.Client(
            timeout=_timeout(), trust_env=False, follow_redirects=False
        ) as client:
            response = client.post(
                url + '/trading/reasoning/proposal',
                json=request,
                headers=_headers(correlation, token),
            )
    except httpx.TimeoutException:
        return ProducerResult(
            STATUS_UNAVAILABLE, 'advisor_producer_timeout', correlation,
            latency_ms=(time.perf_counter() - started) * 1000, endpoint_host=host,
        )
    except (httpx.HTTPError, OSError) as exc:
        logger.warning('Reasoning producer transport failure: %s', type(exc).__name__)
        return ProducerResult(
            STATUS_UNAVAILABLE, 'advisor_producer_unavailable', correlation,
            latency_ms=(time.perf_counter() - started) * 1000, endpoint_host=host,
        )

    latency = (time.perf_counter() - started) * 1000
    body = response.content or b''
    digest = hashlib.sha256(body).hexdigest() if body else ''
    if response.status_code != 200:
        if response.status_code in (401, 403):
            reason, status = 'advisor_auth_rejected', STATUS_UNAVAILABLE
        elif response.status_code == 422:
            reason, status = 'advisor_request_rejected', STATUS_INVALID
        elif response.status_code >= 500:
            reason, status = 'advisor_producer_unavailable', STATUS_UNAVAILABLE
        else:
            reason, status = 'advisor_response_invalid', STATUS_INVALID
        logger.warning('Reasoning producer refusal: http=%s reason=%s',
                       response.status_code, reason)
        return ProducerResult(
            status, reason, correlation, latency_ms=latency,
            http_status=response.status_code, body_sha256=digest,
            endpoint_host=host, detail=_problem_detail(response),
        )

    try:
        document = response.json()
    except (ValueError, TypeError):
        return ProducerResult(
            STATUS_INVALID, 'advisor_response_invalid', correlation, latency_ms=latency,
            http_status=response.status_code, body_sha256=digest, endpoint_host=host,
        )
    violations = contract_violations(document)
    if violations:
        logger.warning('Reasoning producer: off-contract response: %s', violations[:3])
        return ProducerResult(
            STATUS_INVALID, 'advisor_response_invalid', correlation, latency_ms=latency,
            http_status=response.status_code, body_sha256=digest, endpoint_host=host,
            detail={'violations': violations[:3]},
        )
    if document.get('decision_id') != request['decision_id']:
        return ProducerResult(
            STATUS_INVALID, 'advisor_decision_mismatch', correlation, latency_ms=latency,
            http_status=response.status_code, body_sha256=digest, endpoint_host=host,
        )
    # Provenance, not decoration: a proposal that reports a validation identity
    # Core never sent is claiming a validation record that does not exist. That
    # is refused exactly like any other off-contract field.
    expected_validation = str(request.get('validation_id', ''))
    received_validation = str(document.get('validation_id', ''))
    if received_validation != expected_validation:
        return ProducerResult(
            STATUS_INVALID, 'advisor_validation_mismatch', correlation, latency_ms=latency,
            http_status=response.status_code, body_sha256=digest, endpoint_host=host,
            detail={'expected_validation_id': expected_validation,
                    'received_validation_id': received_validation[:128]},
        )
    if clock is not None and float(document.get('expires_at', 0)) <= clock:
        return ProducerResult(
            STATUS_INVALID, 'advisor_proposal_expired', correlation, latency_ms=latency,
            http_status=response.status_code, body_sha256=digest, endpoint_host=host,
        )
    return ProducerResult(
        STATUS_OK, 'advisor_proposal_received', correlation, proposal=document,
        latency_ms=latency, http_status=response.status_code, body_sha256=digest,
        endpoint_host=host,
    )


def advise(
    decision: dict[str, Any],
    *,
    symbol: str,
    adapter: str = '',
    account: str = '',
    environment: str = '',
    candles: Any = None,
    market_context: Any = None,
    clock: float | None = None,
) -> dict[str, Any]:
    """Return the decision with the advisory edge applied, or unchanged.

    Disabled edge -> the same object, no copy, no added keys.
    """
    from modules.market_reasoning_proposal import abstain, apply as apply_reasoning_proposal

    result = consult(
        decision, symbol=symbol, adapter=adapter, account=account,
        environment=environment, candles=candles, market_context=market_context,
        clock=clock,
    )
    if result.status == STATUS_DISABLED:
        return decision
    if result.status == STATUS_OK and result.proposal is not None:
        applied = apply_reasoning_proposal(
            decision, result.proposal, now=clock if clock is not None else time.time()
        )
    else:
        applied = abstain(decision, result.reason)
    if isinstance(applied, dict):
        applied['reasoning_producer'] = result.trace()
    return applied
