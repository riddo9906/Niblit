# R24 — Governed Demo Trading, Multi-Venue Desk, Android Release

**Date:** 29 November 2026
**Scope:** R24 + R24.1 (multi-venue expansion)
**Evidence root:** `D:\NiblitAIOS\r24-evidence\`

This report describes what was actually built and what was actually observed. Capabilities
are classified with the approved vocabulary only. Nothing below is inferred from a
compiling build, an HTTP 200, or a UI success message.

---

## A. Actual system state

### Repositories

| Repository | Path | Branch | HEAD | Dirty files |
|---|---|---|---|---|
| Niblit (Core) | `D:/NiblitAIOS/repositories/Niblit` | `fix/exness-demo-readiness-20261118` | `9057d05` | 82 (all preserved, nothing reset/staged) |
| niblit-cloud-server | `D:/NiblitAIOS/repositories/niblit-cloud-server` | `main` | `5a3f203` | 25 |
| niblit-ui | `D:/NiblitAIOS/repositories/niblit-ui` | `main` | `473b382` | 0 tracked (new R24 files are untracked additions) |

No commits, resets, cleans, stashes or deploys were performed.

### Runtime processes (observed)

| Service | PID | Port | Health |
|---|---|---|---|
| Cloud (`python main.py`, llama.cpp backend) | 18896 | 8791 | `{"status":"ready","inference_ready":true,"default_model":"llama3.2-1b"}` |
| Core (`uvicorn server:app`) | restarted R24 | 8801 | `{"status":"ok","service":"niblit","core_bound":true}` |
| Lean API (`niblit_lean_algos.analysis.api`) | 18924 | 8792 | running |
| MT5 adapter (new, Python 3.10 + MetaTrader5 5.0.6231) | dynamic | 8793 | `{"status":"ok","account_classification":"DEMO"}` |
| MT5 terminal `terminal64.exe` | 20948 | — | `connected=true`, build 6320 |
| Freqtrade 2026.9 (Docker `freqtradeorg/freqtrade:stable`) | container | 8080 | `/api/v1/ping` → 200 |
| Qdrant, portals (Docker) | — | 6333, 8768, 8769, 8879 | healthy |

### Model state
Cloud serves three GGUF models from `D:/models` (`llama3.2-1b`, `qwen2.5-0.5b`,
`qwen2.5-coder-3b`); `inference_ready` is true. No paid (`astra`) inference was used at
any point in R24.

### Account state (redacted)
MT5 account identity `0af8e5b637563fd5`, broker `Exness-MT5Trial10`, classification
**DEMO**, currency USD, balance 10 006.64 at session start, leverage 2, `trade_allowed=true`,
`tradeapi_disabled=false`.

---

## B. Implemented architecture

`Pillar → Layer → System → Subsystem → Manager → Module → Capability → Contract → Data flow`

**Core (authoritative controller).**
`Core → API surface → /api/venues → venue_desk.py → intent store (sqlite) → adapter contract → broker`.
New module `modules/venue_desk.py` owns the multi-venue read surface and the entire
trade-intent lifecycle. Core is the only component that may authorize execution; the
adapter, model, gateway and mobile client cannot.

**MT5 (broker integration).**
`Core → HTTP contract (127.0.0.1:8793) → services/mt5_adapter/app.py → official MetaTrader5 → terminal64.exe → Exness demo`.
The adapter exists as a separate process because Core runs Python 3.14, for which no
official `MetaTrader5` wheel exists. The official package is installed in an isolated
Python 3.10 environment (`D:/NiblitAIOS/toolchains/mt5-adapter`). This is the service-contract
pattern the mission required — not a mock, not a third-party broker shim.

**Lean (deterministic quantitative engine).**
Preserved unchanged and running on 8792. R24 consumes it as an external contract; no
algorithms were copied into Core or into the adapter.

**Cloud (native GGUF cognition).**
Preserved unchanged. R24 does not route orders through the model; the model remains a
proposal/explanation surface behind Core governance.

**Desktop.** `niblit-ui` extended with the ambient backdrop and transparency settings
(see Phase I below). Market Desk remains Core-driven.

**Android.** `android/NiblitMobile` extended with a governed Venue Desk that speaks only
to the authenticated mobile gateway.

### Execution ownership (R24.1)

| Venue | Product | Environment | Execution owner | Status |
|---|---|---|---|---|
| MT5 | FX/CFD/Crypto CFD | DEMO | Niblit MT5 adapter (single writer) | DEMO_VERIFIED |
| Binance | Spot | TESTNET | unassigned (no credentials) | BLOCKED |
| Binance | USDⓈ-M | TESTNET | unassigned (no credentials) | BLOCKED |
| Binance | COIN-M | TESTNET | unassigned | BLOCKED |
| Freqtrade | Spot/Futures strategy | DRY-RUN | Freqtrade | RUNTIME_VERIFIED (dry-run only) |

No two components can submit for the same allocation: only Core holds the adapter
credentials path, only Core issues idempotency keys, and Freqtrade is dry-run only.

---

## C. Demo execution evidence

Two independent real executions were performed on the live Exness demo account.

### C.1 Direct adapter lifecycle — `r24-evidence/mt5-demo-lifecycle.json` → `PASSED`

Sequence completed: cleanup → demo verification → symbol metadata → market data → risk
evaluation → broker preflight → submit → idempotency guard → position verification →
stop modification → modification verification → close → closure verification →
reconciliation.

| Item | Value |
|---|---|
| Symbol / side / volume | `BTCUSDm` / buy / 0.01 lot |
| ATR(14, M15) | ≈ 120.6 price units |
| Stop / take-profit distance | 180.9 / 361.8 |
| Notional | ≈ USD 593 |
| Order ticket (entry / exit) | 613711713 / 613711717 |
| Deal ticket (entry / exit) | 544358530 / 544358534 |
| Fill price (entry / exit) | 59 345.63 / 59 339.23 |
| Realised profit | −0.07 USD |
| Balance before → after | 10 006.57 → 10 006.50 |
| Open positions after | 0 |
| Classification after | DEMO |

### C.2 Core-governed flow — `r24-evidence/r24-core-governed-flow.json` → `PASSED (12/12)`

Every step went through Core's API only. No direct adapter call.

| Check | Result |
|---|---|
| Market read through Core | PASS (bid 59 347.95, age 1.55 s) |
| Intent created `AWAITING_APPROVAL` | PASS (plan hash `ae265f6b…`) |
| Execution before approval blocked | PASS (HTTP 409) |
| Approval with wrong plan hash blocked | PASS (HTTP 409) |
| Approval accepted | PASS |
| Governed execution | PASS — **retcode 10009 (DONE)**, order 613714934, deal 544361435, fill 59 369.34 |
| Duplicate execution blocked | PASS (HTTP 409) |
| Position verified through Core | PASS (ticket 613714934, SL 59 119.51, TP 59 869.51) |
| Position closed | PASS (retcode 10009, still_open=false) |
| Broker history recorded | PASS (deals 544361435 entry @59 369.34, 544361439 exit @59 362.94, profit −0.06) |
| Emergency stop blocks new intents | PASS (HTTP 423) |
| Emergency stop cleared | PASS (`inactive`) |

Lifecycle classification: **BROKER_VERIFIED / DEMO_VERIFIED**.
Live-account execution remains technically impossible: the adapter raises
`live_account_blocked` before any request is constructed, and Core re-checks classification
immediately before submission.

---

## D. Android release evidence

| Item | Value |
|---|---|
| APK | `D:/NiblitAIOS/releases/r24/niblit-mobile-v0.4.0-r24-debug.apk` |
| Package | `ai.niblit.mobile` |
| Version name / code | `0.4.0` / `5` |
| Build variant | `debug` |
| min / target / compile SDK | 26 / 35 / 35 |
| Permissions | `android.permission.INTERNET` only |
| Signing | APK Signature Scheme v2 verified; `CN=Android Debug`; cert SHA-256 `bbd801c0…cbce58` |
| SHA-256 | `07b8f12a7efbfb5c79822e9d7fb4443cf2fed06c292e8ee6ed760462eaf53052` |
| Size | 856 446 bytes |
| Build tooling | Gradle 8.9, AGP 8.7.3, Kotlin 2.0.21, Temurin JDK 17 |
| Install / device | **BLOCKED** — `adb devices` returned no attached device |

Added surfaces: venue overview (MT5 demo state, Binance Testnet market availability,
Freqtrade dry-run), open demo positions, and a governed propose → approve → execute dialog.
The APK holds no broker or exchange credentials and cannot reach a venue directly.

Classification: **ANDROID_BUILD_VERIFIED**, **ANDROID_DEVICE_VERIFIED: BLOCKED**.

---

## E. Tests

| Suite | Command | Result |
|---|---|---|
| MT5 environment probe | `mt5-adapter/Scripts/python.exe scripts/mt5_probe_env.py` | exit 0 — DEMO verified, 341 symbols |
| Tick freshness sweep | `… scripts/mt5_probe_freshness.py` | exit 0 — BTCUSDm age 2 s, ETHUSDm 6 s |
| Preflight field isolation | `… scripts/mt5_debug_check.py` | exit 0 — identified comment-length and filling-mode constraints |
| Demo lifecycle | `python scripts/mt5_demo_lifecycle.py` | exit 0 — `PASSED` |
| Core governed flow | `PYTHONPATH=. python scripts/r24_core_governed_flow.py` | exit 0 — 12/12 PASSED (re-run after final Core restart) |
| Mobile venue gateway | `PYTHONPATH=. python scripts/r24_verify_mobile_venue_routes.py` | exit 0 — 13/13 PASSED |
| UI typecheck | `tsc --noEmit -p tsconfig.app.json` | exit 0 |
| UI production build | `npm run build` | exit 0, built in 1.30 s |
| Android build | `gradle assembleDebug` | BUILD SUCCESSFUL |
| Android signature | `apksigner verify --print-certs` | Verifies (v2) |

Tests that could not be run are listed in section F rather than reported as passes.

---

## F. Outstanding issues

**Blocked by external requirements**
- Binance Spot / USDⓈ-M / COIN-M **order execution**: no Testnet API keys exist in the
  environment. Public Testnet market data is verified (BTC/USDT spot 59 391.8,
  USDⓈ-M 59 379.51); no order was submitted, and none is claimed.
- Android **device installation**: no device/emulator attached to ADB.
- **FX/metals market data** is stale on this demo server because the FX market is closed
  (weekend); only crypto CFDs are live. Execution correctly refuses stale quotes.
- Packaged Tauri binary not exercised; UI was verified in Chromium against Vite.

**Not implemented in this milestone**
- Binance adapters (Spot, USDⓈ-M, COIN-M) are not implemented as execution modules.
- COIN-M contract semantics and risk model are not implemented.
- Unified cross-venue portfolio risk aggregation is not implemented.
- Freqtrade REST integration is limited to a reachability probe; trade history, backtest
  and hyperopt surfaces were not wired into Core.
- Capability-registry publication of the new venue capabilities is not done; the
  `/api/venues` surface is not yet exposed as governed model tools.
- R24 docs for Binance venues, portfolio risk and multi-venue security were not written
  (no implemented subsystem to document).

**Preserved defects (documented, not hidden)**
- This broker rejects order comments longer than ~19 characters (`retcode -2`, INVALID)
  and does not support `ORDER_FILLING_RETURN` (retcode 10030). The adapter now caps
  comments at 15 characters and selects FOK/IOC from the symbol's real fill flags.

---

## G. Final status

| Capability | Classification |
|---|---|
| Existing repositories and work | PRESERVED |
| Core governed API surface | UPGRADED |
| MT5 official integration | INTEGRATED |
| MT5 isolated adapter service | IMPLEMENTED |
| MT5 demo account verified | RUNTIME_VERIFIED |
| MT5 market data (crypto CFD) | RUNTIME_VERIFIED |
| MT5 demo order submission | DEMO_VERIFIED |
| Broker order/deal confirmation | BROKER_VERIFIED |
| Position modify | BROKER_VERIFIED |
| Position close | BROKER_VERIFIED |
| Reconciliation | BROKER_VERIFIED |
| Live trading blocked | RUNTIME_VERIFIED |
| Trade-intent lifecycle | IMPLEMENTED |
| Approval binding / duplicate prevention | UNIT_TESTED + RUNTIME_VERIFIED |
| Emergency stop | RUNTIME_VERIFIED |
| Lean integration | PRESERVED (contract surface, not extended) |
| Native GGUF inference | PRESERVED |
| Freqtrade dry-run | RUNTIME_VERIFIED |
| Binance public Testnet data | RUNTIME_VERIFIED |
| Binance Testnet execution | BLOCKED |
| COIN-M | NOT_IMPLEMENTED |
| Cross-venue portfolio risk | NOT_IMPLEMENTED |
| Android APK build + signature | ANDROID_BUILD_VERIFIED |
| Android device verification | BLOCKED |
| Desktop transparency / ambient UI | RUNTIME_VERIFIED (Chromium) |
| Packaged desktop verification | BLOCKED |

The central R24 objective — a real, Core-governed demo execution proven by broker
confirmation and reconciliation, with live trading technically disabled — is met.
The multi-venue expansion is partially met: market data and dry-run are integrated,
exchange Testnet execution is blocked on credentials rather than on code.
