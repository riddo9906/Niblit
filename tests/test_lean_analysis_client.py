"""Core-side tests for the Lean analysis integration.

Three levels are exercised, and they prove different things:

* ``TestContractParity`` — the Core schema copy is byte-identical to the Lean
  one, so the two repositories cannot drift into different dialects.
* ``TestRealLeanComputation`` — imports the Lean package from its own tree and
  runs the real service on synthetic candles, then validates the produced
  document with *Core's* schema. This proves the mathematics and the contract
  agree across repositories, in-process, without HTTP.
* ``TestClientTransport`` — a loopback stub exercises the client's transport
  semantics (timeouts, 422, 5xx, malformed bodies, request-id mismatch). The
  stub does not compute anything; real computation is covered above and by the
  live two-process demonstration.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from modules import lean_analysis_client as client
from modules.market_reasoning_proposal import known_evidence_ids

CORE_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _lean_root() -> pathlib.Path | None:
    """Locate the Lean repository: explicit env var first, then siblings."""
    candidates = []
    override = os.environ.get("NIBLIT_LEAN_REPO")
    if override:
        candidates.append(pathlib.Path(override))
    candidates.append(CORE_ROOT.parent / "niblit-lean-algos")
    for candidate in candidates:
        if (candidate / "niblit_lean_algos" / "analysis").is_dir():
            return candidate
    return None


LEAN_ROOT = _lean_root()
LEAN_SCHEMA = (LEAN_ROOT / "contracts" / "lean_analysis.schema.json") if LEAN_ROOT else None


def candles(count: int = 80):
    rows = []
    for index in range(count):
        price = 1.1 + index * 0.0001
        rows.append({
            'timestamp': 1_700_000_000 + index * 300,
            'open': price,
            'high': price + 0.0006,
            'low': price - 0.0006,
            'close': price + 0.0001,
            'volume': 100.0 + index,
        })
    return rows


def lean_document(request_id="req-1", **overrides):
    document = {
        "contract_version": client.CONTRACT,
        "request_id": request_id,
        "symbol": "EURUSD",
        "timeframe": "5m",
        "computation_status": "ok",
        "bars_used": 80,
        "required_bars": 51,
        "algorithm_versions": {"ema_triple_cross": "1.0.0"},
        "features": {"close": 1.108, "rsi_14": 62.5},
        "signals": [{
            "signal_id": "lean:signal:ema_triple_cross:1.0.0",
            "algorithm_id": "ema_triple_cross",
            "algorithm_version": "1.0.0",
            "side": "buy",
            "strength": 0.4,
            "rationale": "EMA alignment bullish.",
        }],
        "evidence_ids": [
            "lean:dataset:" + "a" * 16,
            "lean:features:" + "b" * 16,
            "lean:signal:ema_triple_cross:1.0.0",
        ],
        "dataset_sha256": "a" * 64,
        "feature_sha256": "b" * 64,
        "parameters": {"ema_fast": 9, "rsi_period": 14},
        "reasons": [],
        "computed_at": 1_700_000_100.0,
    }
    document.update(overrides)
    return document


class TestContractParity:
    def test_core_and_lean_schema_copies_are_identical(self):
        if LEAN_SCHEMA is None or not LEAN_SCHEMA.is_file():
            pytest.skip("set NIBLIT_LEAN_REPO to the niblit-lean-algos checkout")
        assert (CORE_ROOT / "contracts" / "lean_analysis.schema.json").read_bytes() == \
            LEAN_SCHEMA.read_bytes()

    def test_a_lean_shaped_document_conforms(self):
        assert client.contract_violations(lean_document()) == []

    def test_a_failed_analysis_may_not_carry_features(self):
        assert client.contract_violations(
            lean_document(computation_status="insufficient_lookback"))

    def test_contract_constant_matches_the_schema(self):
        assert client.CONTRACT == "niblit.lean-analysis/1"


@pytest.mark.skipif(LEAN_ROOT is None,
                    reason="set NIBLIT_LEAN_REPO to the niblit-lean-algos checkout")
class TestRealLeanComputation:
    """Runs the actual Lean service; no stub, no mock."""

    @pytest.fixture(scope="class")
    def lean_service(self):
        assert LEAN_ROOT is not None
        sys.path.insert(0, str(LEAN_ROOT))
        try:
            from niblit_lean_algos.analysis import (
                AnalysisRequest,
                get_analysis_service,
            )
        finally:
            sys.path.pop(0)
        return AnalysisRequest, get_analysis_service()

    def test_real_computation_produces_a_core_valid_document(self, lean_service):
        AnalysisRequest, service = lean_service
        request = AnalysisRequest(
            contract_version=client.CONTRACT,
            request_id="decision-42",
            symbol="EURUSD",
            timeframe="5m",
            candles=candles(),
        )
        document = service.analyze(request).model_dump()
        assert client.contract_violations(document) == []
        assert document["computation_status"] == "ok"
        assert document["features"]["rsi_14"] > 0
        assert {signal["algorithm_id"] for signal in document["signals"]} >= {
            "ema_triple_cross", "rsi_mean_reversion", "supertrend_atr",
        }
        assert all(signal["algorithm_version"] for signal in document["signals"])

    def test_real_feature_digest_is_reproducible(self, lean_service):
        AnalysisRequest, service = lean_service
        def run():
            return service.analyze(AnalysisRequest(
                contract_version=client.CONTRACT, request_id="r", symbol="EURUSD",
                timeframe="5m", candles=candles(),
            )).feature_sha256
        assert run() == run()

    def test_attach_records_real_lean_evidence(self, lean_service, monkeypatch):
        AnalysisRequest, service = lean_service
        real = service.analyze(AnalysisRequest(
            contract_version=client.CONTRACT, request_id="decision-42",
            symbol="EURUSD", timeframe="5m", candles=candles(),
        )).model_dump()

        monkeypatch.setenv(client.ENDPOINT_ENV, "http://127.0.0.1:9")
        monkeypatch.setattr(client, "analyze", lambda *a, **k: client.LeanAnalysisOutcome(
            client.STATUS_OK, "lean_analysis_ok", "decision-42", result=real, http_status=200))
        decision = {'side': 'buy', 'candidates': [], 'observation_id': 'obs-1'}
        attached = client.attach(decision, candles=candles(), symbol='EURUSD',
                                 request_id='decision-42')
        record = attached['quantitative_analysis']
        assert record['status'] == 'ok'
        assert record['feature_sha256'] == real['feature_sha256']
        assert record['signals'][0]['algorithm_version']
        assert attached['quantitative_evidence_id'] == real['evidence_ids'][1]
        # The advisor may now cite Lean's evidence in a proposal.
        assert real['evidence_ids'][1] in known_evidence_ids(attached)


class _Handler(BaseHTTPRequestHandler):
    document = lean_document()
    status = 200
    delay = 0.0
    echo_request = True
    received: list[dict] = []

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get('content-length', '0'))
        body = json.loads(self.rfile.read(length) or b'{}')
        type(self).received.append({
            'path': self.path,
            'authorization': self.headers.get('authorization', ''),
            'request_id': self.headers.get('x-request-id', ''),
            'body': body,
        })
        if type(self).delay:
            threading.Event().wait(type(self).delay)
        document = dict(type(self).document)
        if type(self).echo_request:
            document['request_id'] = body.get('request_id')
        payload = json.dumps(document).encode()
        try:
            self.send_response(type(self).status)
            self.send_header('content-type', 'application/json')
            self.send_header('content-length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass

    def log_message(self, *args):
        return


@pytest.fixture
def lean_endpoint(monkeypatch):
    handler = type("BoundHandler", (_Handler,), {})
    handler.document = lean_document()
    handler.status = 200
    handler.delay = 0.0
    handler.echo_request = True
    handler.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    monkeypatch.setenv(client.ENDPOINT_ENV, f"http://{host}:{port}")
    monkeypatch.setenv(client.TOKEN_ENV, "lean-token-" + "d" * 32)
    yield handler
    server.shutdown()
    server.server_close()


class TestClientTransport:
    def test_disabled_client_returns_the_same_decision(self, monkeypatch):
        monkeypatch.delenv(client.ENDPOINT_ENV, raising=False)
        given = {'side': 'buy'}
        assert client.attach(given, candles=candles(), symbol='EURUSD') is given

    def test_request_carries_candles_and_token(self, lean_endpoint):
        outcome = client.analyze(candles(), symbol='EURUSD', request_id='req-1')
        assert outcome.status == client.STATUS_OK
        assert outcome.result['feature_sha256'] == 'b' * 64
        sent = lean_endpoint.received[0]
        assert sent['path'] == '/analysis/run'
        assert sent['authorization'].startswith('Bearer lean-token-')
        assert sent['body']['contract_version'] == client.CONTRACT
        assert len(sent['body']['candles']) == 80
        assert sent['body']['request_id'] == 'req-1'

    def test_rejected_analysis_is_reported_not_hidden(self, lean_endpoint):
        lean_endpoint.status = 422
        lean_endpoint.document = {"detail": {"code": "analysis_rejected",
                                             "reasons": ["duplicate_timestamp:10"]}}
        outcome = client.analyze(candles(), symbol='EURUSD', request_id='req-1')
        assert outcome.status == client.STATUS_REJECTED
        assert outcome.detail['reasons'] == ["duplicate_timestamp:10"]

    def test_server_error_is_unavailable(self, lean_endpoint):
        lean_endpoint.status = 500
        lean_endpoint.document = {"detail": "boom"}
        outcome = client.analyze(candles(), symbol='EURUSD')
        assert outcome.status == client.STATUS_UNAVAILABLE
        assert outcome.reason == 'lean_analysis_unavailable'

    def test_off_contract_response_is_refused(self, lean_endpoint):
        lean_endpoint.document = lean_document(computation_status="ok", features={})
        lean_endpoint.document['feature_sha256'] = ""
        outcome = client.analyze(candles(), symbol='EURUSD', request_id='req-1')
        assert outcome.status == client.STATUS_INVALID

    def test_mismatched_request_identity_is_refused(self, lean_endpoint):
        lean_endpoint.echo_request = False
        lean_endpoint.document = lean_document(request_id='someone-else')
        outcome = client.analyze(candles(), symbol='EURUSD', request_id='req-1')
        assert outcome.reason == 'lean_analysis_request_mismatch'

    def test_insufficient_lookback_is_a_status_not_a_crash(self, lean_endpoint):
        lean_endpoint.document = lean_document(
            computation_status="insufficient_lookback", features={}, signals=[],
            feature_sha256="", reasons=["need_51_bars_have_30"],
        )
        outcome = client.analyze(candles(30), symbol='EURUSD', request_id='req-1')
        assert outcome.status == client.STATUS_INSUFFICIENT
        assert outcome.result['reasons'] == ["need_51_bars_have_30"]

    def test_slow_lean_is_a_timeout(self, lean_endpoint, monkeypatch):
        monkeypatch.setenv(client.TIMEOUT_ENV, "1")
        lean_endpoint.delay = 2.5
        outcome = client.analyze(candles(), symbol='EURUSD')
        assert outcome.status == client.STATUS_UNAVAILABLE
        assert outcome.reason == 'lean_analysis_timeout'

    def test_attach_marks_unavailable_without_changing_the_decision(self, lean_endpoint):
        lean_endpoint.status = 500
        decision = {'side': 'buy', 'signal': 'BUY'}
        attached = client.attach(decision, candles=candles(), symbol='EURUSD')
        assert attached['side'] == 'buy'
        assert attached['quantitative_analysis']['status'] == client.STATUS_UNAVAILABLE
        assert 'quantitative_evidence_id' not in attached
