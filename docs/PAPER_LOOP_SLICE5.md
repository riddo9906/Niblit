# Paper loop slice 5: Market Desk controls

Date: 2026-12-22. Scope: paper only. No live orders, no commit.

## Before state

- The paper loop had HTTP routes for run, open, mark and close, and a ledger read by run id. It had no list endpoint and no quote endpoint for the UI.
- The Core-hosted Market Desk (served at `/market-desk/`) had no paper-loop panel. Paper runs could only be started from scripts or direct HTTP calls.

## Wanted state

- Market Desk shows a Paper loop panel for EURUSDm 5m with live quote, side, volume, stop and take profit distances, and buttons to run a cycle, open a position, mark it and close it.
- The panel lists recent paper runs from the hash-chained ledger with the chain state.
- All actions go through Core's existing audited paper routes; the desk page keeps its token and origin guard.

## Method

### Core `modules/paper_loop.py`

- New `PaperRunLedger.recent(limit=20)` returns newest-first summaries from `paper_runs` (clamped 1..100): seq, run_id, created_at, operation, status, symbol, timeframe, side, volume, stop_loss, take_profit, position_id, permit_reasons, fill_price, exit_price, last_mark, realized_pnl, unrealized_pnl, close_reason, volatility_points, error and ledger hashes.

### Core `modules/market_api.py`

- `GET /market/paper/runs?limit=20` returns `{runs, ledger}` where `ledger` is `verify_chain()`.
- `GET /market/paper/quote` returns a fresh quote from `paper_loop.default_quote_provider` (live MT5 tick); errors return the paper loop error code and status.

### Core `modules/trading_desk.py`

- `paper_action_allowed(method, tail)` allowlist: GET `runs`, `quote`; POST `run`, `open`, `positions/<id>/mark`, `positions/<id>/close` (`<id>` is 1 to 80 chars of `A-Za-z0-9_-`).
- `_paper_core_request` forwards an allowed request to Core's `/market/paper/<tail>` on `NIBLIT_API_PORT` (timeout 180 s) and passes Core error details through.
- New mounted routes `GET/POST /api/paper/<tail>` and `GET /paper.js`; `index()` now also rewrites `/paper.js` to the mount base.

### Market Desk assets

- `assets/trading-desk/index.html`: new panel `#paper-loop` inside the desk content with quote line, side/volume/stop-distance/take-profit-distance inputs, run/open/mark/close buttons, result block and recent-runs table host; loads `/paper.js`.
- `assets/trading-desk/paper.js`: fetches the live quote, computes stop loss and take profit from the quote and point distances, calls the desk paper routes with `x-desk-token` on POST, generates unique `idempotency_key` values, shows a summary of each action and renders recent runs with ledger state.

### Tests

- `tests/test_paper_loop.py`: route run test now also checks `GET /market/paper/runs`; new `test_route_quote_returns_live_quote`; new `test_ledger_recent_lists_newest_first_with_summaries`. File: 27 passed.
- New `tests/test_paper_desk_routes.py`: page serves the panel and script; proxy forwards runs, quote, open and close with the expected methods, paths, params and bodies; unknown actions return 404, POST without the desk token returns 403, non-object JSON returns 422, bad position paths return 404. File: 3 passed.
- Existing related suites `test_market_api.py`, `test_trading_desk_live_routes.py`, `test_core_trading_sessions.py`: 115 passed.

## Live proof (2026-12-22, after Core restart)

- `GET /market-desk/` 200, contains `paper-loop` and `/paper.js`; meta `desk-base` = `/market-desk`, desk token present. `GET /market-desk/paper.js` 200 (7790 bytes).
- `GET /market-desk/api/paper/quote` 200: EURUSDm bid 1.0689 / ask 1.06896, source `mt5_bridge.tick`, age 0.0 s, fresh true.
- `GET /market-desk/api/paper/runs?limit=5` 200: ledger ok true, entries 19, head `45869e96...`, runs newest first (seq 19 close, 18 mark, 17 open, 16 risk_rejected open, 15 mark).
- `POST /market-desk/api/paper/open` with page token and Origin `http://127.0.0.1:8801`: run `paper-53b3e9dea2db4906` seq 20, status open, position `pos-ed0e5a6d8d1e`, fill 1.06896, stop 1.06396, take profit 1.07896, permit_reasons [], measured volatility 31.71 points (source `closed_bars:mt5:closed_bars_only`), reconcile matched true.
- `POST /market-desk/api/paper/positions/pos-ed0e5a6d8d1e/mark`: run `paper-aa775f2fcf424982` seq 21, status open, last_mark 1.06891, unrealized -0.10, reconcile matched true.
- `POST /market-desk/api/paper/positions/pos-ed0e5a6d8d1e/close`: run `paper-6278be44abcb4e8b` seq 22, status closed, close_reason `operator_close`, exit 1.06891, realized -0.10, reconcile matched true.
- `GET /market-desk/api/paper/runs?limit=5` after actions: ledger ok true, entries 22, head `b98aa908ee7a6b6b178059cca807c0d080c685379008b996264e84cc0043145e`, broken_at null; rows seq 22, 21, 20 show the new close, mark and open with position, prices and PnL. Stored ledger chain verified: ok true, 22 entries.
- Real browser check: headless Chrome opened `http://127.0.0.1:8801/market-desk/` with a fresh profile and `--dump-dom` after JS ran. DOM contains `id="paper-loop"`, quote text `Live quote EURUSDm: bid 1.06891 / ask 1.06897 · source mt5_bridge.tick · age 0s`, ledger text `Ledger entries 22 · chain ok · head b98aa908ee7a…`, and the `pos-ed0e5a6d8d1e` rows.

No live broker orders were placed. Costs remain zero (Exness commission and financing schedule still not configured).
