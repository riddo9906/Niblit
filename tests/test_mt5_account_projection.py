from modules.mt5_account_projection import CONTRACT, project_mt5_account


def test_projection_keeps_only_safe_account_fields():
    projected = project_mt5_account({
        "status": "ok",
        "classification": "DEMO",
        "connected": True,
        "currency": "USD",
        "balance": 1000.25,
        "equity": 1001.5,
        "margin_free": 900.0,
        "leverage": 100,
        "login": 12345678,
        "server": "private-broker-server",
        "terminal_path": "D:/private/terminal.exe",
        "positions": [{"ticket": 622748453, "profit": 999999}],
        "orders": [{"ticket": 42}],
    })

    assert projected["contract"] == CONTRACT
    assert projected["classification"] == "DEMO"
    assert projected["positions_read"] is False
    assert projected["balance"] == 1000.25
    assert projected["equity"] == 1001.5
    assert projected["margin_free"] == 900.0
    assert projected["currency"] == "USD"
    assert projected["leverage"] == 100
    assert not ({"login", "server", "terminal_path", "positions", "orders"} & projected.keys())
    assert "622748453" not in repr(projected)


def test_projection_fails_closed_on_bad_numbers_and_unknown_mode():
    projected = project_mt5_account({
        "classification": "unexpected",
        "balance": float("nan"),
        "equity": float("inf"),
        "margin_free": True,
        "leverage": -10,
    })
    assert projected["classification"] == "UNKNOWN"
    assert "balance" not in projected
    assert "equity" not in projected
    assert "margin_free" not in projected
    assert "leverage" not in projected


def test_projection_preserves_unavailable_state_without_identifiers():
    projected = project_mt5_account({
        "status": "unavailable",
        "error": "adapter offline",
        "login": "must-not-escape",
        "positions": [{"ticket": 622748453}],
    })
    assert projected["status"] == "unavailable"
    assert projected["positions_read"] is False
    assert "login" not in projected
    assert "positions" not in projected
    assert "622748453" not in repr(projected)
