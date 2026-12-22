# Paper loop slice 3: held position lifecycle

Date: 2026-12-22
Scope: paper lane only. No broker order, no live path, no commit or push.

## Before state

- The one-call paper run (`POST /market/paper/run`) opened and closed a simulated
  position at the same entry quote.
- The simulator already stored open positions, marked them on quotes and closed
  them on stop loss, take profit or operator close, but the Core paper loop never
  used that path.
- Cloud `_pretrade_body` did not pass open simulated positions to the pre-trade
  risk engine, so position-count and exposure limits could not see a held
  position.

## Wanted state

- Open a paper position from the bars -> Lean evaluation -> fresh MT5 quote -> risk
  permit -> simulated entry chain and leave it held.
- Refuse a second entry while a position is open, using the real open position in
  the risk engine.
- Apply a later fresh quote with `mark`: update mark and unrealized PnL while the
  position stays open, or record the exit when stop loss or take profit is hit.
- Close a held position manually.
- Keep every step in the durable hash-chained ledger as one record with an
  operation field (`open`, `mark`, `close`), idempotent by key, and readable after
  a restart.

## Method

Cloud (`niblit-cloud-server`):

- `app/trading/sim_api.py`
  - `_pretrade_body` passes simulator open positions as `PositionExposure` to the
    risk engine.
  - New `POST /trading/sim/enter`: quote observation -> pre-trade permit ->
    simulated order, position left open, returns permit, order, position, account,
    reconcile.
  - New `POST /trading/sim/mark`: applies a quote to a held position and returns
    the position state, whether it closed now, account and reconcile. Refuses a
    closed, unknown or wrong-symbol position with 409.
  - `POST /trading/sim/close` response now also carries `simulated: true` and
    `reconcile`.
- `tests/test_r16_2_held_position_lifecycle.py`: 8 tests.

Core (`Niblit`):

- `modules/paper_loop.py`
  - `open_paper`: same validation, bars, evaluation, fresh quote and ledger rules
    as `run_paper`; calls `/trading/sim/enter`; status `open` or `risk_rejected`.
  - `mark_paper`: validates a fresh quote, calls `/trading/sim/mark`, records
    status `open` or `closed` with close reason, exit, PnL, reconcile and the
    expected-vs-actual exit difference.
  - `close_paper`: calls `/trading/sim/close` and records the closed position.
  - `default_cloud_call` posts one governed JSON call to Cloud.
  - New helpers keep ledger refusal records and idempotent replay consistent.
- `modules/market_api.py`
  - `POST /market/paper/open`
  - `POST /market/paper/positions/{position_id}/mark`
  - `POST /market/paper/positions/{position_id}/close`
  - All use `control.guard(mutation=True)` and `control.audit`.
- `tests/test_paper_loop.py`: 9 new lifecycle tests appended.

## Proof

Unit and route tests:

- Core: `tests/test_paper_loop.py` 20 passed.
- Cloud: lifecycle + simulator/risk suites 98 passed.

Live stack after restarting Cloud and Core (`core_bound: true`):

| Step | Run | Result |
| --- | --- | --- |
| probe open, far stop | `paper-3b7d484eef1a467c` (ledger seq 6) | `risk_rejected`, `risk_budget` (risk 0.0136 > 0.01), quote 1.06787/1.06793 |
| open held position | `paper-0626226c0ced4cc7` (seq 7) | `open`, position `pos-40ae5e0db396`, fill 1.06793, SL 1.06293, TP 1.07793, entry difference 0.0, reconcile matched |
| second open while open | `paper-585a90b59eca462f` (seq 8) | `risk_rejected`: `position_count: open=1 limit=1`, `instrument_position_count: open=1 limit=1`, `correlated_exposure` |
| mark held position | `paper-b4212c0d550d47ef` (seq 9) | `open`, last_mark 1.06787, unrealized -0.12, reconcile matched |
| manual close | `paper-82b850a515fb44f6` (seq 10) | `closed`, `operator_close`, exit 1.06787, PnL -0.12, balance 9999.88, reconcile matched |
| tight stop open | `paper-16eef27076a44411` (seq 14) | `open`, position `pos-89cd5d678e78`, fill 1.06793, SL 1.06792 |
| mark closes on stop | `paper-d27b99e6ae974735` (seq 15) | `closed`, `simulated_stop_loss`, exit 1.06792, PnL -0.02, balance 9999.74, reconcile matched |

Ledger readback after the live steps: `ok: true`, 15 entries, head
`e0ae04146afec0f5116351617e9d8a6229e03fcd1b0f126a58903a8bd7061554`, `broken_at: null`.
Every run was read back through `GET /market/paper/runs/{run_id}` and matched the
recorded status and sequence.

## Still open

- Stop loss and take profit exit live proof: the stop loss exit is proved live;
  take profit is proved by unit and route tests only.
- Broker cost schedule (commission, financing) is still not configured; costs stay
  `incomplete` and charge zero.
- Volatility cap is still absent from the risk engine.
- Market Desk controls for the paper lifecycle and demo MT5 execution are later
  slices.
