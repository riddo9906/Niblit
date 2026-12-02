"""B13 acceptance: Lean analysis as one governed Core capability.

These tests prove the *governance* boundary that was missing, not the Lean
arithmetic (``test_lean_analysis_client.py`` covers the contract and the real
computation). Every refusal is asserted together with what must NOT happen:
no Lean call, no fabricated features, and a truthful status.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from modules import core_tool_runtime, lean_analysis_client
from modules import lean_analysis_capability as capability


def candles(count: int = 80, *, start: float = 1_700_000_000.0) -> list[dict]:
    rows = []
    for index in range(count):
        price = 1.1 + index * 0.0001
        rows.append({
            "timestamp": start + index * 300,
            "open": price,
            "high": price + 0.0006,
            "low": price - 0.0006,
            "close": price + 0.0001,
            "volume": 100.0 + index,
        })
    return rows


def lean_document(request_id: str = "req-1", **overrides) -> dict:
    document = {
        "contract_version": lean_analysis_client.CONTRACT,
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


class _Handler(BaseHTTPRequestHandler):
    document = lean_document()
    status = 200
    delay = 0.0
    echo_request = True
    received: list[dict] = []

    def do_POST(self):  # noqa: N802 - http.server API
        length = int(self.headers.get("content-length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        type(self).received.append({
            "path": self.path,
            "request_id": self.headers.get("x-request-id", ""),
            "body": body,
        })
        if type(self).delay:
            threading.Event().wait(type(self).delay)
        document = dict(type(self).document)
        if type(self).echo_request:
            document["request_id"] = body.get("request_id")
        payload = json.dumps(document).encode()
        try:
            self.send_response(type(self).status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass

    def log_message(self, *args):
        return


@pytest.fixture
def lean_endpoint(monkeypatch, tmp_path):
    handler = type("BoundHandler", (_Handler,), {})
    handler.document = lean_document()
    handler.status = 200
    handler.delay = 0.0
    handler.echo_request = True
    handler.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    host, port = server.server_address
    monkeypatch.setenv(lean_analysis_client.ENDPOINT_ENV, f"http://{host}:{port}")
    monkeypatch.setenv(lean_analysis_client.TOKEN_ENV, "lean-token-" + "d" * 32)
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    from modules.capability_registry import reset_capability_registry

    reset_capability_registry()
    yield handler
    reset_capability_registry()
    server.shutdown()
    server.server_close()


class _Executor:
    """Only the attribute LlmToolLoop requires; this capability is registered."""

    @staticmethod
    def niblit_status(**kwargs):
        return {"status": "ok"}


@pytest.fixture
def loop():
    from modules.llm_tool_loop import LlmToolLoop

    instance = LlmToolLoop(executor=_Executor())
    capability.register(instance)
    return instance


def governed(loop, workspace_id="market", actor_id="operator", request_id="req-1", **arguments):
    with core_tool_runtime.command_scope(workspace_id=workspace_id, actor_id=actor_id,
                                         request_id=request_id):
        return loop.invoke(capability.TOOL_NAME, arguments)


class TestRegistration:
    def test_capability_is_registered_with_governance_metadata(self, loop):
        assert capability.TOOL_NAME in loop.allowed_tool_names()
        meta = core_tool_runtime.GOVERNED_COMMAND_METADATA[capability.TOOL_NAME]
        assert meta["risk_class"] == "none"
        assert meta["side_effect_level"] == "read_only"
        assert meta["requires_authorization"] is False
        assert meta["permissions"] == ["analysis:run"]
        assert "market" in meta["allowed_workspaces"]
        assert callable(meta["availability"])

    def test_schema_is_closed_and_names_the_contract(self, loop):
        parameters = loop._schemas[capability.TOOL_NAME]["function"]["parameters"]
        assert parameters["additionalProperties"] is False
        assert set(parameters["required"]) == {"symbol", "candles"}
        assert capability.CONTRACT == "niblit.lean-analysis/1"

    def test_workspace_boundary_comes_from_the_registry(self):
        assert {"market", "research", "construction", "chat", "command"} <= set(
            capability.allowed_workspaces())
        assert "settings" not in capability.allowed_workspaces()

    def test_availability_is_false_without_an_endpoint(self, monkeypatch):
        monkeypatch.delenv(lean_analysis_client.ENDPOINT_ENV, raising=False)
        assert capability.available(None) is False


class TestGovernedSuccess:
    def test_availability_tracks_the_live_endpoint(self, loop, lean_endpoint):
        meta = core_tool_runtime.GOVERNED_COMMAND_METADATA[capability.TOOL_NAME]
        assert meta["availability"](None) is True

    def test_real_request_carries_workspace_identity_and_returns_evidence(self, loop, lean_endpoint):
        outcome = governed(loop, symbol="EURUSD", timeframe="5m", candles=candles())
        assert outcome["status"] == "success", outcome
        result = outcome["result"]
        assert result["status"] == "ok"
        assert result["capability_id"] == capability.CAPABILITY_ID
        assert result["workspace_id"] == "market"
        assert result["actor_id"] == "operator"
        assert result["feature_sha256"] == "b" * 64
        assert result["signals"][0]["algorithm_version"] == "1.0.0"
        assert result["authority"] == "evidence_only"
        assert result["audit_recorded"] is True
        sent = lean_endpoint.received[0]
        assert sent["path"] == "/analysis/run"
        assert sent["request_id"] == "req-1"
        assert len(sent["body"]["candles"]) == 80

    def test_explicit_algorithms_are_forwarded(self, loop, lean_endpoint):
        governed(loop, symbol="EURUSD", candles=candles(),
                 algorithm_ids=["rsi_mean_reversion", "rsi_mean_reversion"])
        assert lean_endpoint.received[0]["body"]["algorithm_ids"] == ["rsi_mean_reversion"]

    def test_audit_record_is_persisted(self, loop, lean_endpoint, tmp_path):
        governed(loop, symbol="EURUSD", candles=candles())
        from modules.capability_registry import get_capability_registry

        snapshot = get_capability_registry().snapshot()
        assert any(row["tool_id"] == capability.CAPABILITY_ID
                   for row in snapshot["activity"])
        assert any(event["subject"] == capability.CAPABILITY_ID
                   and event["outcome"] == "ok" for event in snapshot["audit"])


class TestRefusalMatrix:
    """Each refusal is explicit and none of them reaches Lean."""

    @pytest.mark.parametrize("workspace", ["settings", "models", "unknown-workspace"])
    def test_workspace_not_permitted(self, loop, lean_endpoint, workspace):
        outcome = governed(loop, workspace_id=workspace, symbol="EURUSD", candles=candles())
        result = outcome["result"]
        assert result["status"] == "denied"
        assert result["error"] == "workspace_not_permitted"
        assert lean_endpoint.received == []

    def test_unscoped_caller_gets_the_governed_surface_not_the_workspace(self, loop, lean_endpoint):
        # A model-driven call has no command scope; it defaults to the governed
        # Chat surface rather than silently inheriting a trading workspace.
        outcome = loop.invoke(capability.TOOL_NAME, {"symbol": "EURUSD", "candles": candles()})
        assert outcome["result"]["workspace_id"] == "chat"
        assert outcome["result"]["status"] == "ok"

    @pytest.mark.parametrize("arguments,reason", [
        ({"symbol": "", "candles": candles()}, "invalid_symbol"),
        ({"symbol": "EURUSD", "candles": []}, "no_candles"),
        ({"symbol": "EURUSD", "timeframe": "soon", "candles": candles()}, "invalid_timeframe"),
        ({"symbol": "EURUSD", "candles": candles(501)}, "too_many_candles"),
    ])
    def test_schema_refusals(self, loop, lean_endpoint, arguments, reason):
        outcome = governed(loop, **arguments)
        assert outcome["result"]["status"] == "rejected"
        assert outcome["result"]["error"] == reason
        assert lean_endpoint.received == []

    def test_duplicate_timestamps_are_refused(self, loop, lean_endpoint):
        rows = candles()
        rows[10]["timestamp"] = rows[9]["timestamp"]
        result = governed(loop, symbol="EURUSD", candles=rows)["result"]
        assert result["status"] == "rejected"
        assert result["error"] == "duplicate_timestamp"
        assert lean_endpoint.received == []

    def test_unordered_candles_are_refused(self, loop, lean_endpoint):
        rows = candles()
        rows[5], rows[6] = rows[6], rows[5]
        result = governed(loop, symbol="EURUSD", candles=rows)["result"]
        assert result["error"] == "unordered_candles"
        assert lean_endpoint.received == []

    def test_invalid_ohlc_is_refused(self, loop, lean_endpoint):
        rows = candles()
        rows[3]["high"] = rows[3]["low"] - 0.1
        result = governed(loop, symbol="EURUSD", candles=rows)["result"]
        assert result["error"] == "invalid_ohlc"
        assert lean_endpoint.received == []

    def test_nan_and_infinity_are_refused(self, loop, lean_endpoint):
        rows = candles()
        rows[2]["close"] = float("nan")
        rows[7]["open"] = float("inf")
        result = governed(loop, symbol="EURUSD", candles=rows)["result"]
        assert result["error"] == "invalid_candle"
        assert result["detail"]["reason"] == "missing_or_non_finite"
        assert lean_endpoint.received == []

    def test_stale_market_data_is_refused_when_freshness_is_required(self, loop, lean_endpoint):
        rows = candles()
        result = governed(loop, symbol="EURUSD", candles=rows,
                          max_age_seconds=3600)["result"]
        assert result["status"] == "rejected"
        assert result["error"] == "stale_market_data"
        assert lean_endpoint.received == []

    def test_fresh_candles_pass_a_declared_freshness_budget(self, loop, lean_endpoint):
        import time as _time

        rows = candles()
        rows[-1]["timestamp"] = _time.time() - 30
        result = governed(loop, symbol="EURUSD", candles=rows,
                          max_age_seconds=3600)["result"]
        assert result["status"] == "ok"

    def test_service_unavailable_is_not_fabricated(self, loop, monkeypatch, tmp_path):
        monkeypatch.setenv(lean_analysis_client.ENDPOINT_ENV, "http://127.0.0.1:9")
        monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
        result = governed(loop, symbol="EURUSD", candles=candles())["result"]
        assert result["status"] == "unavailable"
        # A refused connection may surface as a connect timeout on Windows; both
        # are the same truthful outcome and neither invents features.
        assert result["error"] in ("lean_analysis_unavailable", "lean_analysis_timeout")
        assert result["retryable"] is True
        assert "features" not in result

    def test_timeout_is_reported_as_unavailable(self, loop, lean_endpoint, monkeypatch):
        monkeypatch.setenv(lean_analysis_client.TIMEOUT_ENV, "1")
        lean_endpoint.delay = 2.5
        result = governed(loop, symbol="EURUSD", candles=candles())["result"]
        assert result["status"] == "unavailable"
        assert result["error"] == "lean_analysis_timeout"
        assert result["retryable"] is True

    def test_lean_rejection_keeps_its_reasons(self, loop, lean_endpoint):
        lean_endpoint.status = 422
        lean_endpoint.document = {"detail": {"code": "analysis_rejected",
                                            "reasons": ["unknown_algorithm:nope"]}}
        result = governed(loop, symbol="EURUSD", candles=candles())["result"]
        assert result["status"] == "rejected"
        assert result["error"] == "lean_analysis_rejected"
        assert result["detail"]["reasons"] == ["unknown_algorithm:nope"]

    def test_insufficient_lookback_is_its_own_status(self, loop, lean_endpoint):
        lean_endpoint.document = lean_document(
            computation_status="insufficient_lookback", features={}, signals=[],
            feature_sha256="", reasons=["need_51_bars_have_30"])
        result = governed(loop, symbol="EURUSD", candles=candles(30))["result"]
        assert result["status"] == lean_analysis_client.STATUS_INSUFFICIENT
        assert result["error"] == "lean_analysis_insufficient_lookback"
        assert result["reasons"] == ["need_51_bars_have_30"]
        assert "features" not in result

    def test_off_contract_response_is_refused(self, loop, lean_endpoint):
        lean_endpoint.document = lean_document(feature_sha256="")
        result = governed(loop, symbol="EURUSD", candles=candles())["result"]
        assert result["status"] == "invalid_response"
        assert "features" not in result

    def test_mismatched_request_id_is_refused(self, loop, lean_endpoint):
        lean_endpoint.echo_request = False
        lean_endpoint.document = lean_document(request_id="not-ours")
        result = governed(loop, symbol="EURUSD", candles=candles())["result"]
        assert result["status"] == "invalid_response"
        assert result["error"] == "lean_analysis_request_mismatch"
        assert "features" not in result


class TestCommandBoundary:
    def test_execute_governed_command_passes_the_workspace(self, loop, lean_endpoint, monkeypatch):
        monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop", lambda *a, **k: loop)
        outcome = core_tool_runtime.execute_governed_command(
            lambda: None, name=capability.TOOL_NAME,
            arguments={"symbol": "EURUSD", "candles": candles()},
            request_id="req-1", workspace_id="market", actor_id="desktop_operator",
        )
        assert outcome["status"] == "success"
        assert outcome["governance"]["workspace_id"] == "market"
        assert outcome["result"]["workspace_id"] == "market"
        assert outcome["result"]["actor_id"] == "desktop_operator"
