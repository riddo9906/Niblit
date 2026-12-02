"""Tests for the Core producer of the reasoning-proposal advisory edge.

The HTTP tests use a real loopback server instead of a mocked client, so they
prove the transport: the bearer token is sent, the correlation id is
propagated, the response body is parsed and validated against the shared
schema, and a slow server produces an abstention rather than a hang.

They do not prove that a GGUF model reasoned about anything: the server is a
fixture. Real inference is exercised on the Cloud side, and only with a model
installed.
"""

from __future__ import annotations

import json
import pathlib
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from modules.market_reasoning_producer import (
    CONTRACT,
    STATUS_DISABLED,
    STATUS_INVALID,
    STATUS_OK,
    advise,
    consult,
    contract_violations,
)
from modules.market_reasoning_proposal import CONTRACT as ADVISOR_CONTRACT
from modules.market_reasoning_proposal import abstain, apply, validate

TOKEN = "core-producer-token-" + "c" * 32
LOCAL_SCHEMA = (
    pathlib.Path(__file__).resolve().parents[1] / "contracts" / "market_reasoning_proposal.schema.json"
)
CLOUD_SCHEMA = (
    pathlib.Path(__file__).resolve().parents[2]
    / "niblit-cloud-server"
    / "app"
    / "trading"
    / "contracts"
    / "market_reasoning_proposal.schema.json"
)


def decision(**overrides):
    base = {
        'side': 'buy',
        'signal': 'BUY',
        'strategy': 'breakout_v1',
        'observation_id': 'obs-1',
        'confidence': 0.65,
        'candidates': [],
        'selection_reason': 'A completed range breakout is the more specific agreeing setup.',
        'market_thesis': {'evidence_id': 'thesis-1'},
        'regime_evidence': {'regime': 'trend_up'},
    }
    base.update(overrides)
    return base


def candles(count=60):
    rows = []
    for index in range(count):
        price = 1.10 + index * 0.0001
        rows.append({
            'timestamp': 1_700_000_000 + index * 300,
            'open': price, 'high': price + 0.0004,
            'low': price - 0.0004, 'close': price + 0.0001,
            'volume': 100.0,
        })
    return rows


def proposal_document(**overrides):
    document = {
        "contract": CONTRACT,
        "proposal_id": "proposal-1",
        "model_id": "qwen2.5-3b-instruct-q4",
        "proposed_side": "buy",
        "confidence": 0.6,
        "rationale": "Breakout agrees with the higher-timeframe trend.",
        "created_at": 1_700_000_000.0,
        "expires_at": 1_700_000_300.0,
        "producer": "niblit.cloud.trading.reasoning_service/1",
        "input_evidence_ids": ["obs-1", "thesis-1"],
        "abstained": False,
        "status": "ok",
        "validation_id": "",
        "decision_id": "decision-1",
        "correlation_id": "corr-1",
        "prompt_sha256": "a" * 64,
        "response_sha256": "b" * 64,
        "weights_sha256": "",
    }
    document.update(overrides)
    return document


class _Handler(BaseHTTPRequestHandler):
    document = proposal_document()
    status = 200
    delay = 0.0
    echo_decision = True
    echo_validation = True
    received: list[dict] = []
    server_version = "NiblitTestCloud/1"

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).received.append(
            {
                "path": self.path,
                "authorization": self.headers.get("authorization", ""),
                "request_id": self.headers.get("x-request-id", ""),
                "body": body,
            }
        )
        if type(self).delay:
            threading.Event().wait(type(self).delay)
        document = dict(type(self).document)
        if type(self).echo_decision:
            document["decision_id"] = body.get("decision_id")
        if type(self).echo_validation:
            document["validation_id"] = body.get("validation_id", "")
        payload = json.dumps(document).encode()
        try:
            self.send_response(type(self).status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass

    def log_message(self, *args):  # silence the default stderr logging
        return


@pytest.fixture
def cloud(monkeypatch):
    handler = type("BoundHandler", (_Handler,), {})
    handler.document = proposal_document()
    handler.status = 200
    handler.delay = 0.0
    handler.echo_decision = True
    handler.echo_validation = True
    handler.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    monkeypatch.setenv("NIBLIT_REASONING_ADVISOR_URL", f"http://{host}:{port}")
    monkeypatch.setenv("NIBLIT_TRADING_SERVICE_TOKEN", TOKEN)
    yield handler
    server.shutdown()
    server.server_close()


def consult_decision(handler, **overrides):
    return consult(
        decision(**overrides),
        symbol="EURUSD",
        adapter="exness_demo",
        account="demo-1",
        environment="demo",
        candles=candles(),
        market_context={"M15": {"trend": "up"}},
        clock=1_700_000_100.0,
    )


class TestContractParity:
    def test_contract_identity_matches_the_advisor(self):
        assert CONTRACT == ADVISOR_CONTRACT == "niblit.market-reasoning-proposal/1"

    def test_schema_copies_are_identical(self):
        if not CLOUD_SCHEMA.is_file():
            pytest.skip("niblit-cloud-server is not present beside this repository")
        assert LOCAL_SCHEMA.read_bytes() == CLOUD_SCHEMA.read_bytes()

    def test_a_cloud_shaped_document_conforms(self):
        assert contract_violations(proposal_document()) == []

    def test_an_abstention_cannot_carry_a_direction(self):
        assert contract_violations(
            proposal_document(abstained=True, proposed_side="buy")
        )


class TestDisabledEdge:
    def test_no_endpoint_returns_the_same_decision(self, monkeypatch):
        monkeypatch.delenv("NIBLIT_REASONING_ADVISOR_URL", raising=False)
        given = decision()
        result = advise(given, symbol="EURUSD", candles=candles())
        assert result is given
        assert 'reasoning_proposal' not in result

    def test_ineligible_decision_is_not_asked_about(self, cloud):
        result = consult_decision(cloud, side='wait')
        assert result.status == STATUS_DISABLED
        assert result.reason == 'advisor_no_eligible_decision'
        assert cloud.received == []


class TestTransport:
    def test_authenticated_round_trip_applies_no_authority(self, cloud):
        result = consult_decision(cloud)
        assert result.status == STATUS_OK
        assert result.http_status == 200
        assert len(result.body_sha256) == 64
        assert result.trace()['latency_ms'] >= 0
        sent = cloud.received[0]
        assert sent['path'] == '/trading/reasoning/proposal'
        assert sent['authorization'] == f'Bearer {TOKEN}'
        assert sent['request_id'] == result.correlation_id
        assert sent['body']['contract'] == CONTRACT
        assert sent['body']['market']['regime'] == 'trend_up'
        assert 'obs-1' in sent['body']['input_evidence_ids']

        applied = apply(decision(), result.proposal, now=1_700_000_100.0)
        assert applied['side'] == 'buy'
        assert applied['reasoning_proposal']['applied'] == 'none'

    def test_rejection_abstains_the_decision(self, cloud):
        cloud.document = proposal_document(
            abstained=True, proposed_side="abstain",
            abstain_reason="advisor_model_rejected", confidence=0.0,
        )
        result = consult_decision(cloud)
        assert result.status == STATUS_OK
        applied = apply(decision(), result.proposal, now=1_700_000_100.0)
        assert applied['side'] == 'wait'
        assert applied['abstain_reason'] == 'advisor_model_rejected'

    def test_unauthenticated_cloud_response_abstains(self, cloud):
        cloud.status = 401
        cloud.document = {
            "type": "https://niblit.local/problems/service_auth_required",
            "code": "service_auth_required",
            "detail": "A valid service token is required for this endpoint.",
            "status": 401,
        }
        result = consult_decision(cloud)
        assert result.status == 'unavailable'
        assert result.reason == 'advisor_auth_rejected'
        assert result.detail.get('code') == 'service_auth_required'

    def test_off_contract_response_is_refused(self, cloud):
        cloud.document = proposal_document(contract="other/1")
        result = consult_decision(cloud)
        assert result.status == 'invalid_response'
        assert result.reason == 'advisor_response_invalid'

    def test_originating_validation_identity_is_preserved(self, cloud):
        result = consult_decision(cloud, validation_id="val-9")
        assert result.status == STATUS_OK
        assert cloud.received[0]["body"]["validation_id"] == "val-9"
        applied = apply(decision(validation_id="val-9"), result.proposal,
                        now=1_700_000_100.0)
        assert applied["reasoning_proposal"]["validation_id"] == "val-9"

    def test_no_validation_is_an_explicit_empty_string(self, cloud):
        result = consult_decision(cloud)
        assert result.status == STATUS_OK
        assert cloud.received[0]["body"]["validation_id"] == ""
        assert result.proposal["validation_id"] == ""

    def test_a_minted_validation_identity_is_refused(self, cloud):
        """A proposal that invents validation provenance is off-contract."""
        cloud.echo_validation = False
        cloud.document = proposal_document(validation_id="f" * 32)
        result = consult_decision(cloud)
        assert result.status == STATUS_INVALID
        assert result.reason == "advisor_validation_mismatch"
        assert result.proposal is None

    def test_response_for_a_different_decision_is_refused(self, cloud):
        cloud.echo_decision = False
        cloud.document = proposal_document(decision_id="some-other-decision")
        result = consult_decision(cloud)
        assert result.reason == 'advisor_decision_mismatch'

    def test_expired_proposal_is_refused(self, cloud):
        cloud.document = proposal_document(created_at=1.0, expires_at=2.0)
        result = consult_decision(cloud)
        assert result.reason == 'advisor_proposal_expired'

    def test_slow_cloud_is_a_timeout_not_a_hang(self, cloud, monkeypatch):
        monkeypatch.setenv("NIBLIT_REASONING_ADVISOR_TIMEOUT", "1")
        cloud.delay = 2.5
        result = consult_decision(cloud)
        assert result.status == 'unavailable'
        assert result.reason == 'advisor_producer_timeout'

    def test_missing_token_is_reported_without_calling_out(self, cloud, monkeypatch):
        monkeypatch.delenv("NIBLIT_TRADING_SERVICE_TOKEN", raising=False)
        result = consult_decision(cloud)
        assert result.reason == 'advisor_auth_unconfigured'
        assert cloud.received == []


class TestAdvisorySemantics:
    def test_producer_failure_abstains_with_a_trace(self, cloud):
        cloud.status = 503
        cloud.document = {"type": "about:blank", "status": 503}
        result = advise(
            decision(), symbol="EURUSD", adapter="exness_demo",
            candles=candles(), market_context={"M15": {"trend": "up"}},
        )
        assert result['side'] == 'wait'
        assert result['abstain_reason'] == 'advisor_producer_unavailable'
        assert result['reasoning_producer']['http_status'] == 503
        assert 'authorization' not in json.dumps(result['reasoning_producer']).lower()

    def test_abstain_sanitises_unknown_reason_codes(self):
        result = abstain(decision(), 'model said something arbitrary')
        assert result['abstain_reason'] == 'advisor_producer_unavailable'

    def test_advisor_requires_the_abstained_field(self):
        incomplete = {k: v for k, v in proposal_document().items() if k != 'abstained'}
        verdict = validate(incomplete, now=1_700_000_100.0)
        assert verdict['valid'] is False
        assert verdict['reason'] == 'advisor_incomplete_proposal'

    def test_abstain_reason_is_propagated_when_namespaced(self):
        document = proposal_document(
            abstained=True, proposed_side='abstain',
            abstain_reason='advisor_model_unavailable',
        )
        assert apply(decision(), document, now=1_700_000_100.0)['abstain_reason'] == \
            'advisor_model_unavailable'
