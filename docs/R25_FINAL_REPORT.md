# Niblit R25 — Final Engineering Report

Date: 2026-11-29. Mission: complete the architectural integration of the R24
multi-venue work into the existing R23 capability architecture, prove a GGUF
model can discover and invoke it, correct the ambient-transparency defect, and
deliver and install a new Android APK on MEmu.

Nothing was rebuilt from scratch, nothing was reset, and no claim below rests on
a build succeeding or a port being open.

---

## A. Initial baseline

Inspected before any change.

| Repository | Branch | HEAD | Dirty |
|---|---|---|---|
| `D:/NiblitAIOS/repositories/Niblit` (Core) | `fix/exness-demo-readiness-20261118` | `9057d05` | 99 → **102** |
| `D:/NiblitAIOS/repositories/niblit-cloud-server` | `main` | `5a3f203` | 25 |
| `D:/NiblitAIOS/repositories/niblit-ui` | `main` | `473b382` | 8 |
| `C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos` | `master` | `cc56727` | 17 |

Runtime at inspection: Cloud 8791 **closed**, Core 8801 **closed**, Lean 8792
**closed**, MT5 adapter 8793 **closed**, UI 5177 **closed**, mobile gateway 8214
**closed**. Docker: `freqtrade` up, two portals up, qdrant up. All Niblit services
were started again during this mission; every historical port and PID from R24
was stale, as expected.

Toolchain: Core Python 3.14.6; MT5 adapter venv Python 3.10.11 (`MetaTrader5`
5.0.6231); JDK 17; Gradle 8.9 at
`D:/NiblitAIOS/toolchains/android/gradle/gradle-8.9`; Android SDK at
`D:/NiblitAIOS/toolchains/android/sdk`.

R24 evidence at `D:/NiblitAIOS/r24-evidence/` was read and preserved: the demo
lifecycle record, the Core-governed flow record, the environment probe and the
transparency captures are all still present and unmodified.

Final runtime: Cloud 8791 (PID 19168), Core 8801 (PID 4072), MT5 adapter 8793
(PID 9276, DEMO, terminal build 6320), Freqtrade 8080, Vite 5177 (PID 8004),
MEmu VM `MEmu` (PID 3832).

---

## B. Existing architecture, as it actually is

```
NiblitAIOS
└─ Core (server.py, 8801)                        authoritative control plane
   ├─ LlmToolLoop (modules/llm_tool_loop.py)     ONE governed dispatch table
   │  ├─ register_capability(name, fn, schema, metadata)
   │  ├─ _validate_call        schema validation
   │  ├─ _require_authorization GOVERNED_COMMAND_METADATA + PermissionManager
   │  └─ _tool_map             single dispatch
   ├─ CapabilityRegistry (modules/capability_registry.py)
   │  ├─ publish_all(loop)     MCP manifests → loop
   │  ├─ record_loop_tools(loop) loop schemas → tool_records (discovery)
   │  └─ sync_skills()
   ├─ agent_capability_index.retrieve_capabilities  BM25 tool ranking (≤12)
   ├─ venue_desk.py            R24 multi-venue service + /api/venues/* router
   ├─ venue_capabilities.py    R25: venue service → governed loop  [NEW]
   └─ mobile_runtime_service.py  /mobile/venues/* proxy for Android
├─ Cloud (8791)                GGUF model registry + inference
├─ Lean Algos                  deterministic maths
└─ MT5 adapter (8793)          isolated Python 3.10 + official MetaTrader5
```

The decisive fact: before this mission, `venue_desk.py` had **zero** references
to the registry, the loop, the permission manager or the capability index. Its
only consumer was its own HTTP router.

---

## C. Changes

All in-place extensions; no subsystem replaced.

**Core (`repositories/Niblit`)**

| File | Change |
|---|---|
| `modules/venue_capabilities.py` | **new** — 11 governed capabilities over the existing venue service |
| `modules/core_tool_runtime.py` | registers venue capabilities in `build_governed_tool_loop` before the registry publish; adds 11 `GOVERNED_COMMAND_METADATA` entries and the `command.venue_propose_intent` action |
| `server.py` | `_VENUE_CUE` regex routes venue questions into the existing `_run_governed_agent_chat` |
| `modules/venue_desk.py` | COIN-M Testnet read path with inverse-contract modelling; authenticated Freqtrade reads (version/config/status/count/profit); `_normalize_timeframe`; credential resolution from env or a referenced config file |
| `config/runtime.r23.json` | declares `NIBLIT_FREQTRADE_CONFIG` for the Core process |
| `android/NiblitMobile/app/build.gradle.kts` | versionCode 5 → 6, versionName 0.4.0 → 0.4.1 |
| `scripts/r25_gguf_venue_discovery.py` | **new** — model discovery acceptance |
| `scripts/r25_capability_governance_tests.py` | **new** — refusal/security acceptance |
| `scripts/r25_write_evidence.py` | **new** — evidence writer |

**UI (`repositories/niblit-ui`)**

| File | Change |
|---|---|
| `src/components/AmbientBackdrop.tsx` | intensity derived from the applied transparency via `MutationObserver`; bounded mapping exported as `ambientIntensity` |
| `src/styles.css` | consumes the published custom properties; glow radius, brightness and orbit alpha scale with intensity |
| (`SettingsPage.tsx`, `AppShell.tsx`, `preferences.ts`) | unchanged this mission — inspected, and they remain the two writers of `--ui-transparency` |

**No dependency was added.** Existing `httpx`, `ccxt`, FastAPI, React and Gradle
were sufficient; `requirements.txt` and the lockfiles are untouched.

**No contract was broken.** Every R24 route still exists and returns the same
shape; the new fields are additive. The Android client contract is unchanged —
`/mobile/venues/*` was not altered.

---

## D. Capability integration: registry → GGUF → observation

The required chain, with the evidence that each hop ran:

```
USER INTENT                     "What is my MT5 demo account balance and equity right now?"
CORE INTENT RESOLUTION          server._chat_sync → _VENUE_CUE matched
WORKSPACE CONTEXT               chat workspace (unchanged path)
CAPABILITY INDEX                agent_capability_index.retrieve_capabilities (BM25, ≤12 of 130)
CAPABILITY REGISTRY             tool_records: mt5_demo_account_status, provider niblit.venue_desk
GGUF TOOL PROPOSAL              qwen2.5-coder-3b selects mt5_demo_account_status
SCHEMA VALIDATION               LlmToolLoop._validate_call → ok
PERMISSION MANAGER              read-only, no authorization required
RISK AND APPROVAL GOVERNANCE    not required for a read
CORE TOOL RUNTIME               LlmToolLoop.invoke → _tool_map
VENUE ROUTER / SERVICE          venue_desk.mt5_account
MT5 ADAPTER                     127.0.0.1:8793 /v1/account
BROKER                          Exness-MT5Trial10 (DEMO)
VERIFIED OBSERVATION            balance 10006.4, equity 10006.4, classification DEMO
GGUF FINAL RESPONSE             "Your MT5 demo account balance is 10006.4 USD, and your equity is also 10006.4 USD."
AUDIT                           request_id + tool_trace + registry execution record
```

That run, from `r25-gguf-venue-discovery.json`:

```
reply:  "Your MT5 demo account balance is 10006.4 USD, and your equity is also
         10006.4 USD."
trace:  [{tool: mt5_demo_account_status, status: success, call_form: structured_json, 52.9 ms}]
```

The direct governed call returns the identical figures (`balance 10006.4`,
`equity 10006.4`), so the model's answer is grounded in the observation rather
than in plausible text.

**Five read-only workflows, each verified at least once end-to-end:**

| Case | Capability selected | Model | Grounded observation |
|---|---|---|---|
| MT5 demo account | `mt5_demo_account_status` | qwen2.5-coder-3b | 10006.4 balance / 10006.4 equity |
| MT5 BTCUSDm quote + candles | `mt5_market_snapshot` | qwen2.5-coder-3b | bid 59,400.14 / ask 59,406.54, age 1.02 s, fresh |
| Binance Spot Testnet | `binance_testnet_market_snapshot` | qwen2.5-coder-3b | 59,505.99 |
| Binance USD-M Futures Testnet | `binance_testnet_market_snapshot` | qwen2.5-coder-3b | 59,506.0 |
| Freqtrade status | `freqtrade_runtime_status` | qwen2.5-coder-3b | dry run, NiblitLabManager, binance |

**Reliability, stated precisely.** The integration is implemented and every
workflow above has completed with a real observation. Repeat-run stability is
**not** 100%: across three consecutive full runs the pass count was 5/5, 4/5
and 3/5. Every failure is the same shape — a 502 carrying
`tool planner returned invalid constrained JSON` — i.e. the 3B planner did not
emit the required JSON object, not a governance or venue failure. Core is
designed to fail closed here, and it did.

Three mitigations were applied and are kept:

1. one bounded retry on the planner turn and one on the argument-generation
   turn (only for missing/unparseable generation — validation is unchanged);
2. a token floor of 768 for the planner response, which was previously capped
   at the answer budget and could be truncated mid-string;
3. `mt5_market_snapshot` reduced to `symbol` + `timeframe`, removing an optional
   property the small model kept mishandling.

**Remaining cause and fix:** a 3B model is not reliably compliant with a
constrained-JSON planning contract over a 130-tool catalogue. The correct
remedy is a larger planner model or grammar-enforced decoding (llama.cpp
`json_schema` grammar) rather than further weakening of Niblit's controls. This
is recorded as an open item, not as a passing test.

**Tool-call forms.** The loop prefers native `tool_calls` and falls back to
schema-matched JSON content; `call_form` is recorded per call. All five workflows
were served by the structured-JSON path with this model and template. Native
tool-calling remains the first path in code and was not exercised end-to-end by
this model — reported as such rather than claimed.

---

## E. MT5

**R24 execution is preserved, not hypothetical.** `r24-evidence/mt5-core-governed-flow.json`
contains two independent broker-side lifecycles: direct adapter orders
613711713 → 613711717 (deals 544358530 / 544358534) and the Core-governed order
613725262 (deal 544370155, fill 59303.81, retcode 10009, position verified,
closed). `mt5-environment.json` records `MetaTrader5` 5.0.6231, terminal build
6320, DEMO, 341 symbols.

**Current state** (read-only checks this mission, no new orders placed):
adapter healthy on 8793, terminal connected, account `0af8e5b637563fd5`,
classification DEMO, Exness-MT5Trial10, USD, balance 10006.4, equity 10006.4,
leverage 1:2, 0 open positions, trade allowed.

**Regression:** the 13 governance checks include schema rejection, unknown-symbol
failure reporting, derived market freshness, emergency-stop readability and
live-execution-disabled across all venues. The trade-intent lifecycle still
refuses execution without approval; the R24 proof of that behaviour stands.

**Registry integration:** 7 MT5 capabilities registered and discoverable
(`mt5_demo_account_status`, `mt5_terminal_status`, `mt5_symbol_metadata`,
`mt5_market_snapshot`, `mt5_open_positions`, `mt5_trade_history`,
`mt5_propose_trade_intent`). **GGUF discovery: proven**, see D.

Status: **previously proven by real broker execution; current adapter, registry
and model integration verified; no new demo order was placed.**

---

## F. Binance

Three products, treated as distinct; all read-only, no API key used, no order
placed.

| Product | Endpoint family | Verified value | Contract model |
|---|---|---|---|
| Spot Testnet | `testnet.binance.vision/api/v3` | BTC/USDT 59,505.99 | `spot`, quote-settled |
| USD-M Futures Testnet | `testnet.binancefuture.com/fapi` | BTC/USDT 59,506.0 | `perpetual`, quote-settled, not inverse |
| COIN-M Futures Testnet | `testnet.binancefuture.com/dapi` | BTC/USD:BTC 59,416.8 | `inverse_perpetual`, **base-settled**, inverse |

COIN-M was `NOT_IMPLEMENTED` in R24; it is now **implemented and verified
read-only**, with explicit inverse-contract modelling rather than reusing USD-M
assumptions: the native symbol grammar `BTC/USD:BTC` is reported as
`symbol` and the caller's `BTC/USDT` as `requested_symbol`, so a USD-M symbol is
never silently reinterpreted.

**Execution:** `NOT_CONFIGURED` for all three. No Testnet API keys are present in
the environment, so no Testnet order was placed and none is claimed. Public
Testnet market data is not execution.

---

## G. Freqtrade

| Item | Actual state |
|---|---|
| Image / version | `freqtradeorg/freqtrade:stable`, API reports **2026.9** |
| Container | `freqtrade`, up, published only on `127.0.0.1:8080` |
| Strategy | `NiblitLabManager` |
| Trading mode | `futures`, margin `isolated`, exchange `binance`, stake USDT |
| Dry run | **`dry_run: true`** — simulated |
| Max open trades | 3 |
| Runtime state | `stopped` (3 dry-run trades still open — reported as observed) |
| Profit (dry-run) | `profit_closed_coin 187.64462818`, mean 2.98% |

Integration is through the documented REST API with basic auth. Credentials are
resolved server-side from `NIBLIT_FREQTRADE_USERNAME`/`PASSWORD` or from the
Freqtrade config referenced by `NIBLIT_FREQTRADE_CONFIG`; they are never logged,
returned, or included in a capability observation, and `show_config` is
whitelisted field-by-field so exchange keys cannot leak through the API surface.

`dry_run` is stated as simulated trading in every response and in the capability
description. It is never described as Binance Testnet execution.

**Execution ownership:** Freqtrade owns its internal strategy and order lifecycle
inside its own dry-run lane; Core owns authorization, risk and any live decision.
The native Binance adapter and Freqtrade are not pointed at the same account,
product and symbol, so duplicate submission cannot occur.

**Ingestion:** runtime status, open trades, count and profit are ingested.
Backtest and hyperopt ingestion are **not implemented**.

---

## H. Desktop: transparency and ambient intensity

The defect was real and structural. The stylesheet used
`var(--ambient-strength, 0.3)` and nothing ever set that property; the component
passed `data-strength`, which no rule consumed. The mark was therefore pinned at
the 0.462 fallback for every slider position.

Fixed by making the applied transparency the single authority. `SettingsPage`
(when previewing) and `AppShell` (when saved) both write `--ui-transparency` to
the document; `AmbientBackdrop` observes that element and derives
`i = (t/90)^1.25`, publishing `--ambient-mark-opacity`, `--ambient-field-opacity`,
`--ambient-orbit-opacity` and a brightness/drop-shadow curve.

Measured in the live page at 7 values (computed styles, not estimates):

| Transparency | intensity i | mark opacity | field opacity | image brightness |
|---|---|---|---|---|
| 0% | 0.000 | 0.160 | 0.200 | 0.92 |
| 15% | 0.106 | 0.241 | 0.311 | 0.978 |
| 30% | 0.253 | 0.352 | 0.466 | 1.059 |
| 45% | 0.420 | 0.479 | 0.641 | 1.151 |
| 60% | 0.602 | 0.618 | 0.832 | 1.251 |
| 75% | 0.796 | 0.765 | 1.000 | 1.358 |
| 90% | 1.000 | 0.920 | 1.000 | 1.470 |

Monotonic: yes. Bounded: yes. Persisted across reload: yes (each capture was
taken after setting the stored preference and reloading).

Visual evidence captured at 0%, 45% and 90%:
`r25-evidence/ui/r25-ui-00-solid.png` (fully solid, no ambient),
`r25-evidence/ui/r25-ui-45-mid.png` (glow through the chrome),
`r25-evidence/ui/r25-ui-90-max.png` (strong glow, text still legible).
15/30/60/75 were measured numerically but not screenshotted.

`tsc --noEmit` exit 0; `npm run build` exit 0 (1.22 s).

---

## I. Android

| Item | Value |
|---|---|
| APK | `D:/NiblitAIOS/releases/r25/niblit-mobile-v0.4.1-r25-debug.apk` |
| Package | `ai.niblit.mobile` |
| Version / code | **0.4.1 / 6** |
| SDK | min 26, target 35, compile 35 |
| ABI | none — pure Kotlin/Java, ABI-independent |
| Permissions | `INTERNET` only |
| Signing | debug certificate, v2 |
| Size / SHA-256 | 856,446 bytes / `b2a2eee07385b781bc655873249b948cb444a863264bf542b9130c96a479e444` |
| Source tree | `repositories/Niblit/android/NiblitMobile` — the newest `MainActivity.kt` of all Niblit copies (2026-11-29 01:35), the same lineage that produced the R24 APK |

**MEmu:** Microvirt MEmu at `C:/Program Files/Microvirt/MEmu`, CLI `memuc.exe`,
own ADB at `MEmu/adb.exe`. VM `MEmu` started (`memuc start -n MEmu`), Android 9
(SDK 28), x86_64, 1600x720 @ 240 dpi, `adbd` running as **root**, ADB serial
`127.0.0.1:21503` — the SDK `adb` saw no device; MEmu's own bridge was the
correct path.

**Install:** `adb install -r -d` → `Success`; `dumpsys package` confirms
`versionCode=6 minSdk=26 targetSdk=35 versionName=0.4.1`.

**Launch:** `am start -n ai.niblit.mobile/.MainActivity`; the window is focused
(`mCurrentFocus=...ai.niblit.mobile.MainActivity`). The rendered view hierarchy
(`uiautomator dump`) shows the real UI: *Niblit*, *AI OS • Market Intelligence*,
*Welcome to Niblit*, *● Private gateway · Sign in to connect*, and the nav
*Home / AI Chat / Market / Account*.

**Screenshots:** `adb screencap` returns a blank frame on this MEmu VM (host-GPU
compositing), so the view hierarchy is used as rendered-UI evidence;
`r25-evidence/android/r25-android-01-visible-text.txt` is the extracted text.
No pixel screenshot is claimed.

**Gateway connection: NOT VERIFIED.** `MainActivity.base()` requires an `https://`
gateway URL and explicitly rejects `localhost`/`127.0.0.1`; no trusted TLS
endpoint is provisioned for the loopback gateway, and no Client Portal
credentials were supplied. Diagnosed precisely rather than reported as a generic
blocker. Emulator root is available, so a TLS terminator with a CA installed into
the system store is the concrete next step.

---

## J. Architecture gaps that remain

| Gap | State | Dependency / next step |
|---|---|---|
| Native tool-call form with this model | Structured JSON used; native path intact but not exercised end-to-end | try a model/template that emits `tool_calls`; no code change needed |
| Planner JSON compliance at 3B | Intermittent 502 `tool planner returned invalid constrained JSON` (3/5–5/5 across runs) | larger planner model or grammar-enforced decoding; retries and token floor already in place |
| Binance Testnet execution | Configured but unavailable — no keys | Testnet keys, then Spot → USD-M → COIN-M at 1x isolated |
| Binance account/order surface | Not implemented (reads only) | needs valid Testnet credentials to be meaningful |
| COIN-M execution | Read-only only | same credential dependency |
| Freqtrade backtest/hyperopt ingestion | Not implemented | REST + results schema design |
| Android gateway auth | Blocked (TLS + account) | TLS terminator + CA + portal account |
| Mobile app benefits from R25 capabilities | App calls `/mobile/venues/*`; the R25 enrichments (COIN-M, Freqtrade detail) are not yet surfaced in the UI | small, additive |
| Cross-venue portfolio risk | Not implemented | needs accounts from ≥2 venues |
| OpenTelemetry cross-service tracing | Not implemented | Core/Cloud/adapters instrumentation |
| Memory provenance maturation | Partially existing | separate workstream |

---

## K. Dependencies

**Added: none.** Reused: `httpx` (already used by `venue_desk`), `ccxt` (already
used for Binance public data), FastAPI/Pydantic, React, Gradle 8.9 / JDK 17,
`uiautomator` and MEmu's own ADB. No version was changed and no lockfile was
regenerated.

---

## L. Tests and evidence

| Suite | Result |
|---|---|
| `scripts/r25_gguf_venue_discovery.py` | all 5 workflows pass individually; repeated full runs 5/5, 4/5, 3/5 (planner JSON compliance) |
| `scripts/r25_capability_governance_tests.py` | **13/13** governance/security checks pass, twice (before and after the final loop change) |
| Registry snapshot | 119 → **130** tools; 11 with provider `niblit.venue_desk` |
| UI `tsc --noEmit` | exit 0 |
| UI `npm run build` | exit 0 |
| Android `assembleDebug` | BUILD SUCCESSFUL (46 s) |
| Android install + launch | Success; focused; hierarchy rendered |
| MT5 demo order | **not placed** — R24 proof reused, as instructed |

Evidence (`D:/NiblitAIOS/r25-evidence/`):
`r25-gguf-venue-discovery.json`, `r25-governance-tests.json`,
`r25-ui-ambient-intensity.json`, `r25-android-release.json`, `android/` (view
hierarchy + visible text), `ui/` (screenshots).

Not run: native tool-call end-to-end, Binance/Coint-M execution, Android gateway
auth, Freqtrade backtest ingestion, load/performance tests.

---

## M. Security

* **No execution capability is published to the model.** Asserted against the
  live registry, not the source tree.
* `mt5_propose_trade_intent` is `medium` risk, `mutation`, and requires
  `command.venue_propose_intent`; without the grant it returns
  `authorization_required`.
* Options survived without loosening: schema validation still rejects unknown and
  missing keys; the loop still requires exactly one tool call; freshness and
  spread checks were not weakened.
* Freqtrade credentials are resolved server-side, never logged or returned, and
  `show_config` is field-whitelisted. Freqtrade listens only on loopback.
* Live trading is disabled at two independent layers (adapter and Core) and
  reported as `DISABLED` for every venue.
* Environments are kept distinct: `DEMO`, `TESTNET`, `DRY_RUN`. `dry_run` is
  never described as exchange execution.
* Android APK contains no secrets and requests only `INTERNET`.

---

## N. Preservation

No `git reset`, `git clean`, stash, force-checkout, revert, commit, push or
deploy. No untracked file was deleted. Core went from 99 to 102 dirty entries —
exactly the three new files — and every pre-existing modification (including the
earlier `MainActivity.kt`, `core_tool_runtime.py`, `server.py` edits) is intact.
UI remains 8 dirty, Cloud 25 dirty. The R24 evidence directory is untouched.

---

## O. Next highest-priority task

**Provision Android-to-gateway trust and authentication**, because it is the only
place where a required R25 outcome is blocked by infrastructure rather than by
code: the emulator is rooted, the APK is installed and launching, and the gateway
routes are already proven — the missing pieces are a TLS terminator with its CA
in the emulator system store and a Client Portal account. That unblocks the
entire Android runtime matrix (auth, session, registry tool discovery, Market
Desk, venue status, network recovery) in one step.

Second: Binance Testnet credentials, which convert three read-only products into
execution-tested ones.
