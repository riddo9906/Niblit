from __future__ import annotations

import importlib.util
import os
import sys
import types
from types import SimpleNamespace
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]
ADAPTER_PATH = ROOT / "services" / "mt5_adapter" / "app.py"


@pytest.fixture
def adapter(monkeypatch):
    fake = types.ModuleType("MetaTrader5")
    for name, value in {
        "TIMEFRAME_M1": 1, "TIMEFRAME_M5": 5, "TIMEFRAME_M15": 15,
        "TIMEFRAME_M30": 30, "TIMEFRAME_H1": 60, "TIMEFRAME_H4": 240,
        "TIMEFRAME_D1": 1440, "TIMEFRAME_W1": 10080,
        "ACCOUNT_TRADE_MODE_DEMO": 0, "ACCOUNT_TRADE_MODE_REAL": 2,
        "ACCOUNT_TRADE_MODE_CONTEST": 1, "POSITION_TYPE_BUY": 0,
    }.items():
        setattr(fake, name, value)
    monkeypatch.setitem(sys.modules, "MetaTrader5", fake)
    spec = importlib.util.spec_from_file_location("niblit_mt5_adapter_test_module", ADAPTER_PATH)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module, fake


def test_adapter_exposes_no_mutation_routes(adapter):
    module, _ = adapter
    assert set(module.POST_ROUTES) == {"/v1/order/check"}
    assert "/v1/order/send" not in module.POST_ROUTES
    assert "/v1/position/modify" not in module.POST_ROUTES
    assert "/v1/position/close" not in module.POST_ROUTES


def test_protected_position_and_order_are_filtered(adapter):
    module, fake = adapter
    from types import SimpleNamespace

    fake.positions_get = lambda: [
        SimpleNamespace(ticket=622748453, symbol="PROTECTED", type=0, volume=0.1, price_open=1.0, price_current=1.0, profit=0.0, sl=0.0, tp=0.0, time=1, magic=1),
        SimpleNamespace(ticket=1001, symbol="SAFE", type=0, volume=0.1, price_open=1.0, price_current=1.0, profit=0.0, sl=0.0, tp=0.0, time=1, magic=1),
    ]
    fake.orders_get = lambda: [
        SimpleNamespace(ticket=622748453, symbol="PROTECTED", type=0,
                        volume_current=0.1, volume_initial=0.1, price_open=1.0,
                        sl=0.0, tp=0.0, magic=1, comment="", time_setup=1, state=1),
        SimpleNamespace(ticket=1002, symbol="SAFE", type=0,
                        volume_current=0.1, volume_initial=0.1, price_open=1.0,
                        sl=0.0, tp=0.0, magic=1, comment="", time_setup=1, state=1),
    ]
    assert [row["ticket"] for row in module._positions()] == [1001]
    assert [row["ticket"] for row in module._orders()] == [1002]


def test_account_projection_has_no_broker_identity_or_credentials(adapter, monkeypatch):
    module, fake = adapter
    from types import SimpleNamespace

    account = SimpleNamespace(
        trade_mode=0, currency="USD", balance=10000.0, equity=10001.0,
        margin=0.0, margin_free=10001.0, leverage=100,
        trade_allowed=True, login=12345678, server="private-server",
        company="private-company",
    )
    terminal = SimpleNamespace(connected=True)
    monkeypatch.setattr(module, "_ensure_connected", lambda: terminal)
    monkeypatch.setattr(module, "_account", lambda: account)
    result = module.h_account({})
    assert result["classification"] == "DEMO"
    assert result["trade_mode"] == 0
    assert result["backend_default"] == "paper"
    assert result["dispatched"] is False
    assert result["server"] is None and result["company"] is None
    assert not ({"login", "password", "terminal_path"} & set(result))


def test_loopback_host_alone_does_not_authorize(adapter, monkeypatch):
    module, _ = adapter
    monkeypatch.setenv("NIBLIT_MT5_CORE_PID", "732")
    monkeypatch.setenv("NIBLIT_MT5_CORE_EXECUTABLE", r"C:\Python314\python.exe")
    monkeypatch.setattr(module, "_tcp_peer_pid", lambda *_: 999)
    monkeypatch.setattr(module, "_process_image", lambda _pid: r"C:\Python314\python.exe")

    class FakeHandler:
        headers = {"Host": "127.0.0.1:8793"}
        client_address = ("127.0.0.1", 51000)
        server = SimpleNamespace(server_port=8793)

        def _send(self, status, body):
            self.sent = (status, body)

    handler = FakeHandler()
    assert module.Handler._guard(handler) is False
    assert handler.sent[0] == 403
    assert handler.sent[1]["error"] == "core_process_identity_required"


def test_only_expected_core_process_identity_is_authorized(adapter, monkeypatch):
    module, _ = adapter
    monkeypatch.setenv("NIBLIT_MT5_CORE_PID", "732")
    monkeypatch.setenv("NIBLIT_MT5_CORE_EXECUTABLE", r"C:\Python314\python.exe")
    monkeypatch.setattr(module, "_tcp_peer_pid", lambda *_: 732)
    monkeypatch.setattr(module, "_process_image", lambda _pid: r"C:\Python314\python.exe")

    class FakeHandler:
        headers = {"Host": "127.0.0.1:8793"}
        client_address = ("127.0.0.1", 51000)
        server = types.SimpleNamespace(server_port=8793)

        def _send(self, status, body):
            self.sent = (status, body)

    assert module.Handler._guard(FakeHandler()) is True


def test_missing_core_identity_configuration_fails_closed(adapter, monkeypatch):
    module, _ = adapter
    monkeypatch.delenv("NIBLIT_MT5_CORE_PID", raising=False)
    monkeypatch.setattr(module, "_tcp_peer_pid", lambda *_: 732)
    monkeypatch.setattr(module, "_process_image", lambda _pid: r"C:\Python314\python.exe")

    class FakeHandler:
        headers = {"Host": "127.0.0.1:8793"}
        client_address = ("127.0.0.1", 51000)
        server = types.SimpleNamespace(server_port=8793)

        def _send(self, status, body):
            self.sent = (status, body)

    handler = FakeHandler()
    assert module.Handler._guard(handler) is False
    assert handler.sent[0] == 403
    assert handler.sent[1]["error"] == "core_process_identity_required"


def test_adapter_relearns_core_pid_after_core_restart(adapter, monkeypatch):
    module, _ = adapter
    monkeypatch.setenv("NIBLIT_MT5_CORE_PID", "732")
    monkeypatch.setenv("NIBLIT_MT5_CORE_EXECUTABLE", r"C:\Python314\python.exe")
    monkeypatch.setenv("NIBLIT_CORE_URL", "http://127.0.0.1:8801")
    seen = []

    def fetch(url):
        seen.append(url)
        return 911

    monkeypatch.setattr(module, "_fetch_core_process_id", fetch)
    monkeypatch.setattr(module, "_tcp_peer_pid", lambda *_: 911)
    monkeypatch.setattr(module, "_process_image", lambda _pid: r"C:\Python314\python.exe")

    class FakeHandler:
        headers = {"Host": "127.0.0.1:8793"}
        client_address = ("127.0.0.1", 51000)
        server = types.SimpleNamespace(server_port=8793)

        def _send(self, status, body):
            self.sent = (status, body)

    handler = FakeHandler()
    assert module.Handler._guard(handler) is True
    assert os.environ["NIBLIT_MT5_CORE_PID"] == "911"
    assert seen == ["http://127.0.0.1:8801/health"]

    # The next request uses the learned pid directly with no extra health probe.
    assert module.Handler._is_core_peer(handler) is True
    assert seen == ["http://127.0.0.1:8801/health"]


def test_adapter_rejects_pid_not_confirmed_by_core_health(adapter, monkeypatch):
    module, _ = adapter
    monkeypatch.setenv("NIBLIT_MT5_CORE_PID", "732")
    monkeypatch.setenv("NIBLIT_MT5_CORE_EXECUTABLE", r"C:\Python314\python.exe")
    monkeypatch.setenv("NIBLIT_CORE_URL", "http://127.0.0.1:8801")
    monkeypatch.setattr(module, "_fetch_core_process_id", lambda _url: 123)
    monkeypatch.setattr(module, "_tcp_peer_pid", lambda *_: 911)
    monkeypatch.setattr(module, "_process_image", lambda _pid: r"C:\Python314\python.exe")

    class FakeHandler:
        headers = {"Host": "127.0.0.1:8793"}
        client_address = ("127.0.0.1", 51000)
        server = types.SimpleNamespace(server_port=8793)

        def _send(self, status, body):
            self.sent = (status, body)

    handler = FakeHandler()
    assert module.Handler._guard(handler) is False
    assert handler.sent[0] == 403
    assert handler.sent[1]["error"] == "core_process_identity_required"
    assert os.environ["NIBLIT_MT5_CORE_PID"] == "732"

