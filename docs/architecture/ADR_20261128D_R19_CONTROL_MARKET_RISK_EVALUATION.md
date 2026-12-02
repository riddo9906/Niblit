# ADR-20261128D — R19: control plane, market services, risk, evaluation and delivery

- **Status:** accepted, implemented (see the state column of every item).
- **Date:** 2026-11-28.
- **Supersedes:** nothing. Extends ADR-20261128B (Lean interface) and
  ADR-20261128C (R18 runtime integration).
- **Scope:** Core, Lean Algos, Desktop. Cloud is unchanged except as an observed
  dependency.

## Context

R18 proved real GGUF inference, a versioned Lean analysis contract, Core
provenance retention, initial telemetry and Lean evaluation primitives. It also
recorded four concrete gaps:

1. `ControlPlanePage.tsx` and `MarketDeskPage.tsx` called `/control/*` and
   `/market/*`, and no pillar served them.
2. Correlated exposure, portfolio aggregation and a policy lifecycle did not
   exist.
3. Evaluation was library-level: no job identity, no persistence, no API.
4. No collector had ever received a span, and no SBOM, lockfile or build
   provenance existed.

The request for R19 was to make the existing desktop operational against real
backends, complete portfolio risk and governance, establish a genuine evaluation
lifecycle, and prove the runtime through observability and reproducible
delivery — without rebuilding R18 or fabricating results.

## Decision

### 1. Core owns the control and market surfaces; the UI contract is fixed

The TypeScript interfaces in `src/services/controlPlaneApi.ts` and
`marketApi.ts` were treated as the contract to satisfy, not as a suggestion to
redesign. Two new Core modules register on the existing FastAPI host
(`server.py`), reusing the same loopback/operator boundary the trading routes
already use:

- `modules/control_api.py` — `/control/*` (models, services, capabilities,
  audit, architecture, listeners, runtime).
- `modules/market_api.py` — `/market/*` (policy, strategies, observation,
  orders/positions/history, exposure, correlation, evaluation jobs, governance).

Consequences: the desktop was not rewritten; no new port, process or database
was added; Cloud did not gain ownership of Core's market state.

### 2. Honesty is structural, not editorial

Each surface reports what it observed:

- A service is `ready` only when its own readiness route answered 200 with a
  measured latency. Lean and Cloud are `unavailable` when they are not running.
- GGUF identity is read from the file: path, size, quantisation from the name,
  architecture and context length from the GGUF header, SHA-256 only after a
  verify action has computed it. Before that the digest is `null`, not a guess.
- Model load/unload returns HTTP 409 `model_lifecycle_owned_by_cloud`: the
  process is Cloud's, and Core will not start a second runtime on the same file.
- `market.data` reports the provider libraries that are actually importable; it
  does not claim a provider that is missing.
- `/market/observe` refuses `source=simulated` (409 `synthetic_data_refused`):
  a synthetic series must never sit beside real market evidence.
- `/market/positions` returns 503 when the trading runtime is absent rather than
  an empty list that would read as a flat account.
- `/market/positions/{id}/modify` is refused with
  `modify_not_implemented_by_owner`: Core has no stop-amendment path, and the
  API layer will not invent one.

### 3. Risk is calculation, separated from market data and execution

`modules/portfolio_risk.py` is pure: it accepts validated inputs and returns
numbers plus provenance, and it never reads a broker, database or network.

- Correlation is Pearson on **simple returns**, not price levels. All series must
  be aligned on the same clock; misalignment, a constant series, non-finite
  values or fewer than the minimum observations raise rather than return a
  plausible number. Symmetry, unit diagonal and finiteness are verified before
  the matrix is returned.
- Portfolio variance is `sigma_p^2 = w^T Sigma w` with signed exposure weights
  normalised by gross notional, and `Sigma = D R D` built from the correlation
  matrix and supplied volatilities. A correlation matrix is never treated as a
  covariance matrix.
- Exposure is aggregated per position, instrument, currency, strategy and
  instrument class, with gross/net notional, leverage, Herfindahl concentration
  and limit breaches. A position without a price or instrument mapping is an
  error: dropping it would understate risk.

### 4. Policy is a persisted state machine with separated approval

`modules/policy_lifecycle.py` implements
`DRAFT → VALIDATED → APPROVED → ACTIVE`, with `REVISED`, `SUSPENDED` and
terminal `REVOKED`. SQLite in WAL mode holds the current document and an
append-only transition ledger containing the full document at each transition.

- The owner may not approve their own policy.
- Activation requires a recorded approval identity.
- A revision increments the version and clears the approval, so a changed rule
  set cannot inherit the old sign-off.
- `REVOKED` is terminal: withdrawing a policy is not undone by reactivating it.

`modules/market_policy.py` persists the numeric execution gates (risk per trade,
concurrency, confidence floor, allowed symbols/sides, loss guard) and *enforces*
them in `/market/observe` through `eligibility()`. Strategy records are assembled
from the live `modules.demo_strategy.STRATEGIES` registry, so a record cannot
describe a rule that does not exist.

### 5. Evaluation: Lean computes, Core orchestrates and persists

`niblit_lean_algos.evaluation.api` adds `GET /evaluation/contract` and
`POST /evaluation/run` under the `niblit.lean-evaluation/1` contract: dataset
validation, chronological split, bar-by-bar backtest, metrics and a
`result_sha256`.

`modules/evaluation_jobs.py` owns the job: `CREATED → VALIDATING_DATASET → READY
→ RUNNING → COMPLETED`, with `FAILED` and `CANCELLED`. The dataset is stored once
by digest and referenced by every job that uses it. A job whose Lean dependency
is unavailable **fails**; it never falls back to a locally invented metric. A
cancelled job keeps its cancellation and discards a late result.

Cloud's stub `EvaluationEngine` was left untouched this pass: no API or UI caller
in the inspected trees consumes it (see deviations).

### 6. One process-level OTel provider, real receiver, real trace

Core and Lean each create at most one `TracerProvider` from `OTEL_EXPORTER_OTLP_*`
and no-op when unset. `tools/otlp_capture.py` is a local OTLP/HTTP receiver that
decodes protobuf with the official definitions, so the propagation claim is
checked against a receiver rather than asserted from configuration.

## Evidence

| Claim | How it was verified | State |
|---|---|---|
| Lean evaluation contract + computation | 10 API tests; live `POST /evaluation/run` | runtime-verified |
| Correlation/exposure mathematics | 14 tests incl. hand-computed Pearson, variance, currency conversion, refusal paths | unit-tested |
| Policy lifecycle | 10 tests incl. restart durability, illegal transitions, self-approval refusal | unit-tested |
| Evaluation jobs | 10 tests incl. persistence across reopen, late-result discard, Lean-unavailable failure | unit-tested |
| Control API | 13 HTTP tests incl. bearer auth, foreign-Origin refusal, read-only mode, real GGUF digest | contract-tested |
| Market API | 18 HTTP tests incl. policy enforcement, synthetic-data refusal, 503 without runtime | contract-tested |
| Live Core serving both surfaces | Real `uvicorn server:app`; `/control/models` returned 8 GGUF files with quantisation and context length; `/market/overview` returned policy v1 and 6 strategies | runtime-verified |
| Real market data → Lean → persisted result | `POST /market/backtest` on live `BTC/USDT` 5m bars (400 bars, holdout) completed with `result_sha256` and metrics (2 trades, net 50.94, 80 holdout bars) | runtime-verified |
| Cross-service trace | Core `niblit.core.decision` → `lean_analysis_request` → Lean `lean POST /analysis/run`, one trace id, correct parent ids, 8 spans captured | runtime-verified |
| Reproducible resolution | `uv lock` wrote `uv.lock` in Core (252 packages) and Lean (63 packages) | implemented |
| SBOM | CycloneDX 1.6 JSON for all four deliverables | generated |
| Desktop compiles against the real contracts | `tsc --noEmit` clean; `npm run build` succeeded | built |

## Deviations and limits

1. **Cloud stub retained.** `app/trading/evaluation_engine.py` still exists. No
   caller was found in the inspected trees (no route, no import from the trading
   pipeline, no UI call). Deleting it without a caller audit would be a silent
   contract change, so it is documented instead of removed. This is an open item,
   not a completed retirement.
2. **Model load/unload is not proxied.** Core refuses rather than forwarding to a
   Cloud route it has not contract-tested for that purpose.
3. **`GET /market/exposure` states its assumptions.** Contract size 1 and quote
   currency inferred from the symbol are recorded in the response; validated
   metadata is available through `POST /market/exposure`.
4. **Position modify unsupported.** No adapter operation exists; the API refuses.
5. **Execution remains two-phase.** `/market/execute` prepares a scoped proposal;
   `/market/session/activate` requires the exact acknowledgement literal. No
   route silently promotes a proposal to an order.
6. **Cloud spans.** Cloud already exports spans; this pass did not exercise a
   Cloud→collector trace, so the Cloud leg of Part 7 is configured but not
   demonstrated end to end.
7. **Build provenance is inventory, not SLSA.** The build information records
   source paths, resolved lockfiles, artifact digests and the actual interpreter;
   no SLSA level is claimed because the builder is a workstation, not a
   trusted build service.
8. **Desktop interaction not exercised.** The pages were compiled and the
   endpoints they call were exercised over HTTP, but no click-through of the
   running app was performed in this pass.
