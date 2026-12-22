import json

import pytest

from modules.core_trading_sessions import parse_configured_mt5_accounts


def test_known_accounts_without_broker_parse():
    raw = json.dumps([
        {"login": "486129611", "server": "Exness-MT5Trial10", "environment": "demo"},
        {"login": "201150968", "server": "Headway-Real", "environment": "live"},
    ])
    accounts = parse_configured_mt5_accounts(raw)
    assert len(accounts) == 2
    assert accounts[0]["login"] == "486129611"
    assert accounts[0]["broker"] == "Exness-MT5Trial10"
    assert accounts[0]["environment"] == "demo"
    assert len(accounts[0]["identity"]) == 16


def test_known_accounts_custom_broker_is_kept():
    raw = json.dumps([
        {"login": "12345678", "server": "Example-Demo", "environment": "demo", "broker": "Example"},
    ])
    assert parse_configured_mt5_accounts(raw)[0]["broker"] == "Example"


def test_invalid_known_account_is_refused():
    raw = json.dumps([{"login": "not-a-login", "server": "X", "environment": "demo"}])
    with pytest.raises(ValueError, match="Invalid configured MT5 account metadata"):
        parse_configured_mt5_accounts(raw)
