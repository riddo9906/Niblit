from __future__ import annotations

import os

import httpx
import pytest


pytestmark = pytest.mark.skipif(
    os.getenv("NIBLIT_RUN_MT5_ADAPTER_INTEGRATION") != "1",
    reason="requires the running, locally authorized Core and MT5 adapter",
)

ADAPTER = "http://127.0.0.1:8793"
CORE = "http://127.0.0.1:8801"


def test_adapter_rejects_non_core_process():
    response = httpx.get(f"{ADAPTER}/v1/account", timeout=5, trust_env=False)
    assert response.status_code in (401, 403)


def test_core_reads_sanitized_demo_account_from_adapter():
    response = httpx.get(f"{CORE}/api/venues/mt5/account", timeout=15, trust_env=False)
    assert response.status_code == 200
    account = response.json()
    assert account["classification"] == "DEMO"
    assert account["trade_mode"] == 0
    assert account["connected"] is True
    assert account["backend_default"] == "paper"
    assert account["dispatched"] is False
    assert account.get("login") is None
    assert account.get("server") is None
    assert account.get("company") is None
    assert "terminal_path" not in account
    assert "password" not in account


def test_core_position_projection_excludes_protected_ticket():
    response = httpx.get(f"{CORE}/api/venues/mt5/positions", timeout=15, trust_env=False)
    assert response.status_code == 200
    payload = response.json()
    tickets = [int(row["ticket"]) for row in payload.get("positions", [])]
    assert 622748453 not in tickets
    assert payload.get("backend_default", "paper") == "paper"
    assert payload.get("dispatched", False) is False


def test_core_venue_overview_reports_demo_adapter_healthy():
    response = httpx.get(f"{CORE}/api/venues/overview", timeout=20, trust_env=False)
    assert response.status_code == 200
    mt5 = response.json()["venues"]["mt5"]
    assert mt5["status"] == "healthy"
    assert mt5["account_classification"] == "DEMO"
    assert mt5["environment"] == "DEMO"
    assert mt5["live_execution"] == "DISABLED"
