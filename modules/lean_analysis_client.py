"""Core client for the Lean analysis interface (``niblit.lean-analysis/1``).

Core sends closed candles to the Lean computation service and receives features
and per-algorithm signals, each naming the algorithm and version that produced
it. The Lean service performs the arithmetic; Core does not re-implement it and
does not read a signal file.

Authority: quantitative evidence is *enrichment*, not a gate. An unavailable or
rejected analysis is recorded on the decision as an explicit status and the
deterministic path continues untouched. That is deliberately different from the
model advisor, which may withhold a trade: a missing indicator must not stop
risk-managed trading, while a model opinion about that trade is treated as a
refusal when the producer fails.

Transport: explicit connect/read timeouts, optional bearer token, correlation
via ``request_id``, response validated against the shared JSON Schema before
any number is read.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import math
import time
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

CONTRACT = 'niblit.lean-analysis/1'
SCHEMA_PATH = (Path(__file__).resolve().parents[1] / 'contracts'
               / 'lean_analysis.schema.json')
ENDPOINT_ENV = 'NIBLIT_LEAN_ANALYSIS_URL'
TOKEN_ENV = 'NIBLIT_LEAN_SERVICE_TOKEN'
TIMEOUT_ENV = 'NIBLIT_LEAN_ANALYSIS_TIMEOUT'
CLIENT = 'niblit.core.lean_analysis_client/1'
DEFAULT_CONNECT_TIMEOUT = 2.0
DEFAULT_READ_TIMEOUT = 5.0

STATUS_DISABLED = 'disabled'
STATUS_OK = 'ok'
STATUS_UNAVAILABLE = 'unavailable'
STATUS_INVALID = 'invalid_response'
STATUS_INSUFFICIENT = 'insufficient_lookback'
STATUS_REJECTED = 'rejected'

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LeanAnalysisOutcome:
    """Result of one analysis request, with its own transport provenance."""

    status: str
    reason: str
    request_id: str = ''
    result: dict[str, Any] | None = None
    latency_ms: float = 0.0
    http_status: int = 0
    body_sha256: str = ''
    endpoint_host: str = ''
    detail: dict[str, Any] = field(default_factory=dict)

    def trace(self) -> dict[str, Any]:
        return {
            'schema': 'niblit.lean-analysis-trace/1',
            'client': CLIENT,
            'contract': CONTRACT,
            'status': self.status,
            'reason': self.reason,
            'request_id': self.request_id,
            'latency_ms': round(self.latency_ms, 3),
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
    if schema.get('properties', {}).get('contract_version', {}).get('const') != CONTRACT:
        raise RuntimeError('lean analysis schema disagrees with the client constant')
    return Draft202012Validator(schema)


def contract_violations(document: Any) -> list[str]:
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
    return DEFAULT_CONNECT_TIMEOUT, max(1.0, min(read, 30.0))


def _host(url: str) -> str:
    try:
        from urllib.parse import urlsplit

        parts = urlsplit(url)
        return f'{parts.scheme}://{parts.hostname}' + (f':{parts.port}' if parts.port else '')
    except (ValueError, AttributeError):
        return ''


def _bars(candles: Any, limit: int = 500) -> list[dict[str, float]]:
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
        volume = candle.get('volume')
        row['volume'] = (float(volume)
                         if isinstance(volume, (int, float)) and not isinstance(volume, bool)
                         and volume >= 0 else 0.0)
        rows.append(row)
    return rows


def build_request(
    candles: Any,
    *,
    symbol: str,
    timeframe: str = '5m',
    request_id: str = '',
    algorithm_ids: Sequence[str] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        'contract_version': CONTRACT,
        'request_id': request_id or f'lean-{symbol}-{int(time.time())}',
        'symbol': symbol,
        'timeframe': timeframe,
        'candles': _bars(candles),
    }
    if algorithm_ids:
        payload['algorithm_ids'] = list(dict.fromkeys(algorithm_ids))
    return payload


def analyze(
    candles: Any,
    *,
    symbol: str,
    timeframe: str = '5m',
    request_id: str = '',
    algorithm_ids: Sequence[str] | None = None,
) -> LeanAnalysisOutcome:
    """Call the Lean service. Never raises; failure is a status."""
    url = endpoint()
    if not url:
        return LeanAnalysisOutcome(STATUS_DISABLED, 'lean_analysis_not_configured')
    payload = build_request(candles, symbol=symbol, timeframe=timeframe,
                            request_id=request_id, algorithm_ids=algorithm_ids)
    if not payload['candles']:
        return LeanAnalysisOutcome(STATUS_REJECTED, 'no_candles',
                                   payload['request_id'], endpoint_host=_host(url))
    # A NaN or infinite candle cannot be sent as JSON at all, and dropping it
    # would silently shorten the dataset the analysis claims to describe. Such
    # a request is refused here, explicitly, instead of raising out of a
    # function whose contract is "never raises; failure is a status".
    if any(not all(math.isfinite(row[key]) for key in
                   ('timestamp', 'open', 'high', 'low', 'close', 'volume'))
           for row in payload['candles']):
        return LeanAnalysisOutcome(STATUS_REJECTED, 'non_finite_candles',
                                   payload['request_id'], endpoint_host=_host(url))
    token = (os.environ.get(TOKEN_ENV) or '').strip()
    headers = {'X-Request-Id': payload['request_id'],
               'Accept': 'application/json'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    # W3C trace context: Lean joins Core's trace instead of starting a new one.
    try:
        from modules import telemetry as core_telemetry

        core_telemetry.inject(headers)
    except Exception:
        pass
    started = time.perf_counter()
    host = _host(url)
    import httpx

    try:
        with httpx.Client(timeout=_timeout(), trust_env=False,
                          follow_redirects=False) as client:
            response = client.post(url + '/analysis/run', json=payload, headers=headers)
    except httpx.TimeoutException:
        return LeanAnalysisOutcome(
            STATUS_UNAVAILABLE, 'lean_analysis_timeout', payload['request_id'],
            latency_ms=(time.perf_counter() - started) * 1000, endpoint_host=host)
    except (httpx.HTTPError, OSError) as exc:
        logger.warning('Lean analysis transport failure: %s', type(exc).__name__)
        return LeanAnalysisOutcome(
            STATUS_UNAVAILABLE, 'lean_analysis_unavailable', payload['request_id'],
            latency_ms=(time.perf_counter() - started) * 1000, endpoint_host=host)
    except (TypeError, ValueError) as exc:
        # Defence in depth: a non-serialisable payload is our defect, not an
        # unreachable service, and must not be reported as one.
        logger.warning('Lean analysis request not serialisable: %s', type(exc).__name__)
        return LeanAnalysisOutcome(
            STATUS_REJECTED, 'lean_request_not_serialisable', payload['request_id'],
            latency_ms=(time.perf_counter() - started) * 1000, endpoint_host=host)

    latency = (time.perf_counter() - started) * 1000
    body = response.content or b''
    digest = hashlib.sha256(body).hexdigest() if body else ''
    if response.status_code != 200:
        detail: dict[str, Any] = {}
        try:
            parsed = response.json()
        except (ValueError, TypeError):
            parsed = None
        if isinstance(parsed, dict):
            detail = parsed.get('detail') if isinstance(parsed.get('detail'), dict) else {}
        status = (STATUS_REJECTED if response.status_code == 422
                  else STATUS_UNAVAILABLE if response.status_code >= 500 or response.status_code in (401, 403)
                  else STATUS_INVALID)
        reason = ('lean_analysis_rejected' if status == STATUS_REJECTED
                  else 'lean_analysis_unavailable' if status == STATUS_UNAVAILABLE
                  else 'lean_analysis_invalid_response')
        logger.warning('Lean analysis refusal: http=%s reason=%s',
                       response.status_code, reason)
        return LeanAnalysisOutcome(
            status, reason, payload['request_id'], latency_ms=latency,
            http_status=response.status_code, body_sha256=digest,
            endpoint_host=host, detail=detail)

    try:
        document = response.json()
    except (ValueError, TypeError):
        return LeanAnalysisOutcome(STATUS_INVALID, 'lean_analysis_invalid_response',
                                   payload['request_id'], latency_ms=latency,
                                   http_status=200, body_sha256=digest,
                                   endpoint_host=host)
    violations = contract_violations(document)
    if violations:
        logger.warning('Lean analysis: off-contract response: %s', violations[:3])
        return LeanAnalysisOutcome(STATUS_INVALID, 'lean_analysis_invalid_response',
                                   payload['request_id'], latency_ms=latency,
                                   http_status=200, body_sha256=digest,
                                   endpoint_host=host,
                                   detail={'violations': violations[:3]})
    if document.get('request_id') != payload['request_id']:
        return LeanAnalysisOutcome(STATUS_INVALID, 'lean_analysis_request_mismatch',
                                   payload['request_id'], latency_ms=latency,
                                   http_status=200, body_sha256=digest,
                                   endpoint_host=host)
    computation = document.get('computation_status')
    if computation != 'ok':
        return LeanAnalysisOutcome(
            STATUS_INSUFFICIENT if computation == 'insufficient_lookback' else STATUS_REJECTED,
            f'lean_analysis_{computation}', payload['request_id'], result=document,
            latency_ms=latency, http_status=200, body_sha256=digest, endpoint_host=host)
    return LeanAnalysisOutcome(STATUS_OK, 'lean_analysis_ok', payload['request_id'],
                               result=document, latency_ms=latency, http_status=200,
                               body_sha256=digest, endpoint_host=host)


def attach(
    decision: dict[str, Any],
    *,
    candles: Any,
    symbol: str,
    timeframe: str = '5m',
    request_id: str = '',
) -> dict[str, Any]:
    """Attach quantitative evidence to an assessment, or return it unchanged.

    ``decision['quantitative_analysis']`` always states the outcome, including
    when the analysis could not run, so the absence of features is visible in
    the evidence record rather than implied by their silence.
    """
    if not isinstance(decision, dict):
        return decision
    if not enabled():
        return decision
    outcome = analyze(candles, symbol=symbol, timeframe=timeframe, request_id=request_id)
    record: dict[str, Any] = {
        'schema': 'niblit.quantitative-evidence/1',
        'contract': CONTRACT,
        'status': outcome.status,
        'reason': outcome.reason,
        'latency_ms': round(outcome.latency_ms, 3),
        'producer': CLIENT,
        'endpoint_host': outcome.endpoint_host,
    }
    result = outcome.result or {}
    if outcome.status == STATUS_OK or result:
        record.update({
            'algorithm_versions': result.get('algorithm_versions', {}),
            'features': result.get('features', {}),
            'signals': result.get('signals', []),
            'evidence_ids': result.get('evidence_ids', []),
            'dataset_sha256': result.get('dataset_sha256', ''),
            'feature_sha256': result.get('feature_sha256', ''),
            'bars_used': result.get('bars_used', 0),
            'required_bars': result.get('required_bars', 0),
            'timeframe': result.get('timeframe', timeframe),
        })
        if outcome.status == STATUS_OK and result.get('evidence_ids'):
            decision['quantitative_evidence_id'] = result['evidence_ids'][1]
    if outcome.status in (STATUS_INVALID, STATUS_UNAVAILABLE, STATUS_REJECTED):
        record['failure_detail'] = outcome.detail
    decision['quantitative_analysis'] = record
    return decision
