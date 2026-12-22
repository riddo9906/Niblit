# Trading loop slice 2: simulator costs and durable risk state

Date: 2026-12-22 (Africa/Johannesburg)
Status: implemented, tested and live-proved. No commit or push.

## Before state

- The Cloud local simulator closed positions on gross PnL only. Commission and financing from a permit's `CostInputs` were recorded on the permit but never charged, so `costs_paid` did not exist and realized PnL ignored costs.
- The risk request built by `sim_api._pretrade_body` used `starting_balance` as `day_start_equity` and `max(starting_balance, equity)` as `peak_equity` on every call. Daily loss and drawdown checks therefore reset to the starting balance each time.
- Simulator state did not carry daily or peak equity, so a restart lost that risk context.
- Cost accounting and risk state could not be inspected from the simulator account record.

## Wanted state

- Charge configured commission once per closed position and prorate configured financing per day for the holding period.
- Keep unknown cost inputs unknown: with no operator schedule, charge zero and report `costs_status=incomplete` with the missing inputs.
- Persist the UTC risk day, day-start equity and peak equity in simulator state, restore them on reopen, roll the day at UTC midnight, and track peak equity from closed and unrealized PnL.
- Feed the stored `day_start_equity` and `peak_equity` into the pre-trade risk request instead of recomputing from the starting balance.
- Reconcile balances from the net realized PnL events as before.
- Add tests for configured costs, absent costs, day rollover and peak tracking, state reopen and the pretrade request binding.

## Method

- `SimPosition` carries `commission_cost`, `financing_per_day`, `financing_cost`, `gross_pnl`, `costs_status` and `costs_missing`; these are serialized to state and restored.
- On submit, the position copies `permit.costs.commission_cost` (commission for the order volume) and `permit.costs.financing_cost` (financing per day for the volume).
- On close, `gross_pnl` is the price difference PnL, financing is `financing_per_day * held_seconds / 86400`, and realized PnL is `gross_pnl - commission - financing`. The balance and `position.closed` event carry the net realized PnL.
- `account()` adds `costs_paid`, `risk_day`, `day_start_equity` and `peak_equity`. A UTC day change resets day-start and peak to current equity before updating the peak.
- Simulator state adds `risk_day`, `day_start_equity` and `peak_equity`; older state files restore with sane fallbacks.
- `sim_api._pretrade_body` reads `day_start_equity` and `peak_equity` from the simulator account.

## Files

- `niblit-cloud-server/app/execution/local_simulator.py`
- `niblit-cloud-server/app/trading/sim_api.py`
- `niblit-cloud-server/tests/test_r16_2_sim_costs_and_risk_state.py` (new, 5 tests)
- `Niblit/docs/PAPER_LOOP_SLICE2.md` (this record)

## Proof

### Tests

From `D:\NiblitAIOS\repositories\niblit-cloud-server`:

```
C:\Python314\python.exe -m pytest tests\test_r16_2_sim_costs_and_risk_state.py tests\test_r16_2_pretrade_risk.py tests\test_r16_2_local_simulator.py tests\test_r16_2_simulation_api.py tests\test_r162ii_risk_costs.py tests\test_r162ii_simulation_persistence.py -q
90 passed in 4.84s
```

Configured cost arithmetic proved by tests: 0.02 lots EURUSDm, commission 5.0/lot, financing 2.0/lot/day, 12 hours held gives gross -0.16, commission 0.10, financing 0.02, net -0.28, balance 9999.72, costs_paid 0.12, reconcile matched.

### Live stack

Cloud 8791 was restarted through `niblit-runtime.ps1` (PID 2360 listener 15116), Core 8801 started fresh (PID 16952) and `/health` reported `core_bound: true`. The portable demo MT5 terminal on `Exness-MT5Trial10` supplied a fresh advancing EURUSDm tick, bid 1.06852 / ask 1.06858.

`GET /trading/sim/status` returned the new account fields:

- risk_day 2026-12-22, day_start_equity 10000.0, peak_equity 10000.0, costs_paid 0.0.

Live paper run `paper-5a57bca74cfc4bc9`, key `paper-live-slice2-20261222-01`, long 0.02 lots, stop 1.06352, take profit 1.07852, 500 bars, holdout split:

- HTTP 200, status `completed`, duplicate false.
- Evaluation job `eval-9dfc2007ad134684`, dataset_sha256 `0cbe1fee6e970081affd33e8ff7b5a326d20aa5e03b4120a5bf9899e03c26719`, result_sha256 `37c3d7c7daa0147627654678e727581cb28767b97e9273b7e110247bc3f3b3d3`.
- Fill 1.06861, exit 1.06855, expected entry/exit differences 0.0, net realized PnL -0.12 USD.
- Simulator reconcile matched true.
- Account after the run: balance and equity 9999.88, costs_paid 0.0, risk_day 2026-12-22, day_start_equity 10000.0, peak_equity 10000.0.
- Ledger seq 5, previous_hash `6b3b9ea39ba2324f5653dfd501a224cb7416fa00561d58d856efdd3263443d9a`, entry_hash `80be64e45cd7ab9f525b5e60a3ae5c155eed371041de359897a98f35a706950d`. Separate process verification: ok true, entries 5, head equal to entry_hash, broken_at null.

## Limits still standing

- No broker commission or financing schedule is configured in the live Cloud environment, so the live run charged zero costs and the permit reports commission and financing as missing. The live cost charge path is proved by tests with an explicit schedule. No values were invented.
- Volatility cap is still absent from the risk engine.
- The paper run still closes at the same fresh quote used for entry (`outcome: manual`); held positions with later quote-driven exits are not yet part of the one-call paper route.
- Lean backtest costs still default spread 0.0, slippage 0.0, with no commission model.
- No live broker order path was added. Existing approvals and trade switches were not changed.
- No commit or push.
