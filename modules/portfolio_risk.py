"""Portfolio exposure, correlation and variance calculations.

This module is deliberately pure: it accepts validated inputs and returns
numbers with the provenance needed to reproduce them. It does not read a broker,
a database or the network. Callers (``modules/market_api.py``) own the data
sources and record where each input came from.

Conventions, stated once:

* **Returns.** Correlation is estimated on simple arithmetic returns of the
  supplied close-price series, ``r_t = P_t / P_{t-1} - 1``. Price *levels* are
  never correlated: two trending series share a trend, not a relationship.
* **Sampling.** Every series must already be sampled on the same clock and in
  the same order. The estimator pairs observations by index; it does not
  interpolate or forward-fill. Callers must state their bar interval.
* **Missing data.** A non-finite or non-positive price is a rejected input, not
  a zero return. The estimator has no silent imputation policy.
* **Minimum sample.** Fewer than ``minimum_observations`` paired returns raises
  ``InsufficientObservations``; a correlation estimated from a handful of bars
  is not reported as if it were evidence.
* **Zero volatility.** A series with no dispersion has an undefined correlation
  and raises ``ConstantSeries`` rather than returning 0 or 1.
* **Estimator.** Pearson product-moment correlation:
  ``rho = cov(X, Y) / (sd(X) * sd(Y))`` with the sample (n-1) denominator.
* **Precision.** Plain IEEE-754 double arithmetic. No rounding is applied to the
  matrix; symmetry and a unit diagonal are verified before returning.
* **Limits.** Correlation is linear and contemporaneous. It is not causation, it
  is unstable across regimes, and it is only meaningful for the window it was
  estimated on. It is reported alongside those limitations, not instead of them.

Exposure is reported in the account's base currency. A position whose currency
rate is missing is an error: an unconverted notional would silently understate
risk.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from typing import Any

CALCULATION_VERSION = "niblit.portfolio-risk/1"
CORRELATION_ESTIMATOR = "pearson_simple_returns"

DEFAULT_MINIMUM_OBSERVATIONS = 30


class RiskInputError(ValueError):
    """A supplied input cannot support the requested calculation."""


class InsufficientObservations(RiskInputError):
    """Too few paired returns to estimate a correlation honestly."""


class ConstantSeries(RiskInputError):
    """A series with no dispersion has no defined correlation."""


def _finite(value: Any, *, name: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise RiskInputError(f"{name} is not numeric") from exc
    if not math.isfinite(number):
        raise RiskInputError(f"{name} is not finite")
    return number


def simple_returns(prices: Sequence[float], *, name: str = "prices") -> list[float]:
    """Simple returns from a strictly positive price series."""
    values = [_finite(price, name=name) for price in prices]
    if len(values) < 2:
        raise InsufficientObservations(f"{name} needs at least two prices")
    for price in values:
        if price <= 0:
            raise RiskInputError(f"{name} contains a non-positive price")
    return [values[i] / values[i - 1] - 1.0 for i in range(1, len(values))]


def _mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values)


def _sample_sd(values: Sequence[float]) -> float:
    if len(values) < 2:
        raise InsufficientObservations("standard deviation needs two observations")
    centre = _mean(values)
    variance = math.fsum((value - centre) ** 2 for value in values) / (len(values) - 1)
    return math.sqrt(variance)


def pearson(xs: Sequence[float], ys: Sequence[float]) -> float:
    """Pearson correlation with a sample denominator."""
    if len(xs) != len(ys):
        raise RiskInputError("paired series differ in length")
    if len(xs) < 2:
        raise InsufficientObservations("correlation needs two paired observations")
    mx, my = _mean(xs), _mean(ys)
    sxx = math.fsum((x - mx) ** 2 for x in xs)
    syy = math.fsum((y - my) ** 2 for y in ys)
    if sxx <= 0.0 or syy <= 0.0:
        raise ConstantSeries("a series has zero dispersion")
    sxy = math.fsum((x - mx) * (y - my) for x, y in zip(xs, ys))
    value = sxy / math.sqrt(sxx * syy)
    # Guard the floating-point edge cases so the documented invariants hold.
    return max(-1.0, min(1.0, value))


def correlation_matrix(
    series: Mapping[str, Sequence[float]],
    *,
    minimum_observations: int = DEFAULT_MINIMUM_OBSERVATIONS,
    estimator: str = CORRELATION_ESTIMATOR,
) -> dict[str, Any]:
    """Correlate return series supplied by instrument.

    ``series`` maps an instrument identifier to its *return* series. Use
    :func:`returns_from_prices` for close prices.
    """
    if estimator != CORRELATION_ESTIMATOR:
        raise RiskInputError(f"unsupported estimator: {estimator}")
    instruments = list(series)
    if len(instruments) < 2:
        raise RiskInputError("correlation requires at least two instruments")
    lengths = {len(series[key]) for key in instruments}
    if len(lengths) != 1:
        raise RiskInputError(
            "series are not aligned on the same clock: "
            + ", ".join(f"{key}={len(series[key])}" for key in instruments)
        )
    observations = lengths.pop()
    if observations < minimum_observations:
        raise InsufficientObservations(
            f"{observations} paired observations is below the minimum of {minimum_observations}"
        )
    cleaned = {
        key: [_finite(value, name=f"{key} return") for value in series[key]]
        for key in instruments
    }
    matrix: list[list[float]] = []
    for row_key in instruments:
        row = []
        for column_key in instruments:
            if row_key == column_key:
                # Spread is verified below; a series spanning its own variance is 1.
                if not any(value != cleaned[row_key][0] for value in cleaned[row_key]):
                    raise ConstantSeries(f"{row_key} has zero dispersion")
                row.append(1.0)
            else:
                row.append(pearson(cleaned[row_key], cleaned[column_key]))
        matrix.append(row)

    _verify_matrix(matrix, instruments)
    return {
        "calculation_version": CALCULATION_VERSION,
        "estimator": estimator,
        "return_convention": "simple_returns",
        "instruments": instruments,
        "matrix": matrix,
        "observations": observations,
        "minimum_observations": minimum_observations,
        "missing_data_policy": "rejected (no imputation)",
        "limitations": [
            "linear and contemporaneous only",
            "regime-dependent and unstable outside the estimation window",
            "not causation and not a risk limit by itself",
        ],
    }


def _verify_matrix(matrix: Sequence[Sequence[float]], instruments: Sequence[str]) -> None:
    size = len(instruments)
    if len(matrix) != size or any(len(row) != size for row in matrix):
        raise RiskInputError("correlation matrix is not square")
    for i in range(size):
        for j in range(size):
            value = matrix[i][j]
            if not math.isfinite(value):
                raise RiskInputError("correlation matrix contains a non-finite value")
            if abs(value - matrix[j][i]) > 1e-12:
                raise RiskInputError("correlation matrix is not symmetric")
        if abs(matrix[i][i] - 1.0) > 1e-12:
            raise RiskInputError("correlation matrix diagonal is not 1")


def returns_from_prices(
    closes: Mapping[str, Sequence[float]],
    *,
    minimum_observations: int = DEFAULT_MINIMUM_OBSERVATIONS,
) -> dict[str, list[float]]:
    """Simple returns for each instrument, aligned to the shortest usable tail."""
    prepared = {key: simple_returns(values, name=f"{key} close") for key, values in closes.items()}
    if not prepared:
        raise RiskInputError("no price series supplied")
    tail = min(len(values) for values in prepared.values())
    if tail < minimum_observations:
        raise InsufficientObservations(
            f"{tail} aligned returns is below the minimum of {minimum_observations}"
        )
    return {key: values[-tail:] for key, values in prepared.items()}


def covariance_matrix(
    correlation: Mapping[str, Any],
    volatilities: Mapping[str, float],
) -> list[list[float]]:
    """``Sigma = D R D`` where ``D`` is the diagonal of volatilities.

    A correlation matrix is **not** a covariance matrix; the standard deviations
    carry the scale and must be supplied in the same units as the exposures.
    """
    instruments = list(correlation["instruments"])
    matrix = correlation["matrix"]
    for key in instruments:
        if key not in volatilities:
            raise RiskInputError(f"missing volatility for {key}")
    scale = [_finite(volatilities[key], name=f"volatility({key})") for key in instruments]
    if any(value < 0 for value in scale):
        raise RiskInputError("volatilities must be non-negative")
    return [
        [scale[i] * matrix[i][j] * scale[j] for j in range(len(instruments))]
        for i in range(len(instruments))
    ]


def portfolio_variance(weights: Sequence[float], covariance: Sequence[Sequence[float]]) -> float:
    """``sigma_p^2 = w^T Sigma w``. Weights are signed fractions of capital."""
    size = len(weights)
    if size == 0 or len(covariance) != size or any(len(row) != size for row in covariance):
        raise RiskInputError("weights and covariance matrix do not agree in shape")
    total = 0.0
    for i in range(size):
        row_total = 0.0
        for j in range(size):
            row_total += covariance[i][j] * weights[j]
        total += weights[i] * row_total
    return max(0.0, total)


def _position_notional(
    position: Mapping[str, Any],
    *,
    metadata: Mapping[str, Any],
    prices: Mapping[str, float],
    currency_rates: Mapping[str, float],
) -> dict[str, Any]:
    symbol = str(position.get("symbol") or "").strip()
    if not symbol:
        raise RiskInputError("position is missing its symbol")
    if symbol not in metadata:
        raise RiskInputError(f"no instrument metadata for {symbol}")
    if symbol not in prices:
        raise RiskInputError(f"no market price for {symbol}")
    price = _finite(prices[symbol], name=f"price({symbol})")
    volume = _finite(position.get("volume"), name=f"volume({symbol})")
    if volume <= 0:
        raise RiskInputError(f"volume for {symbol} must be positive")
    side = str(position.get("side") or "buy").lower()
    if side not in {"buy", "long", "sell", "short"}:
        raise RiskInputError(f"unrecognised side for {symbol}: {side}")
    sign = 1.0 if side in {"buy", "long"} else -1.0

    contract_size = _finite(metadata[symbol].get("contract_size", 1.0), name=f"contract_size({symbol})")
    quote_currency = str(metadata[symbol].get("quote_currency") or metadata[symbol].get("currency") or "USD")
    if quote_currency not in currency_rates:
        raise RiskInputError(f"no currency rate quoted for {quote_currency}")
    rate = _finite(currency_rates[quote_currency], name=f"rate({quote_currency})")
    if rate <= 0:
        raise RiskInputError(f"currency rate for {quote_currency} must be positive")

    notional_local = volume * contract_size * price
    return {
        "position_id": position.get("position_id"),
        "strategy_id": position.get("strategy_id"),
        "symbol": symbol,
        "side": side,
        "volume": volume,
        "price": price,
        "price_source": "supplied_market_price",
        "contract_size": contract_size,
        "quote_currency": quote_currency,
        "currency_rate": rate,
        "notional_local": notional_local,
        "notional_base": notional_local * rate,
        "signed_base": sign * notional_local * rate,
        "instrument_class": metadata[symbol].get("asset_class", "unknown"),
    }


def exposure_report(
    positions: Sequence[Mapping[str, Any]],
    *,
    instrument_metadata: Mapping[str, Mapping[str, Any]],
    prices: Mapping[str, float],
    currency_rates: Mapping[str, float],
    base_currency: str = "USD",
    equity: float | None = None,
    max_position_notional: float | None = None,
) -> dict[str, Any]:
    """Position -> instrument -> currency -> strategy -> portfolio exposure.

    Every unconverted or unpriced position is an error: an exposure report that
    quietly drops a position understates risk, which is the one failure mode
    this function is not allowed to have.
    """
    rows = [
        _position_notional(position, metadata=instrument_metadata, prices=prices,
                           currency_rates=currency_rates)
        for position in positions
    ]
    per_instrument: dict[str, float] = {}
    per_currency: dict[str, float] = {}
    per_strategy: dict[str, float] = {}
    per_class: dict[str, float] = {}
    gross = net = 0.0
    for row in rows:
        notional = row["signed_base"]
        per_instrument[row["symbol"]] = per_instrument.get(row["symbol"], 0.0) + notional
        per_currency[row["quote_currency"]] = per_currency.get(row["quote_currency"], 0.0) + notional
        strategy = str(row.get("strategy_id") or "unassigned")
        per_strategy[strategy] = per_strategy.get(strategy, 0.0) + notional
        per_class[row["instrument_class"]] = per_class.get(row["instrument_class"], 0.0) + notional
        gross += abs(notional)
        net += notional

    concentration = {
        "by_instrument": _hhi({key: abs(value) for key, value in per_instrument.items()}),
        "by_strategy": _hhi({key: abs(value) for key, value in per_strategy.items()}),
        "largest_instrument": max(per_instrument, key=lambda key: abs(per_instrument[key]), default=None),
    }
    breaches = []
    if max_position_notional is not None:
        for key, value in per_instrument.items():
            if abs(value) > max_position_notional:
                breaches.append({
                    "rule": "max_position_notional",
                    "instrument": key,
                    "observed": abs(value),
                    "limit": max_position_notional,
                })
    leverage = None
    if equity is not None:
        equity_value = _finite(equity, name="equity")
        if equity_value <= 0:
            raise RiskInputError("equity must be positive")
        leverage = gross / equity_value
    return {
        "calculation_version": CALCULATION_VERSION,
        "base_currency": base_currency,
        "positions": rows,
        "per_instrument": per_instrument,
        "per_currency": per_currency,
        "per_strategy": per_strategy,
        "per_instrument_class": per_class,
        "gross_notional": gross,
        "net_notional": net,
        "equity": equity,
        "leverage": leverage,
        "concentration": concentration,
        "breaches": breaches,
    }


def _hhi(values: Mapping[str, float]) -> float:
    """Herfindahl index of absolute exposure shares (1.0 = fully concentrated)."""
    total = math.fsum(values.values())
    if total <= 0:
        return 0.0
    return math.fsum((value / total) ** 2 for value in values.values())


def correlated_exposure(
    report: Mapping[str, Any],
    correlation: Mapping[str, Any],
    *,
    vol_annualised: Mapping[str, float],
) -> dict[str, Any]:
    """Portfolio variance from signed exposure weights and a covariance matrix.

    Weights are signed base-currency notions divided by gross notional, so
    ``sum(|w|) == 1`` and the variance is expressed per unit of gross exposure.
    Volatilities must be supplied in the same (annualised or per-bar) unit as the
    caller intends; the result carries that unit rather than inventing one.
    """
    instruments = list(correlation["instruments"])
    gross = float(report.get("gross_notional") or 0.0)
    if gross <= 0:
        raise RiskInputError("portfolio has no gross exposure to correlate")
    exposures = report["per_instrument"]
    missing = [key for key in instruments if key not in exposures]
    if missing:
        raise RiskInputError("correlation covers instruments without exposure: " + ", ".join(missing))
    weights = [exposures[key] / gross for key in instruments]
    covariance = covariance_matrix(correlation, vol_annualised)
    variance = portfolio_variance(weights, covariance)
    return {
        "calculation_version": CALCULATION_VERSION,
        "instruments": instruments,
        "weights": weights,
        "weights_convention": "signed exposure / gross notional (sum of |w| = 1)",
        "covariance": covariance,
        "variance": variance,
        "volatility": math.sqrt(variance),
        "volatility_unit": "same unit as supplied volatilities",
        "formula": "sigma_p^2 = w^T Sigma w",
        "limitations": [
            "linear correlation does not capture tail or non-linear co-movement",
            "single-window estimate; no regime conditioning",
            "treats the covariance estimate as known rather than estimated with error",
        ],
    }
