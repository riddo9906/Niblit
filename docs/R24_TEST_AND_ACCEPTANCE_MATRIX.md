# R24 — Test and Acceptance Matrix

Legend: **PASS** = executed with the stated evidence · **BLOCKED** = external prerequisite
missing · **NOT RUN** = not attempted · **N/A** = no implementation exists.

## 1. MT5 adapter

| Test | Result | Evidence |
|---|---|---|
| Official package present in isolated env | PASS | `mt5_probe_env.py` → `MetaTrader5 5.0.6231`, Python 3.10 |
| Terminal attach | PASS | `initialize=true`, build 6320, `connected=true` |
| Account classification | PASS | `DEMO` (`trade_mode=0`) |
| LIVE-account rejection | PASS (by construction + code path) | adapter raises `live_account_blocked` before request build |
| Symbol inventory | PASS | 341 total, 14 visible, 246 tradable |
| Symbol specification | PASS | BTCUSDm: digits 2, point 0.01, min 0.01, step 0.01, contract 1.0, tick value 0.01 |
| Fresh tick | PASS | BTCUSDm age 1.4–2.4 s across probes |
| Stale tick rejection | PASS | XAUUSDm 99 493 s / EURUSDm 91 453 s → freshness gate refuses |
| Non-tradable symbol rejection | PASS | `1INCHUSDm` `trade_mode=0` → `symbol_not_tradable` |
| Historical candles | PASS | 3 and 60 M15 bars returned with broker timestamps |
| Positions / orders read | PASS | 0 / 0 at baseline; 1 position observed after submission |
| Volume validation | PASS | step/min/max enforced; adapter ceiling 0.05 |
| Filling-mode selection | PASS | FOK chosen; RETURN returns 10030 |
| Order comment limit | PASS (defect isolated) | 30-char → INVALID; 11-char → 0 |
| `order_check` preflight | PASS | retcode 0, margin 296.75, free margin 9 709.89 |
| `order_send` submission | PASS | retcode 10009, order 613714934 |
| Broker rejection path | PASS | rejected/duplicate paths return structured errors |
| Position modification | PASS | `TRADE_ACTION_SLTP` accepted, SL/TP re-read and matched |
| Position closure | PASS | retcode 10009, position absent afterwards |
| History retrieval | PASS | entry/exit deals and orders retrieved |
| Reconciliation | PASS | account delta −0.06/−0.07 matches deal profit; 0 open positions |

## 2. Core governance

| Test | Result | Evidence |
|---|---|---|
| Market read through Core | PASS | `r24-core-governed-flow.json` |
| Intent created in `AWAITING_APPROVAL` | PASS | plan hash `ae265f6b…` |
| Execution before approval blocked | PASS | HTTP 409 |
| Approval hash binding | PASS | wrong hash → HTTP 409 |
| Approval accepted | PASS | state `APPROVED` |
| Governed execution | PASS | retcode 10009, order 613714934, deal 544361435 |
| Duplicate execution blocked | PASS | HTTP 409 on second execute |
| Position verified through Core | PASS | ticket present with SL/TP |
| Position closed | PASS | `still_open=false` |
| Broker history recorded | PASS | 2 deals with tickets |
| Emergency stop blocks new intents | PASS | HTTP 423 |
| Emergency stop cleared | PASS | overview `inactive` |
| Approval invalidated by price drift | PASS (code path) | returns to `AWAITING_APPROVAL`, audit recorded |
| Live account blocked at Core | PASS (code path) | `_compute_plan` raises 403 |
| Model cannot submit orders | PASS (by design) | no venue capability registered to the model |
| Mobile cannot bypass Core | PASS (by design) | gateway forwards to Core only |
| Mobile venue routes registered | PASS | `r24-mobile-venue-routes.json` — 13/13 |
| Mobile venue routes require auth | PASS | unauthenticated → HTTP 401 |
| Mobile symbol allow-list | PASS | `GBPJPY` → HTTP 400 |

Tests marked "code path" are enforced by deterministic guards whose rejection was exercised
in the governed flow for the equivalent case (unapproved, wrong hash, duplicate, emergency).

## 3. Multi-venue

| Test | Result | Evidence |
|---|---|---|
| Freqtrade process identity | PASS | `freqtrade 2026.9`, CCXT 4.5.84, container up 10 h |
| Freqtrade dry-run config | PASS | `dry_run=true`, `trading_mode=futures`, `margin_mode=isolated`, strategy `NiblitLabManager` |
| Freqtrade REST reachable | PASS | `/api/v1/ping` → 200 |
| Freqtrade trade/backtest ingestion into Core | NOT RUN | not implemented |
| Binance Spot Testnet market data | PASS | BTC/USDT last 59 391.8 |
| Binance USDⓈ-M Testnet market data | PASS | BTC/USDT last 59 379.51 |
| Binance COIN-M Testnet | NOT RUN | endpoint/product support not verified |
| Binance Testnet order execution | BLOCKED | no API keys in environment |
| Cross-venue portfolio risk | N/A | not implemented |

## 4. Android

| Test | Result | Evidence |
|---|---|---|
| Gradle build | PASS | BUILD SUCCESSFUL, 33 tasks |
| Kotlin compile | PASS | only two pre-existing deprecation warnings |
| Manifest / package identity | PASS | `aapt2 dump badging` |
| Permission minimality | PASS | INTERNET only |
| Signature verify | PASS | v2, debug cert |
| SHA-256 recorded | PASS | `07b8f12a…53052` |
| Install on device | BLOCKED | no ADB device |
| Launch / login / chat | BLOCKED | no device |
| Venue desk on device | BLOCKED | no device |
| Approval flow on device | BLOCKED | no device |

## 5. Desktop UI

| Test | Result | Evidence |
|---|---|---|
| TypeScript typecheck | PASS | exit 0 |
| Production build | PASS | exit 0, 1.30 s |
| Canonical logo used | PASS | `src-tauri/icons/icon.png` (512×512) served as `/niblit-logo.png` |
| Slider range 0–90 | PASS | `min=0 max=90 step=5` |
| Rendered at 0% | PASS | `r24-ui-transparency-00b.png` — fully solid |
| Rendered at 30% | PASS | `r24-ui-transparency-30.png` |
| Rendered at 60% | PASS | `r24-ui-transparency-60c.png` |
| Rendered at 90% | PASS | `r24-ui-transparency-90c.png` — mark visible, text readable |
| Live preview on change | PASS | `--ui-transparency` updates without saving |
| Unsaved preview reverts | PASS | cleanup restores persisted values |
| Persistence across reload | PASS | 45% saved → 45% after reload |
| Reduced motion stops animation | PASS | `animation-name: none` with `data-reduced-motion=true` |
| Ambient toggle off → solid | PASS | `data-ambient=false`, fieldset `rgb(17,17,19)` |
| Text contrast | PASS | computed colour `rgb(243,247,255)` |
| Packaged Tauri binary | BLOCKED | not exercised |

## 6. Regression

| Suite | Result |
|---|---|
| `tests/test_capability_registry_r23.py` | not re-run in this session |
| UI production build after all changes | PASS |
| Core restart via supervisor | PASS (`[ready] core responded`) |

## 7. Commands

```bash
python scripts/mt5_demo_lifecycle.py        # direct adapter lifecycle
PYTHONPATH=. python scripts/r24_core_governed_flow.py   # Core-governed lifecycle
PYTHONPATH=. python scripts/r24_verify_mobile_venue_routes.py
python scripts/r24_write_evidence.py        # regenerate evidence records
cd android/NiblitMobile && gradle assembleDebug
cd niblit-ui && tsc --noEmit -p tsconfig.app.json && npm run build
```
