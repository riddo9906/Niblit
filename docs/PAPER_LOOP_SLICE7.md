# Paper loop slice 7: governed demo close and flat readback

## Before

- Slice 6 placed a governed demo order for paper position `pos-6cf55bb2a2c1` as `demo-17a000f7d0514fb3` (ticket `niblit-apr-tME90bEwkYgpCEq_NO4Mq0zg949G8E1mBGkcxLzBqZo`, trace `trade-0a4b993b9fa944bea34c29b821239817`) and read back one open position `695072535` on demo account `486129611` (`Exness-MT5Trial10`).
- Core had no governed close route, so the one-open-position cap blocked further demo orders.
- Cloud `/trading/governed/flatten` existed but used the older executor/observer terminal identity, required an observer terminal configuration that is not set, sent a heartbeat after the single-use lease was consumed, and rebuilt the close ticket from a fresh tick instead of using the Core-approved ticket.

## Wanted

- One governed demo close from Core for the open demo position and future demo executions, through the same argument-bound single-use approvals, execution lease, opening trace and MT5 readback.
- Close ledger with a single-attempt claim and hash chain.
- Market Desk close control and close table with no live order path.

## Method

- Core `modules/demo_close.py`: `DemoCloseLedger` in `demo_closes.sqlite3` (claims plus append-only hash chain); `execute_demo_close` resolves the dispatched demo execution, verifies the DEMO adapter account and open position, builds an exact opposite-side close ticket (`sl: null`, `tp: null`) from the fresh adapter tick, issues and consumes a `mt5.position_close` ticket, issues a Core executor approval for the same ticket and opening trace, calls Cloud `/trading/governed/flatten`, then reads the position back with `MT5Bridge.trade_readback`. A flat readback requires `matched_count == 0`, a connected terminal, demo environment and the same account identity.
- Core `modules/executor_api.py`: added `demo.position.close` to the allowlisted mutations. `tests/test_executor_api.py` now uses `live.position.close` as the not-allowlisted probe.
- Core `modules/market_api.py`: routes `GET /market/paper/demo-closes`, `GET /market/paper/demo-closes/{close_id}`, `POST /market/paper/demo-close` with audit action `market.paper.demo_close`.
- Core `modules/trading_desk.py`: paper proxy allowlist for the close routes.
- Market Desk `assets/trading-desk/index.html` and `paper.js`: per-execution `Close on demo` button, close result panel, close ledger state and recent closes table.
- Cloud `app/trading/mt5_flatten.py`: `validate_flatten_ticket` checks a Core-approved ticket against the live open position (symbol, side, volume, identity) and the live tick (50-point tolerance).
- Cloud `app/trading/router.py`: `/trading/governed/flatten` accepts the Core ticket, validates it before acquiring the lease, consumes it exactly, uses `initialize_trade_terminal("demo", mt5)` (the same identity as the open path), sets the approved price and a 200-point deviation, and no longer heartbeats a lease after consumption.
- Tests: new Core `tests/test_demo_close.py` 5 tests; targeted Core suites 55 passed. Cloud `tests/test_mt5_flatten_trace.py` includes the approved-ticket price and stale-price test; 45 Cloud tests passed across flatten, trade executor and dispatch hardening.

## Proof (live, 2026-12-22)

- Core PID 15336 `core_bound: true`; Cloud ready (recorded PID 23148, listener 18908); MT5 adapter listener 18008 pinned to Core PID 15336, `terminal_connected: true`; buffy_mcp 26288 healthy.
- Through the Market Desk proxy with page token and Origin: `POST /market-desk/api/paper/demo-close` for execution `demo-17a000f7d0514fb3` returned 200.
- Close `close-0321dec6c5844f07`: ticket `695072535`, side `sell`, volume `0.01`, approved price `1.07108`, trace `trade-0a4b993b9fa944bea34c29b821239817`; Core executor approval `niblit-exec-apr-eIl3MJH3yMXrGLAP0n-2iZlDrS-VBNqlz3uYh4FJIrU`, close lease `niblit-exec-lease-15705b21b5dc4e2d8a20e8d5b7c2e395`, mutation `demo.position.close`.
- Broker: retcode `10009`, order `695310683`, deal `621656498`, price `1.07109`, request comment `nbl:trade-0a4b993b9fa944bea3` (same as the opening order), `position_state: flat`, `positions_after_flatten: []`.
- MT5 readback: connected demo account `0af8e5b637563fd5`, `matched_count: 0`, `readback_verified: true`.
- Repeat with a fresh idempotency key returned the same close with `duplicate: true`; no second broker order.
- Close ledger: 1 entry, chain ok, head `e307e7126d79dbb768312bee38c955712d2d6a517a0d7c7e93e9012a1d9c435d`. Demo execution ledger: 1 entry, chain ok, head `33f447cba0bcdd87d2088ec7cfcf2a115cac10a6d3823494d276f2e30a98ff5d`.
- Headless Chrome DOM on `/market-desk/`: `Close on demo` button present, close ledger text `Demo close ledger entries 1 · chain ok`, close row `closed` / `sell` / `0.01` / `1.07108` / `flat (0)` / `close-0321dec6c5844f07`.

## Notes

- Two pre-broker refusals were recorded and cleared before dispatch: the first lacked the observer terminal configuration required by the old initializer; the second hit the post-consume heartbeat refusal after Core had already consumed the approval and lease. Neither reached the broker (`flatten: null`, no broker order), and the claim rows were removed only after checking the stored payload. The final live close used the fixed route.
- Live switch stayed enabled with no live order sent. Exness demo cost schedule is still needed for paper cost accounting.
- No commit or push yet.
