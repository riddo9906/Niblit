# Niblit architecture views (R18)

Describes the system as implemented on 2026-11-28, at six levels. Every node
names a real file; nothing here is aspirational. Where a level has no
implementation it says so.

## Level 1 — Ecosystem (system context)

```
                 ┌───────────────────────────┐
   operator ────▶│ Desktop (niblit-ui, Tauri)│
                 └────────────┬──────────────┘
                              │ HTTP (Core base URL)
                 ┌────────────▼──────────────┐        ┌────────────────┐
                 │ Core (niblit.exe / :5202) │◀──────▶│ MT5 terminal   │
                 │ orchestration + authority │  demo  │ (broker)       │
                 └───┬───────────────┬───────┘        └────────────────┘
        HTTP + schema│               │ HTTPS/HTTP + token
                     ▼               ▼
        ┌────────────────────┐  ┌──────────────────────────┐
        │ Lean Algos :8792   │  │ Cloud :8791              │
        │ deterministic math │  │ model + reasoning        │
        └────────────────────┘  └───────────┬──────────────┘
                                            │ loopback child process
                                 ┌──────────▼──────────────┐
                                 │ llama-server (llama.cpp)│
                                 │ Qwen3-4B-Q4_K_M.gguf    │
                                 └─────────────────────────┘
```

Trust boundaries: Desktop→Core and Core→Cloud are authenticated; Lean accepts a
token or loopback only; the llama.cpp server is loopback-only and unauthenticated
because it is a child process. The broker is reachable only through Core.

## Level 2 — Pillars and ownership

| Pillar | Owns | Does not own |
|---|---|---|
| Core (`D:/NiblitAIOS/repositories/Niblit`) | decision orchestration, strategy/risk/execution authority, evidence ledger, session lifecycle | indicator maths, model inference |
| Lean Algos (`niblit-lean-algos`) | indicator/statistical computation, signal rules and versions, dataset identity, backtesting and metrics | trade authority, model calls |
| Cloud (`niblit-cloud-server`) | model registry, inference runtime lifecycle, prompt construction, proposal production, model provenance | trade authority, market context |
| Desktop (`niblit-ui`) | presentation, runtime connection, operator controls | any business rule |

## Level 3 — Core systems

```
modules/core_trading_sessions.py      session lifecycle, risk, reconciliation
  ├─ modules/lean_analysis_client.py  quantitative evidence (port to Lean)
  ├─ modules/market_reasoning_producer.py  reasoning request (port to Cloud)
  ├─ modules/market_reasoning_proposal.py  proposal validation/application
  ├─ modules/strategy_manager.py      strategy assessment
  ├─ modules/funded_risk.py           deterministic funded-account policy
  ├─ modules/demo_autotrader.py       worker tick loop
  ├─ modules/telemetry.py             provider + W3C propagation  (R18)
  └─ modules/live_trading.py          default-deny live gate
```

Decision lifecycle states actually implemented: observation → assessment →
(quantitative evidence | unavailable) → (proposal | abstention) → strategy →
risk → intent (Core-owned session) → order claim → reconciliation → outcome.

## Level 4 — Lean subsystems

```
niblit_lean_algos/analysis/
  ├─ indicators.py     EMA/RSI/ATR/Supertrend/Bollinger/MACD/OLS/vol (series + scalar)
  ├─ models.py         wire models + ALGORITHM_VERSIONS
  ├─ registry.py       AlgorithmDescriptor per rule + manifest drift guard (R18)
  ├─ service.py        validation, features, signals, digests
  └─ api.py            POST /analysis/run, GET /analysis/manifest
niblit_lean_algos/evaluation/  (R18)
  ├─ datasets.py       identity (SHA-256 of canonical bars) + validation
  ├─ splits.py         development/validation/holdout, disjoint + ordered
  ├─ backtest.py       next-bar-open fills, stop-first ambiguity, costs
  └─ metrics.py        defined metrics + attribution + limitations
```

## Level 5 — Cloud managers

```
app/main.py ModelManager
  ├─ model_map (GGUF_MODELS_JSON / DEFAULT_MODEL_ID)
  ├─ engine_identity()              observed runtime, not inferred  (R18)
  └─ _engine_type()
       ├─ GGUFEngine                 in-process llama-cpp-python
       ├─ app/inference/llama_server LlamaServerEngine (R18)
       └─ Sidecar14BEngine / SharedGGUFEngine (existing, unchanged)
app/trading/reasoning_service.py    prompt, inference, schema check, ledger
app/trading/model_access.py         one accessor for manager/id/weights digest
app/trading/telemetry.py            spans + OTLP export
app/trading/validation_ledger.py    append-only SQLite, migrations
app/security.py                     read vs control access dependencies
app/inference/llama_server.py       process supervision + identity  (R18)
```

## Level 6 — Modules and interfaces

| Interface | Direction | Contract | Failure behaviour |
|---|---|---|---|
| `POST /analysis/run` | Core → Lean | `niblit.lean-analysis/1` JSON Schema | status recorded on decision; deterministic path continues |
| `POST /trading/reasoning/proposal` | Core → Cloud | `niblit.market-reasoning-proposal/1` | abstention; never silence |
| `ModelManager.chat()` | Cloud internal | `ModelEngineResult` | raises; reasoning service classifies and abstains |
| llama.cpp `/v1/chat/completions` | Cloud → runtime | OpenAI-compatible + `chat_template_kwargs` | `InferenceRuntimeError`, no retry, no fallback |
| `GET /trading/contract/status` | operator → Cloud | schema + telemetry + inference identity | reports `loaded: false` truthfully |

## Known absences (declared, not simulated)

* `/control/*` and `/market/*` — consumed by `ControlPlanePage.tsx` and
  `MarketDeskPage.tsx`; implemented nowhere.
* Correlated-exposure and portfolio-risk producers.
* A scheduled evaluation job and a dataset registry on disk.
* Core-hosted OTLP export verification (provider exists, export unobserved).
