from __future__ import annotations

import pytest

from modules import demo_close, executor_api, trading_desk
from modules.demo_close import DemoCloseError, DemoCloseLedger
from modules.demo_execution import DemoExecutionLedger

TICKET = 555
ACCOUNT = "0af8e5b637563fd5"
IDENTITY = "mt5-trade:" + ACCOUNT
TRACE = "trade-close-0001"


def _execution_ledger(tmp_path):
    ledger = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")
    payload = {
        "contract": "niblit.demo-execution/1",
        "execution_id": "demo-abc123",
        "paper_run_id": "paper-open-0001",
        "paper_position_id": "pos-abc123",
        "environment": "demo",
        "trace_id": TRACE,
        "executor_identity": IDENTITY,
        "status": "dispatched",
        "request": {"symbol": "EURUSDm", "side": "buy", "volume": 0.01},
        "fill": {"price": 1.06849},
        "position": {"ticket": TICKET, "symbol": "EURUSDm", "volume": 0.01,
                     "type": 0, "sl": 1.06349, "tp": 1.07849},
        "readback_verified": True,
    }
    ledger.record(
        execution_id="demo-abc123", paper_run_id="paper-open-0001",
        paper_position_id="pos-abc123", idempotency_key="demo-key-0001",
        request_sha256="a" * 64, status="dispatched", payload=payload,
    )
    return ledger


def _adapter(classification="DEMO", positions=None):
    rows = positions if positions is not None else [
        {"ticket": TICKET, "symbol": "EURUSDm", "type": 0, "volume": 0.01}
    ]

    def get(path):
        if path == "/v1/account":
            return {"classification": classification, "account": ACCOUNT}
        if path == "/v1/positions":
            return {"positions": rows}
        if path.startswith("/v1/tick/"):
            return {"bid": 1.06850, "ask": 1.06856, "fresh": True, "age_seconds": 0.2}
        raise AssertionError(f"unexpected adapter path {path}")

    return get


def _readback_flat(symbol, ticket):
    return {
        "ok": False, "source": "mt5_bridge_positions_readback", "checked_at": 12.0,
        "account_identity": ACCOUNT, "environment": "demo", "terminal_connected": True,
        "symbol": symbol, "position_ticket": ticket, "positions": [],
        "matched_positions": [], "matched_count": 0,
    }


def _flatten_result(closed=True):
    return {
        "ok": True, "closed": closed,
        "position_state": "flat" if closed else "open",
        "positions_after_flatten": [],
        "trace_id": TRACE, "core_approval_id": "niblit-exec-apr-close1",
        "core_lease_id": "niblit-exec-lease-close1", "position_ticket": TICKET,
        "retcode": 10009, "order": 7001, "deal": 8001,
        "volume": 0.01, "price": 1.0685, "comment": "nbl:trade-close-0001",
        "request_comment": "nbl:trade-close-0001",
        "approval_consumption": {"consumed": True},
        "execution_lease_id": "niblit-exec-lease-close1",
        "executor_identity": IDENTITY, "mutation": "demo.position.close",
        "receipt_recorded": True, "lease_released": True,
    }


def _run(tmp_path, **overrides):
    executions = _execution_ledger(tmp_path)
    closes = DemoCloseLedger(tmp_path / "demo_closes.sqlite3")
    calls = {"issue": [], "approve": [], "execute": [], "flatten": [], "readback": []}

    def issue(action, workspace):
        calls["issue"].append((dict(action), workspace))
        return {"approval_id": "apr-close-1"}

    def approve(record, action, workspace):
        calls["approve"].append((dict(record), dict(action), workspace))

    def issue_exec(ticket, trace):
        calls["execute"].append((dict(ticket), trace))
        return {"approval_id": "niblit-exec-apr-close1", "trace_id": trace}

    def flatten(body):
        calls["flatten"].append(dict(body))
        return _flatten_result(overrides.get("closed", True))

    def readback(symbol, ticket):
        calls["readback"].append((symbol, ticket))
        return overrides.get("readback", _readback_flat)(symbol, ticket)

    kwargs = {
        "execution_id": "demo-abc123", "idempotency_key": "close-key-0001",
        "execution_ledger": executions, "close_ledger": closes,
        "adapter_get": overrides.get("adapter", _adapter()),
        "readback": readback, "issue_approval": issue,
        "approve_and_consume": approve, "issue_executor_approval": issue_exec,
        "flatten": flatten,
    }
    kwargs.update({k: v for k, v in overrides.items()
                   if k not in {"adapter", "readback", "closed"}})
    return calls, closes, executions, kwargs


def test_demo_close_binds_exact_ticket_under_opening_trace_and_reads_flat(tmp_path):
    calls, closes, _executions, kwargs = _run(tmp_path)
    result = demo_close.execute_demo_close(**kwargs)
    assert result["status"] == "closed"
    assert result["duplicate"] is False
    assert result["execution_id"] == "demo-abc123"
    assert result["position_ticket"] == TICKET
    assert result["trace_id"] == TRACE
    assert result["closed"] is True
    assert result["position_state"] == "flat"
    assert result["readback_verified"] is True
    assert result["readback_remaining_count"] == 0
    assert result["fill"]["price"] == 1.0685
    assert result["approved_ticket"] == {
        "symbol": "EURUSDM", "side": "sell", "volume": 0.01,
        "price": 1.0685, "sl": None, "tp": None,
        "executing_identity": IDENTITY,
    }
    assert calls["flatten"][0]["symbol"] == "EURUSDm"
    assert calls["execute"] == [(result["approved_ticket"], TRACE)]
    body = calls["flatten"][0]
    assert body["approval_id"] == "niblit-exec-apr-close1"
    assert body["trace_id"] == TRACE
    assert body["ticket"] == result["approved_ticket"]
    assert body["position_ticket"] == TICKET
    assert body["position_type"] == 0
    assert body["volume"] == 0.01
    assert calls["readback"] == [("EURUSDm", TICKET)]
    assert result["ledger"]["seq"] == 1
    assert closes.verify_chain()["ok"] is True
    assert closes.verify_chain()["entries"] == 1

    again = demo_close.execute_demo_close(**{**kwargs, "idempotency_key": "close-key-0002"})
    assert again["duplicate"] is True
    assert again["close_id"] == result["close_id"]
    assert len(calls["flatten"]) == 1 and len(calls["execute"]) == 1
    assert closes.verify_chain()["entries"] == 1
    recent = closes.recent(5)
    assert recent[0]["status"] == "closed"
    assert recent[0]["readback_verified"] is True
    assert recent[0]["side"] == "sell"


def test_demo_close_resolves_open_execution_by_position_ticket(tmp_path):
    calls, _closes, _executions, kwargs = _run(tmp_path)
    kwargs.pop("execution_id")
    kwargs["position_ticket"] = TICKET
    result = demo_close.execute_demo_close(**kwargs)
    assert result["status"] == "closed"
    assert result["execution_id"] == "demo-abc123"
    assert calls["flatten"][0]["trace_id"] == TRACE


def test_demo_close_refuses_wrong_account_and_records_one_failed_attempt(tmp_path):
    calls, closes, _executions, kwargs = _run(
        tmp_path, adapter=_adapter(classification="LIVE")
    )
    with pytest.raises(DemoCloseError) as raised:
        demo_close.execute_demo_close(**kwargs)
    assert raised.value.code == "account_class_mismatch"
    assert raised.value.close_id
    assert raised.value.close["status"] == "refused"
    assert calls["flatten"] == [] and calls["readback"] == []
    assert closes.verify_chain()["entries"] == 1
    with pytest.raises(DemoCloseError) as retried:
        demo_close.execute_demo_close(**{**kwargs, "idempotency_key": "close-key-0003"})
    assert retried.value.code == "already_attempted"
    assert len(calls["flatten"]) == 0


def test_demo_close_flat_readback_must_match_demo_account(tmp_path):
    calls, closes, _executions, kwargs = _run(tmp_path)

    def wrong_account(symbol, ticket):
        data = _readback_flat(symbol, ticket)
        data["account_identity"] = "different"
        return data

    kwargs["readback"] = wrong_account
    result = demo_close.execute_demo_close(**kwargs)
    assert result["status"] == "closed"
    assert result["readback_verified"] is False
    assert result["position_state"] == "flat"
    assert closes.verify_chain()["entries"] == 1


def test_close_mutation_and_desk_proxy_allowlist():
    assert "demo.position.close" in executor_api.ALLOWED_MUTATIONS
    assert trading_desk.paper_action_allowed("GET", "demo-closes")
    assert trading_desk.paper_action_allowed("GET", "demo-closes/close-abc")
    assert trading_desk.paper_action_allowed("POST", "demo-close")
    assert not trading_desk.paper_action_allowed("POST", "demo-closes/close-abc")
