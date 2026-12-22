import time
from pathlib import Path
from types import SimpleNamespace

from modules.chart_views import ChartView


def _clock_view(tmp_path, now):
    scope = "mt5-identity"
    folder = tmp_path / "Files/NiblitCharts"
    folder.mkdir(parents=True)
    account = SimpleNamespace()
    terminal = SimpleNamespace(commondata_path=tmp_path)
    mt5 = SimpleNamespace(
        connect=lambda: (None, account, terminal),
        identity=lambda _account: "identity",
        snapshot=lambda symbol: {
            "connected": True,
            "symbol": symbol,
            "account": {"identity": "identity", "server": "Example-Demo", "mode": "demo"},
            "quote": {"fresh": True},
            "candles": [
                {
                    "timestamp": now - 600,
                    "open": 1.0,
                    "high": 1.1,
                    "low": 0.9,
                    "close": 1.05,
                    "volume": 10,
                }
            ],
        },
    )
    view = ChartView(None, mt5, None)
    native = {"symbol": "EURUSD", "account": {"identity": "identity"}}
    return view, native, folder / f"clock_EURUSD_{scope}.tsv"


def test_native_clock_unverified_has_explicit_trust_source(tmp_path):
    now = int(time.time())
    view, native, _clock = _clock_view(tmp_path, now)
    mapping = view.native_clock(native)
    assert mapping["verified"] is False
    assert mapping["trust_source"] == "broker_clock_unverified"
    assert mapping["reason"]


def test_native_clock_verified_only_after_two_real_receipts(tmp_path, monkeypatch):
    now = int(time.time())
    view, native, clock = _clock_view(tmp_path, now)
    scope = "mt5-identity"
    clock.write_text(f"NIBLIT_CLOCK_V1\tEURUSD\t{scope}\t{now + 7200}\t{now}\t{now + 7200}")
    first = view.native_clock(native)
    assert first["verified"] is False
    assert first["trust_source"] == "broker_clock_unverified"
    monkeypatch.setattr("modules.chart_views.time.time", lambda: now + 6)
    clock.write_text(f"NIBLIT_CLOCK_V1\tEURUSD\t{scope}\t{now + 7206}\t{now + 6}\t{now + 7206}")
    second = view.native_clock(native)
    assert second["verified"] is True
    assert second["trust_source"] == "native_indicator_clock_receipts"
    assert second["basis"]
    assert second["offset_seconds"] == 7200


def test_mt5_snapshot_keeps_unverified_mapping_and_refuses_analysis(tmp_path):
    now = int(time.time())
    view, _native, _clock = _clock_view(tmp_path, now)
    view.core_analysis = lambda _observation: (_ for _ in ()).throw(
        AssertionError("analysis must not run on unverified bar timestamps")
    )
    result = view.snapshot("mt5", "EURUSD", "5m")
    mapping = result["market"]["time_mapping"]
    assert mapping["verified"] is False
    assert mapping["trust_source"] == "broker_clock_unverified"
    assert mapping["reason"]
    assert result["market"]["fresh"] is False
    assert result["annotations"]["state"] == "native_time_mapping_unverified"
    assert result["execution_authorized"] is False
