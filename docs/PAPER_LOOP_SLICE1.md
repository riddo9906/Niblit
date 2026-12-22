# Trading loop slice 1: one-call EURUSDm M5 paper run

Date: 2026-12-22 (Africa/Johannesburg)
Status: implemented and live-proved. No commit or push.

## Before state

- The trading stack was down on 8801 Core, 8791 Cloud, 8792 Lean, 8793 MT5 adapter, 8794 MCP gateway and 8100 paper runtime.
- Core exposed separate market bars, Lean evaluation jobs, a demo trading runtime and Cloud simulator endpoints, but no single path joining them.
- Core `market_api.fetch_bars(source="mt5")` depended on a bound Core trading runtime. A freshly restarted Core stays unbound until Core bootstrap completes.
- Cloud `/trading/sim/cycle` used `app/trading/auth.py`, which read `NIBLIT_TRADING_API_TOKEN`. Cloud runtime declared only `NIBLIT_TRADING_SERVICE_TOKEN` from `trading-service.token`, so a Core service-token call was refused with 503 `trading_auth_not_configured`.
- No durable record existed for a paper run: dataset hash, evaluation hash, permit, simulated order/fill/close, reconcile, PnL and drawdown were not stored together.

## Wanted state

One guarded Core endpoint, `POST /market/paper/run`, for EURUSDm M5 only:

- fetch closed MT5 bars;
- run the Lean evaluation job against a fixed split;
- verify dataset and result hashes, evaluation binding and the Lean result digest;
- fetch a fresh advancing MT5 tick;
- call Cloud `/trading/sim/cycle` with explicit side, volume, stop loss, take profit and idempotency key;
- append the whole proof to an append-only SQLite hash chain;
- reject stale quotes, hash mismatches and idempotency conflicts;
- store risk rejections with reasons and zero orders/positions;
- expose `GET /market/paper/runs/{run_id}`;
- add no live broker path and touch no existing approval gates.

## Files

- `modules/paper_loop.py` (new): request validation, MT5 bars/quote defaults, Lean evaluation polling and binding checks, Cloud simulator call, expected-vs-actual prices, proof shaping, `PaperRunLedger` with SHA-256 hash chain and `verify_chain()`.
- `modules/market_api.py`: `PaperRunBody` with `extra="forbid"` and no live flag; `POST /market/paper/run`; `GET /market/paper/runs/{run_id}`; control guard and audit entries.
- `tests/test_paper_loop.py` (new): 11 tests covering normal close, risk rejection, dataset hash mismatch, result hash mismatch, stale quote, old quote, duplicate key, key conflict, proof across reopen, chain tamper detection, guarded route, live-flag refusal, wrong symbol/volume refusal and missing run 404.
- `config/runtime.r23.json`: added `cloud.secrets.NIBLIT_TRADING_API_TOKEN = trading-service.token` (filename only, no secret value) so Core's service token can call the existing simulator authentication boundary.

## Proof

### Tests

Command from `D:\NiblitAIOS\repositories\Niblit`:

```
C:\Python314\python.exe -m pytest tests\test_market_api.py tests\test_paper_loop.py tests\test_evaluation_jobs.py -q
45 passed
```

And after the final permit-reason extraction edit:

```
C:\Python314\python.exe -m pytest tests\test_paper_loop.py -q
11 passed
```

### Live stack

Started Cloud 8791, Lean 8792, lean_trading_runtime 8100, Core 8801 and the portable MT5 terminal at `D:\NiblitAIOS\mt5-executor-portable\terminal64.exe` (`/portable`). Cloud log showed both `NIBLIT_TRADING_SERVICE_TOKEN` and `NIBLIT_TRADING_API_TOKEN` loaded from the secrets directory. Core bootstrap completed and `/health` reported `core_bound: true`; `/market/overview` reported connected demo account, equity 9947.06 USD.

MT5 bridge direct quote check: demo `Exness-MT5Trial10`, `EURUSDm` bid 1.06833 / ask 1.06839 on the first live tick check, last closed M5 close 1.06853.

### Live paper run, completed

Request key `paper-live-slice1-20261222-02`, long 0.02 lots, stop 1.06333, take profit 1.07833, 500 bars, holdout split. HTTP 200.

- run_id: `paper-bf29f5270a0044ed`
- status: `completed`
- evaluation job: `eval-1402e96240f54753`, state `completed`, split `holdout`, 100 bars, 2 trades
- dataset_sha256: `e0db9b38a90edf09e767ab84527930824938f3455958f2804d19e399bb7be864`
- result_sha256: `d02787403aa19a70812c004ad972e52f6da7f0a77b3822a843f1a58677bdaa72`
- fresh quote: bid 1.06851 / ask 1.06857, age 0.0s, source `mt5_bridge.tick`
- permit: permitted true, spread 6.0 points, max loss at stop 10.48 USD, risk fraction 0.001048
- order: `sim-0cf33025379f5a75881d`; fill 1.06857 on 0.02 lots; slippage 0.0 points
- position: `pos-379f5a75881d`; closed at 1.06851, reason `operator_close`
- realized PnL: -0.12 USD; account equity 9999.88 USD; drawdown 0.000012 (0.0012%)
- reconcile: matched true, discrepancies [], simulator hash chain valid
- expected vs actual: entry difference 0.0, exit difference 0.0
- ledger seq 2, previous_hash `51ac66df469dbac3f34ec5f9a6410c6fa1edaa54fea3bf15638c97ed70b18b11`, entry_hash `bbe95fc465cb60d5be7d6ff5a93b0fec77dca76ed3f2c3be205789133393fa0f`

Stored refusal before that: key `paper-live-slice1-20261222-01`, run `paper-acb6a23c8fa64a40`, status `refused`, error `cloud_refused` because Cloud lacked `NIBLIT_TRADING_API_TOKEN`. It remains in the hash chain at seq 1.

### Live idempotency

Repeating the exact completed request returned HTTP 200 with the same run_id `paper-bf29f5270a0044ed`, `duplicate: true`, ledger seq 2 and the same entry hash. No second simulator order was created.

### Live risk rejection

Key `paper-live-slice1-20261222-04`, long 0.02 lots, stop 1.00000, take profit 1.07833. HTTP 200, status `risk_rejected`:

- run_id: `paper-5dd1629ce6d248c8`
- permitted: false
- summary reason: `risk_budget: risk=0.013756165073980904 limit=0.01`
- order: null, closed: null, order_id and position_id absent
- reconcile matched true
- ledger seq 4, hash chain valid

### Restart persistence

Core was restarted from PID 5404 to PID 20736. Before Core re-bound, `GET /market/paper/runs/paper-bf29f5270a0044ed` returned the same run with the same hashes, fill 1.06857, exit 1.06851, PnL -0.12, seq 2 and the same entry hash.

Ledger verification from a separate Python process against `D:\NiblitAIOS\r21-data\paper_runs.sqlite3`:

```
verify {'ok': True, 'entries': 3, 'head': '3c70b8977d3aec69fc7d7888b5dfb179e4341e5a177671820e28bc635952003d', 'broken_at': None}
seq 1 refused paper-acb6a23c8fa64a40
seq 2 completed paper-bf29f5270a0044ed
seq 3 risk_rejected paper-2396eb0ca3114ed3
```
After the final clean risk-rejection run, verification reported 4 entries with head `6b3b9ea39ba2324f5653dfd501a224cb7416fa00561d58d856efdd3263443d9a` and `ok: True`.

## Limits still standing

- Lean evaluation defaults carried spread 0.0 and slippage 0.0; commission and financing remain unknown and were not invented. Paper simulator costs show commission and financing missing; `require_complete_costs` is false.
- The paper run closes at the same fresh quote used for entry (`outcome: manual`), so this proof value is the spread round trip, not a strategy PnL forecast.
- The paper route remains synchronous inside the request; Lean evaluation timeout defaults to 120 seconds.
- No live broker order path was added. Existing approvals and trade switches were not changed.
- No commit or push.
