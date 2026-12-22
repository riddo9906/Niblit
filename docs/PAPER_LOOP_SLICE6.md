Date: 2026-12-22. Scope: paper decision to governed MT5 demo execution, demo orders only. No live orders, no commit.

## Before state

- The paper loop could run, open, mark and close positions in the local simulation and store every step in the hash-chained `paper_runs` ledger. The Market Desk served the paper controls and recent runs.
- `modules/trade_path.py` already held the governed order path: adapter snapshot, argument-bound preview ticket, demo/ live approval rules, single-use Core executor approval, Cloud dispatch lease, broker send and fill/position response. Nothing connected an open paper position to that path.
- The MT5 adapter on port 8793 was down at the start of this slice. The portable demo terminal was running.

## Wanted state

- An operator can execute one open paper position on the MT5 demo account through the existing governed trade path, without creating a second order authority.
- The demo order uses the paper position's symbol, side, volume, stop loss and take profit. Demo needs no human approval under the standing rule, but every step remains bound: preview ticket, action digest, single-use Core executor approval, execution lease and broker response.
- A durable single-attempt claim prevents a second broker call for the same paper position. A repeated request with a new key returns the stored result when dispatched and refuses when the prior attempt failed.
- Core reads the demo position back directly from MT5 and stores the readback next to the dispatch proof in a hash-chained execution ledger.
- Market Desk shows the demo controls, the latest execution result and a recent-executions table with readback state.

## Method

### Core `modules/demo_execution.py` (new)

- `CONTRACT = "niblit.demo-execution/1"`.
- `DemoExecutionLedger` in `demo_executions.sqlite3` (env `NIBLIT_DEMO_EXECUTION_LEDGER`, else `NIBLIT_DATA_DIR`): `demo_execution_claims` holds one claim per `paper_position_id` before any broker work; `demo_executions` is append-only with SHA-256 `previous_hash` / `entry_hash` per row. Methods: `claim`, `get_claim`, `record`, `get`, `get_by_position`, `get_by_idempotency_key`, `recent`, `verify_chain`.
- `execute_paper_demo` validates the paper position through `PaperRunLedger.position_runs`: it must exist, come from an `open` run, have no later closed state, and have symbol, long/short side, volume, stop loss and take profit. Long maps to buy, short maps to sell.
- It calls `trade_path.preview` with `environment=demo` and the paper position's exact levels, then `trade_path.confirm` with `approve=False` (demo auto-approval in `trade_path`, never live). It stores ticket id, action digest, approval id, trace id, Core approval, fill, position, positions after, broker response and the full nested dispatch result.
- After a confirmed dispatch it calls `mt5_bridge.MT5Bridge.trade_readback(symbol, position_ticket)` for a direct MT5 positions/account readback. A readback failure keeps the dispatched status, records the error and sets `readback_verified` false.
- Refusals (invalid paper state, trade path preview or Cloud dispatch refusal, adapter unavailable) are recorded as `refused` with the error code and status, and the same paper position is not retried.
- Cloud dispatch nests lease and protection fields under `execution`; the stored summary projects from the nested object when the outer field is absent.

### Core `modules/paper_loop.py`

- New `PaperRunLedger.position_runs(position_id, limit=50)` returns newest-first ledger records that mention a position id in request or result, used to find the opening record and detect a later closed state.

### Core `modules/mt5_bridge.py`

- New `MT5Bridge.trade_readback(symbol, position_ticket=None)` reads `positions_get(symbol=...)`, matches the position ticket when given, reads the tick and re-checks account identity before returning. It does not shut down the shared terminal.

### Core `modules/market_api.py`

- New guarded routes under `/market/paper`: `GET /demo-executions?limit=20` (list plus ledger chain), `GET /demo-executions/{execution_id}`, and `POST /demo-execute` with `{paper_run_id?, position_id?, idempotency_key?}`. The POST uses `control.guard(..., mutation=True)` and audits `market.paper.demo_execute` on success and refusal.

### Market Desk `modules/trading_desk.py` and assets

- `paper_action_allowed` now permits GET `demo-executions` and `demo-executions/<id>`, and POST `demo-execute`; the existing `/api/paper/{tail}` proxy forwards them with the desk token and origin checks.
- `assets/trading-desk/index.html`: paper volume default is 0.01 lots to match the demo cap; new demo section with `#paper-demo-execute`, `#paper-demo-result`, `#paper-demo-ledger` and `#paper-demo-executions`.
- `assets/trading-desk/paper.js`: posts `position_id` and a fresh idempotency key to `/api/paper/demo-execute`, shows fill, position, protection, readback and approval references, and renders recent demo executions including readback matched count.

### Tests

- New `tests/test_demo_execution.py` (8 passed): happy path and duplicate replay, short side plus run-id lookup, closed/unknown paper refusal before claim, trade path refusal recorded once, readback failure keeps dispatch unverified, in-progress claim blocks preview, nested Cloud execution projection, and `position_runs` filtering/order.
- `tests/test_paper_desk_routes.py` now 4 passed, including forwarded demo execute/list/detail routes and page/script markers.
- Targeted run `test_demo_execution.py`, `test_paper_desk_routes.py`, `test_paper_loop.py`, `test_trade_path.py`: 54 passed.
- Broader related run `test_demo_execution.py`, `test_market_api.py`, `test_trade_path.py`, `test_trade_protection.py`, `test_mt5_bridge.py`, `test_paper_loop.py`, `test_paper_desk_routes.py`: 107 passed; `test_trading_desk.py` and `test_trading_desk_live_routes.py`: 20 passed.

## Live proof (2026-12-22)

- Adapter started against Core PID 24932, terminal connected. Core reloaded with the final code: PID 15772, `/health` core_bound true, Cloud 8791 ready, adapter 8793 PID 22084 terminal_connected true. Paper quote 200 EURUSDm bid 1.06794 / ask 1.06800 fresh.
- Paper open through `/market-desk/api/paper/open` with the page token and Origin: run `paper-a47793f7bf55438f`, ledger seq 23, status open, position `pos-6cf55bb2a2c1`, fill 1.06850, stop loss 1.06349, take profit 1.07849, volatility ATR 34.57 points from closed bars, permit reasons `[]`.
- Demo execute through `/market-desk/api/paper/demo-execute`: HTTP 200, execution `demo-17a000f7d0514fb3`, status `dispatched`, duplicate false, ticket/approval `niblit-apr-tME90bEwkYgpCEq_NO4Mq0zg949G8E1mBGkcxLzBqZo`, action digest `877add9b2d5c2779a4573592f892fbbb2704e0da6f6ae9acbe02c31dd1f0238c`, trace `trade-0a4b993b9fa944bea34c29b821239817`, Core approval `niblit-exec-apr-kVi3e32WH3kqkGCkCISo4q8tAnoth12hMSi9HeKm1SM`, approval consumed true.
- Broker result: retcode 10009, deal 621436104, order/position 695072535, fill price 1.06849, volume 0.01, comment `nbl:trade-0a4b993b9fa944bea3`, SL 1.06349, TP 1.07849. Core MT5 readback matched 1 position on demo account identity `0af8e5b637563fd5`, same ticket, SL and TP, floating profit -0.06 at readback; `readback_verified` true.
- Repeat POST for the same paper position with a fresh key returned the same execution id, status dispatched, duplicate true and the same fill, with no second broker order. Demo list and detail endpoints returned 200; demo execution ledger entries 1, chain ok, head `33f447cba0bcdd87d2088ec7cfcf2a115cac10a6d3823494d276f2e30a98ff5d`; paper ledger entries 23, chain ok, head `f228105606d4fb4efcd183eccb0d267f0ab63ee99377b53a2e04d58303e207a4`.
- Real browser check: headless Chrome loaded `http://127.0.0.1:8801/market-desk/` after the final restart. DOM contains `#paper-demo-execute`, ledger text `Demo ledger entries 1 · chain ok · head 33f447cba0bc…`, and the dispatched row for `pos-6cf55bb2a2c1` with ticket `niblit-apr-tME90…`, fill 1.06849, position ticket 695072535, readback `ok (1)` and execution `demo-17a000f7d0514fb3`.

## Open items

- Demo position 695072535 remains open on demo account `486129611` (`Exness-MT5Trial10`). Core has no governed demo close/flatten route yet; the one-open-position cap will refuse another demo execution until it is closed through a governed slice.
- Live switch remains on as requested and was not touched. No live order was placed. Trade path live approval rules are unchanged.
- Exness cost schedule is still missing, so paper costs stay incomplete and charge zero.
- No commit or push.
