from __future__ import annotations

import json

import pytest

from modules import demo_execution, trade_path
from modules.demo_execution import DemoExecutionError, DemoExecutionLedger
from modules.paper_loop import PaperRunLedger


def _record_open(ledger, *, run_id="paper-open-0001", position_id="pos-abc123",
                 key="paper-open-key-001", side="long", volume=0.01,
                 stop_loss=1.06804, take_profit=1.06954):
    payload = {
        "contract": "niblit.paper-loop/1",
        "operation": "open",
        "run_id": run_id,
        "status": "open",
        "mode": "paper",
        "live": False,
        "symbol": "EURUSDm",
        "timeframe": "5m",
        "request": {
            "operation": "open", "symbol": "EURUSDm", "timeframe": "5m",
            "side": side, "volume": volume, "stop_loss": stop_loss,
            "take_profit": take_profit, "idempotency_key": key,
        },
        "result": {
            "position_id": position_id, "symbol": "EURUSDm", "side": side,
            "volume": volume, "stop_loss": stop_loss, "take_profit": take_profit,
            "position_status": "open", "fill_price": 1.06854,
        },
    }
    stored, _created = ledger.record(
        run_id=run_id, idempotency_key=key, request_sha256="a" * 64,
        symbol="EURUSDm", timeframe="5m", status="open", payload=payload,
    )
    return stored


def _record_close(ledger, *, run_id="paper-close-0001", position_id="pos-closed-001",
                  key="paper-close-key-001"):
    payload = {
        "contract": "niblit.paper-loop/1",
        "operation": "close",
        "run_id": run_id,
        "status": "closed",
        "symbol": "EURUSDm",
        "timeframe": "5m",
        "request": {"operation": "close", "position_id": position_id, "idempotency_key": key},
        "result": {"position_id": position_id, "position_status": "closed",
                   "close_reason": "operator_close"},
    }
    stored, _created = ledger.record(
        run_id=run_id, idempotency_key=key, request_sha256="b" * 64,
        symbol="EURUSDm", timeframe="5m", status="closed", payload=payload,
    )
    return stored


def _preview_result(ticket_id="ticket-demo-1", digest="d" * 64):
    return {
        "ticket": ticket_id, "ticket_id": ticket_id, "action_digest": digest,
        "approval_id": "niblit-apr-demo1", "approval_required": False,
        "environment": "demo", "single_use": True,
        "preview": {
            "symbol": "EURUSDm", "side": "buy", "lots": 0.01,
            "current_price": 1.06854, "stop_loss": 1.06804, "take_profit": 1.06954,
            "protection": {"method": "ATR", "stop_loss": 1.06804,
                           "take_profit": 1.06954,
                           "explicit": {"stop_loss": True, "take_profit": True}},
        },
    }


def _dispatch_result(position_ticket=555):
    return {
        "ok": True, "dispatched": True, "environment": "demo",
        "ticket_id": "ticket-demo-1", "approval_id": "niblit-apr-demo1",
        "action_digest": "d" * 64, "approval_consumed": True,
        "single_use": True, "actor": "niblit.demo-execution",
        "core_approval": {"approval_id": "niblit-exec-apr-demo1"},
        "trace_id": "trace-demo-1", "execution_lease_id": "lease-demo-1",
        "executor_identity": "mt5-trade:test",
        "fill": {"ticket": 666, "order": 555, "volume": 0.01, "price": 1.06854},
        "position": {"ticket": position_ticket, "symbol": "EURUSDm", "volume": 0.01,
                     "sl": 1.06804, "tp": 1.06954, "type": 0},
        "positions_after": [{"ticket": position_ticket, "symbol": "EURUSDm",
                             "volume": 0.01, "sl": 1.06804, "tp": 1.06954}],
        "broker_response": {"retcode": 10009, "order": 555, "deal": 666,
                            "volume": 0.01, "ok": True},
        "protection": {"stop_loss": 1.06804, "take_profit": 1.06954,
                       "verified_on_position": True},
    }


def _readback_result(ticket=555):
    return {
        "ok": True, "source": "mt5_bridge_positions_readback", "checked_at": 9.0,
        "account_identity": "0af8e5b637563fd5", "environment": "demo",
        "terminal_connected": True, "symbol": "EURUSDm", "position_ticket": ticket,
        "positions": [{"ticket": ticket, "symbol": "EURUSDm", "type": 0,
                       "volume": 0.01, "price_open": 1.06854,
                       "price_current": 1.06856, "sl": 1.06804, "tp": 1.06954}],
        "matched_positions": [{"ticket": ticket, "symbol": "EURUSDm", "type": 0,
                               "volume": 0.01, "price_open": 1.06854,
                               "price_current": 1.06856, "sl": 1.06804, "tp": 1.06954}],
        "matched_count": 1,
        "quote": {"symbol": "EURUSDm", "bid": 1.0685, "ask": 1.06856, "fresh": True},
    }


def test_paper_position_executes_demo_order_and_reads_it_back(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper)
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")
    previews, confirms, readbacks = [], [], []

    def previewer(order):
        previews.append(dict(order))
        return _preview_result()

    def confirmer(ticket_id, *, expected_action_digest, approve=False, actor="local-operator"):
        confirms.append({"ticket_id": ticket_id, "digest": expected_action_digest,
                         "approve": approve, "actor": actor})
        return _dispatch_result()

    def readback(symbol, ticket):
        readbacks.append((symbol, ticket))
        return _readback_result(ticket)

    result = demo_execution.execute_paper_demo(
        position_id="pos-abc123", idempotency_key="demo-exec-key-001",
        actor="local-operator", ledger=paper, execution_ledger=executions,
        previewer=previewer, confirmer=confirmer, readback=readback,
    )
    assert result["status"] == "dispatched"
    assert result["duplicate"] is False
    assert result["paper_position_id"] == "pos-abc123"
    assert result["paper_run_id"] == "paper-open-0001"
    assert result["ticket_id"] == "ticket-demo-1"
    assert result["trace_id"] == "trace-demo-1"
    assert result["core_approval"]["approval_id"] == "niblit-exec-apr-demo1"
    assert result["approval_consumed"] is True
    assert result["fill"]["ticket"] == 666
    assert result["position"]["ticket"] == 555
    assert result["readback_verified"] is True
    assert result["readback"]["matched_count"] == 1
    assert result["error"] is None
    assert result["ledger"]["seq"] == 1
    assert previews == [{"environment": "demo", "symbol": "EURUSDm",
                         "side": "buy", "volume": 0.01,
                         "stop_loss": 1.06804, "take_profit": 1.06954}]
    assert confirms == [{"ticket_id": "ticket-demo-1", "digest": "d" * 64,
                        "approve": False, "actor": "local-operator"}]
    assert readbacks == [("EURUSDm", 555)]
    assert executions.verify_chain() == {
        "ok": True, "entries": 1,
        "head": executions.get(result["execution_id"])["ledger"]["entry_hash"],
        "broken_at": None,
    }
    recent = executions.recent(10)
    assert len(recent) == 1
    assert recent[0]["status"] == "dispatched"
    assert recent[0]["readback_verified"] is True

    again = demo_execution.execute_paper_demo(
        position_id="pos-abc123", idempotency_key="demo-exec-key-002",
        ledger=paper, execution_ledger=executions,
        previewer=previewer, confirmer=confirmer, readback=readback,
    )
    assert again["duplicate"] is True
    assert again["execution_id"] == result["execution_id"]
    assert len(previews) == 1 and len(confirms) == 1 and len(readbacks) == 1
    assert executions.verify_chain()["entries"] == 1


def test_short_paper_side_maps_to_sell_and_accepts_run_id(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0002", position_id="pos-short-001",
                 key="paper-open-key-002", side="short")
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")
    seen = {}

    def previewer(order):
        seen["order"] = dict(order)
        return _preview_result()

    def confirmer(ticket_id, *, expected_action_digest, approve=False, actor="local-operator"):
        return _dispatch_result(position_ticket=777)

    def readback(symbol, ticket):
        seen["readback"] = (symbol, ticket)
        return _readback_result(777)

    result = demo_execution.execute_paper_demo(
        paper_run_id="paper-open-0002", idempotency_key="demo-exec-key-003",
        ledger=paper, execution_ledger=executions,
        previewer=previewer, confirmer=confirmer, readback=readback,
    )
    assert result["status"] == "dispatched"
    assert seen["order"]["side"] == "sell"
    assert seen["order"]["volume"] == 0.01
    assert seen["readback"] == ("EURUSDm", 777)


def test_closed_or_unknown_paper_position_is_refused_before_claim(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0003", position_id="pos-closed-001",
                 key="paper-open-key-003")
    _record_close(paper)
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")

    def previewer(order):
        raise AssertionError("closed paper position must not reach preview")

    with pytest.raises(DemoExecutionError) as raised:
        demo_execution.execute_paper_demo(
            position_id="pos-closed-001", idempotency_key="demo-exec-key-004",
            ledger=paper, execution_ledger=executions, previewer=previewer,
        )
    assert raised.value.code == "paper_position_closed"
    assert raised.value.status_code == 409
    assert executions.get_claim("pos-closed-001") is None
    assert executions.verify_chain()["entries"] == 0

    with pytest.raises(DemoExecutionError) as missing:
        demo_execution.execute_paper_demo(
            position_id="pos-unknown-999", idempotency_key="demo-exec-key-005",
            ledger=paper, execution_ledger=executions, previewer=previewer,
        )
    assert missing.value.code == "paper_position_not_found"
    assert missing.value.status_code == 404


def test_trade_path_refusal_is_recorded_once_and_never_retried(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0004", position_id="pos-refuse-001",
                 key="paper-open-key-004")
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")
    calls = {"preview": 0, "confirm": 0}

    def previewer(order):
        calls["preview"] += 1
        raise trade_path.TradePathError("adapter_unavailable", "MT5 adapter unreachable", 503)

    def confirmer(*args, **kwargs):
        calls["confirm"] += 1
        raise AssertionError("preview failed, confirm must not run")

    with pytest.raises(DemoExecutionError) as raised:
        demo_execution.execute_paper_demo(
            position_id="pos-refuse-001", idempotency_key="demo-exec-key-006",
            ledger=paper, execution_ledger=executions,
            previewer=previewer, confirmer=confirmer,
        )
    assert raised.value.code == "adapter_unavailable"
    assert raised.value.status_code == 503
    assert raised.value.execution_id
    assert calls == {"preview": 1, "confirm": 0}
    stored = executions.get_by_position("pos-refuse-001")
    assert stored["payload"]["status"] == "refused"
    assert stored["payload"]["error"]["code"] == "adapter_unavailable"
    assert stored["payload"]["readback_verified"] is False
    assert executions.verify_chain()["ok"] is True

    with pytest.raises(DemoExecutionError) as again:
        demo_execution.execute_paper_demo(
            position_id="pos-refuse-001", idempotency_key="demo-exec-key-007",
            ledger=paper, execution_ledger=executions,
            previewer=previewer, confirmer=confirmer,
        )
    assert again.value.code == "already_attempted"
    assert again.value.execution["execution_id"] == raised.value.execution_id
    assert calls == {"preview": 1, "confirm": 0}
    assert executions.verify_chain()["entries"] == 1


def test_readback_failure_keeps_confirmed_dispatch_and_marks_it_unverified(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0005", position_id="pos-noreadback-001",
                 key="paper-open-key-005")
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")

    def previewer(order):
        return _preview_result()

    def confirmer(ticket_id, *, expected_action_digest, approve=False, actor="local-operator"):
        return _dispatch_result()

    def readback(symbol, ticket):
        raise RuntimeError("MT5 readback disconnected")

    result = demo_execution.execute_paper_demo(
        position_id="pos-noreadback-001", idempotency_key="demo-exec-key-008",
        ledger=paper, execution_ledger=executions,
        previewer=previewer, confirmer=confirmer, readback=readback,
    )
    assert result["status"] == "dispatched"
    assert result["fill"]["ticket"] == 666
    assert result["position"]["ticket"] == 555
    assert result["readback_verified"] is False
    assert result["readback"]["ok"] is False
    assert "MT5 readback disconnected" in result["readback"]["error"]
    assert result["error"] is None
    assert executions.verify_chain()["ok"] is True


def test_claim_in_progress_blocks_a_second_broker_call(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0006", position_id="pos-claim-001",
                 key="paper-open-key-006")
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")
    executions.claim(paper_position_id="pos-claim-001", execution_id="demo-running-1",
                     idempotency_key="demo-exec-key-009")

    def previewer(order):
        raise AssertionError("in-progress claim must block preview")

    with pytest.raises(DemoExecutionError) as raised:
        demo_execution.execute_paper_demo(
            position_id="pos-claim-001", idempotency_key="demo-exec-key-010",
            ledger=paper, execution_ledger=executions, previewer=previewer,
        )
    assert raised.value.code == "execution_in_progress"
    assert raised.value.status_code == 409
    assert raised.value.execution_id == "demo-running-1"


def test_real_trade_path_nested_execution_fields_are_surfaced(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0009", position_id="pos-nested-001",
                 key="paper-open-key-009")
    executions = DemoExecutionLedger(tmp_path / "demo_executions.sqlite3")
    nested = _dispatch_result()
    inner = {
        "execution_lease_id": "lease-real-1", "executor_identity": "mt5-trade:real",
        "fill": nested["fill"], "position": nested["position"],
        "positions_after": nested["positions_after"], "protection": nested["protection"],
        "broker_response": nested["broker_response"],
    }
    outer = {
        "ok": True, "dispatched": True, "trace_id": "trace-demo-1",
        "approval_consumed": True, "core_approval": nested["core_approval"],
        "execution": inner,
    }

    def previewer(order):
        return _preview_result()

    def confirmer(ticket_id, *, expected_action_digest, approve=False, actor="local-operator"):
        return outer

    def readback(symbol, ticket):
        return _readback_result(ticket)

    result = demo_execution.execute_paper_demo(
        position_id="pos-nested-001", idempotency_key="demo-exec-key-011",
        ledger=paper, execution_ledger=executions,
        previewer=previewer, confirmer=confirmer, readback=readback,
    )
    assert result["status"] == "dispatched"
    assert result["execution_lease_id"] == "lease-real-1"
    assert result["executor_identity"] == "mt5-trade:real"
    assert result["fill"]["ticket"] == 666
    assert result["position"]["ticket"] == 555
    assert result["protection"]["verified_on_position"] is True
    assert result["readback_verified"] is True


def test_paper_position_runs_filters_by_position_newest_first(tmp_path):
    paper = PaperRunLedger(tmp_path / "paper_runs.sqlite3")
    _record_open(paper, run_id="paper-open-0007", position_id="pos-list-001",
                 key="paper-open-key-007")
    _record_close(paper, run_id="paper-close-0007", position_id="pos-list-001",
                  key="paper-close-key-007")
    _record_open(paper, run_id="paper-open-0008", position_id="pos-other-001",
                 key="paper-open-key-008")
    runs = paper.position_runs("pos-list-001")
    assert [run["payload"]["run_id"] for run in runs] == [
        "paper-close-0007", "paper-open-0007",
    ]
    assert runs[0]["payload"]["status"] == "closed"
    assert runs[1]["payload"]["status"] == "open"
    assert paper.position_runs("") == []
    assert paper.position_runs("pos-missing-001") == []
