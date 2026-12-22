# Paper loop slice 4: volatility cap

Date: 2026-12-22. Scope: paper/demo simulation only. No live orders, no commit.

## Before state

- The pre-trade risk engine checked volume, quote, stop placement, spread, equity, conversions, position counts, exposure, daily loss, drawdown, session, costs, risk budget and margin. Nothing checked market volatility.
- `/trading/sim/pretrade`, `/enter` and `/cycle` accepted orders during any volatility condition.
- Core `run_paper` / `open_paper` sent symbol, side, volume, stops, quote and idempotency key only.

## Wanted state

- Risk engine accepts a measured volatility input with provenance and freshness, and refuses when the cap is configured and the input is missing, unsourced, stale or above the cap.
- Cloud simulator API computes ATR(14) inputs from Core closed bars, passes them in the risk request digest and permit, and exposes the cap in status.
- Cap default 40.0 points (`NIBLIT_SIM_MAX_VOLATILITY_POINTS` overrides). Freshness window 1800 s.
- Refusals fail closed with distinct reason codes.

## Method

### Cloud `app/trading/pretrade_risk.py`

- New `VolatilityInput` dataclass: `value_price`, `measure="atr14_5m"`, `source`, `observed_at`, `max_age_seconds=1800.0`.
- `RiskLimits.max_volatility_points: float | None = None` (must be finite and > 0 when set).
- `PreTradeRequest.volatility` (optional). Checks run right after the spread checks:
  - `volatility_observable` -> `REASON_VOLATILITY_MISSING = "volatility_not_observable"` when no finite positive value or empty source.
  - `volatility_fresh` -> `REASON_VOLATILITY_STALE = "stale_volatility"` when observed_at is missing or older than the window.
  - `volatility_limit` -> `REASON_VOLATILITY_HIGH = "volatility_limit_exceeded"` when `value_price / point` exceeds the cap.
- `RiskPermit` carries `volatility_points`, `volatility_measure`, `volatility_source`; `to_dict` exposes them; `_request_payload` includes the volatility input and `max_volatility_points` in the digest.

### Cloud `app/trading/sim_api.py`

- `NIBLIT_SIM_MAX_VOLATILITY_POINTS` (default 40.0, invalid values fall back to the default), `VOLATILITY_MAX_AGE_SECONDS = 1800.0`, helpers `max_volatility_points()` and `_volatility_input(body)`.
- `PretradeBody`, `CycleBody`, `EnterBody` accept flat fields: `volatility_atr_price` (gt 0), `volatility_measure`, `volatility_source`, `volatility_observed_at` (gt 0).
- `_pretrade_body` passes `volatility=` and `max_volatility_points=max_volatility_points()`.
- `/cycle` and `/enter` forward the fields into their `PretradeBody`; `/status` reports `volatility_cap_points`.

### Core `modules/paper_loop.py`

- `ATR_PERIOD = 14`, `VOLATILITY_MEASURE = "atr14_5m"`.
- `atr_price_from_bars(bars, period=14)`: simple average of the last 14 true ranges `max(high-low, |high-prev_close|, |low-prev_close|)`; returns None on fewer than 15 bars, non-finite values, high < low, or non-positive result.
- `volatility_fields_from_bars(bars, source)`: returns `volatility_atr_price`, `volatility_measure`, `volatility_source` (`closed_bars:<source>`), `volatility_observed_at` (last bar timestamp).
- `run_paper` and `open_paper` compute these fields from the fetched closed bars, send them with the cycle/enter payload, and store them as `volatility_inputs` in the run payload (ledgered).
- Exported in `__all__`.

### Tests

- New Cloud `tests/test_r16_2_volatility_cap.py` (12 tests): under cap permitted with permit fields; over cap refused with detail; missing/unsourced/no-value refused; stale refused; no cap keeps old behaviour; invalid cap rejected; `/enter` under default cap permitted with permit volatility fields; over default cap, missing and stale refused; env override 12 points refuses 15pt and status reports it; `/cycle` enforces the cap.
- Updated existing bodies with valid volatility fields: `test_r162ii_permit_lifecycle.py`, `test_r162ii_risk_costs.py`, `test_r16_2_simulation_api.py`, `test_r16_2_held_position_lifecycle.py`.
- New Core tests in `tests/test_paper_loop.py` (5): ATR average in price units and gap true range; None on short/broken/nan bars; volatility fields measure/source/last timestamp; `run_paper` sends and records volatility inputs; `open_paper` sends inputs to `/trading/sim/enter`.
- Results: Cloud 125 passed (volatility cap + pretrade risk + simulation API + sim costs/risk state + local simulator + risk costs + persistence + permit lifecycle + held position lifecycle). Core `tests/test_paper_loop.py` 25 passed.

## Live proof (2026-12-22, after Cloud + Core restart)

Cloud status: `volatility_cap_points: 40.0`, account balance 10000.0, open positions 0, risk_day 2026-12-22.

Direct Cloud `/trading/sim/enter` refusals:

- 55pt volatility (`volatility_atr_price 0.00055`): permitted false, reason `volatility_limit_exceeded`, volatility_points 55.0, order null, position null.
- Missing volatility fields: permitted false, detail `volatility_not_observable`, order null.
- Stale volatility (observed 3600 s ago): permitted false, detail `stale_volatility`, order null.

Core `/market/paper/open` live run:

- Probe run `paper-c7973ae61a074b7e` seq 16 risk_rejected (`risk_budget` from the far stop) with measured `volatility_inputs`: atr 0.0002592857..., measure `atr14_5m`, source `closed_bars:mt5:closed_bars_only`, observed_at 1797922500.0; permit volatility 25.93 points.
- Open run `paper-b5c3a005e9394218` seq 17: status open, position `pos-54e5561e9bd2`, fill 1.06821, stop 1.06318, take profit 1.07818, permit_reasons [], permit volatility 25.93 points, volatility_inputs stored and read back, reconcile_matched true.
- Mark run `paper-b437d2fc32e04594` seq 18: status open, last_mark 1.06814, unrealized -0.14, closed_now false, reconcile_matched true.
- Close run `paper-d89d56af67024d23` seq 19: status closed, close_reason `operator_close`, exit 1.06814, realized -0.14, balance 9999.86, reconcile_matched true.
- Ledger chain ok: 19 entries, head `45869e964b633a2f3c6b11282726b219d5e4eb7752cab846bd177d1ea6317bfa`, broken_at null.
- Readback after Core restart of ledgered runs returned status/operation/seq and stored volatility inputs.

No live broker orders were placed. Costs remain zero (Exness commission and financing schedule still not configured).
