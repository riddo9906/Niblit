"""Portfolio risk: correlation invariants and exposure arithmetic."""

from __future__ import annotations

import math

import pytest

from modules import portfolio_risk as risk


def _series(values):
    return [float(value) for value in values]


def test_correlation_matrix_is_symmetric_with_unit_diagonal():
    # Two series with a known positive relationship plus an independent one.
    a = [0.01, -0.02, 0.015, 0.005, -0.01, 0.02, -0.015, 0.008, 0.004, -0.006,
         0.011, -0.003, 0.007, -0.012, 0.009, 0.002, -0.004, 0.013, -0.008, 0.006,
         0.001, -0.009, 0.012, -0.005, 0.003, 0.01, -0.011, 0.014, -0.002, 0.005,
         0.004, -0.007]
    b = [0.012, -0.018, 0.014, 0.004, -0.008, 0.019, -0.014, 0.007, 0.003, -0.005,
         0.01, -0.002, 0.006, -0.011, 0.008, 0.001, -0.003, 0.012, -0.007, 0.005,
         0.002, -0.008, 0.011, -0.004, 0.002, 0.009, -0.01, 0.013, -0.001, 0.004,
         0.003, -0.006]
    result = risk.correlation_matrix({"AAA": _series(a), "BBB": _series(b)})
    matrix = result["matrix"]
    assert len(matrix) == 2 and len(matrix[0]) == 2
    assert matrix[0][1] == pytest.approx(matrix[1][0])
    assert matrix[0][0] == 1.0 and matrix[1][1] == 1.0
    assert -1.0 <= matrix[0][1] <= 1.0
    assert result["observations"] == len(a)
    assert result["estimator"] == risk.CORRELATION_ESTIMATOR


def test_perfect_negative_correlation_is_minus_one():
    a = [0.01, -0.01, 0.02, -0.02, 0.03, -0.03] * 5
    b = [-value for value in a]
    result = risk.correlation_matrix({"AAA": a, "BBB": b})
    assert result["matrix"][0][1] == pytest.approx(-1.0)


def test_reference_pearson_value_matches_closed_form():
    xs = [1.0, 2.0, 3.0, 4.0, 5.0]
    ys = [2.0, 4.0, 5.0, 4.0, 5.0]
    # sxy = 6, sxx = 10, syy = 6 -> rho = 6 / sqrt(60)
    assert risk.pearson(xs, ys) == pytest.approx(6 / math.sqrt(60), rel=1e-12)


def test_insufficient_observations_are_refused():
    with pytest.raises(risk.InsufficientObservations):
        risk.correlation_matrix({"AAA": [0.01, 0.02], "BBB": [0.02, 0.01]},
                                minimum_observations=30)


def test_constant_series_has_no_defined_correlation():
    with pytest.raises(risk.ConstantSeries):
        risk.correlation_matrix({"AAA": [0.0] * 40, "BBB": [0.01] * 40})


def test_misaligned_series_are_refused_rather_than_truncated():
    with pytest.raises(risk.RiskInputError):
        risk.correlation_matrix({"AAA": [0.01] * 40, "BBB": [0.01] * 39})


def test_returns_from_prices_rejects_non_positive_prices():
    with pytest.raises(risk.RiskInputError):
        risk.returns_from_prices({"AAA": [1.0, 0.0, 1.0]}, minimum_observations=1)


def test_covariance_scales_correlation_by_volatility():
    correlation = {"instruments": ["AAA", "BBB"], "matrix": [[1.0, 0.5], [0.5, 1.0]]}
    covariance = risk.covariance_matrix(correlation, {"AAA": 0.2, "BBB": 0.1})
    assert covariance[0][0] == pytest.approx(0.04)
    assert covariance[1][1] == pytest.approx(0.01)
    assert covariance[0][1] == pytest.approx(0.01)


def test_portfolio_variance_matches_hand_calculation():
    weights = [0.5, 0.5]
    covariance = [[0.04, 0.01], [0.01, 0.01]]
    # w^T S w = .25*.04 + 2*.25*.01 + .25*.01 = .01 + .005 + .0025
    assert risk.portfolio_variance(weights, covariance) == pytest.approx(0.0175)
    assert math.sqrt(risk.portfolio_variance(weights, covariance)) == pytest.approx(
        math.sqrt(0.0175))


def test_exposure_aggregates_instrument_currency_and_strategy():
    positions = [
        {"position_id": "p1", "symbol": "EURUSD", "side": "buy", "volume": 2,
         "strategy_id": "s1"},
        {"position_id": "p2", "symbol": "EURUSD", "side": "sell", "volume": 1,
         "strategy_id": "s2"},
        {"position_id": "p3", "symbol": "XAUUSD", "side": "buy", "volume": 1,
         "strategy_id": "s1"},
    ]
    metadata = {
        "EURUSD": {"contract_size": 100_000, "quote_currency": "USD", "asset_class": "forex"},
        "XAUUSD": {"contract_size": 100, "quote_currency": "USD", "asset_class": "metal"},
    }
    report = risk.exposure_report(
        positions, instrument_metadata=metadata,
        prices={"EURUSD": 1.10, "XAUUSD": 2000.0},
        currency_rates={"USD": 1.0}, equity=50_000.0,
        max_position_notional=150_000.0,
    )
    # long 2 lots vs short 1 lot nets to +1 lot; notional is volume * contract * price.
    assert report["per_instrument"]["EURUSD"] == pytest.approx(110_000.0)
    assert report["per_instrument"]["XAUUSD"] == pytest.approx(200_000.0)
    assert report["gross_notional"] == pytest.approx(220_000 + 110_000 + 200_000)
    assert report["net_notional"] == pytest.approx(220_000 - 110_000 + 200_000)
    assert report["leverage"] == pytest.approx(530_000 / 50_000)
    assert report["per_strategy"]["s1"] == pytest.approx(420_000.0)
    assert report["per_strategy"]["s2"] == pytest.approx(-110_000.0)
    assert [breach["instrument"] for breach in report["breaches"]] == ["XAUUSD"]
    assert 0.0 < report["concentration"]["by_instrument"] <= 1.0


def test_exposure_refuses_a_position_without_a_price():
    with pytest.raises(risk.RiskInputError):
        risk.exposure_report(
            [{"symbol": "EURUSD", "volume": 1, "side": "buy"}],
            instrument_metadata={"EURUSD": {"contract_size": 100_000}},
            prices={}, currency_rates={"USD": 1.0})


def test_exposure_applies_currency_conversion():
    report = risk.exposure_report(
        [{"symbol": "DAX", "volume": 1, "side": "buy"}],
        instrument_metadata={"DAX": {"contract_size": 1, "quote_currency": "EUR"}},
        prices={"DAX": 18_000.0}, currency_rates={"EUR": 1.1})
    assert report["per_instrument"]["DAX"] == pytest.approx(19_800.0)
    assert report["per_currency"]["EUR"] == pytest.approx(19_800.0)


def test_correlated_exposure_uses_signed_weights():
    positions = [
        {"symbol": "AAA", "side": "buy", "volume": 1, "strategy_id": "s"},
        {"symbol": "BBB", "side": "sell", "volume": 1, "strategy_id": "s"},
    ]
    metadata = {"AAA": {"contract_size": 1}, "BBB": {"contract_size": 1}}
    report = risk.exposure_report(positions, instrument_metadata=metadata,
                                  prices={"AAA": 100.0, "BBB": 100.0},
                                  currency_rates={"USD": 1.0})
    a = [0.01, -0.01, 0.02, -0.02] * 10
    b = [-value for value in a]
    matrix = risk.correlation_matrix({"AAA": a, "BBB": b})
    result = risk.correlated_exposure(report, matrix, vol_annualised={"AAA": 0.2, "BBB": 0.2})
    assert result["weights"] == pytest.approx([0.5, -0.5])
    # Under perfect negative correlation Y = -X, so 0.5X - 0.5Y = X: the
    # half-weighted "hedge" carries exactly X's variance, not zero. The formula
    # is doing the arithmetic; intuition about hedges is what is wrong here.
    assert result["variance"] == pytest.approx(0.04, rel=1e-9)
    assert result["volatility"] == pytest.approx(0.2, rel=1e-9)


def test_correlated_exposure_refuses_uncovered_instruments():
    report = risk.exposure_report(
        [{"symbol": "AAA", "side": "buy", "volume": 1}],
        instrument_metadata={"AAA": {"contract_size": 1}},
        prices={"AAA": 1.0}, currency_rates={"USD": 1.0})
    matrix = risk.correlation_matrix({"AAA": [0.01, 0.02] * 20, "BBB": [0.02, 0.01] * 20})
    with pytest.raises(risk.RiskInputError):
        risk.correlated_exposure(report, matrix,
                                 vol_annualised={"AAA": 0.1, "BBB": 0.1})
