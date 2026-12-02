# R26-B continuation ledger

Prepared 2026-11-29. Continues `R26_*` without overwriting any earlier evidence.
Scope of this slice: the two items the previous assignment left unfinished — the
Core → Cloud advisory provenance defect, and the dead Lean service.

Statuses: Designed / Implemented / Unit-tested / Contract-tested /
Integration-tested / Runtime-verified / Packaged-verified / Partial / Blocked.

## Slice R26B-1 — advisory provenance (validation identity)

Requirement: ADR `2026-11-28_MODEL_REASONING_ADVISORY_EDGE` decision 5 — the
originating validation identity must be preserved end to end; a proposal is not
a validation.

Defect: `app/trading/reasoning_service.py::_base()` assigned
`uuid.uuid4().hex` to `validation_id`, and `ReasoningProposalRequest` had no
such field, so the originating identity could not even arrive. The value was
indistinguishable from a real GGUF validation record downstream.

Fix (owner: Cloud reasoning edge + Core producer; no new service, no migration):

| Change | File |
|---|---|
| `validation_id: str = ""` request field, ≤128, documented as echo-only | `Cloud app/trading/api_models.py` |
| `_base()` echoes `request.validation_id`, never mints; empty stays `""` | `Cloud app/trading/reasoning_service.py` |
| Contract description corrected (both copies kept byte-identical) | `Cloud app/trading/contracts/market_reasoning_proposal.schema.json`, `Core contracts/market_reasoning_proposal.schema.json` |
| `_originating_validation_id()` reads the decision's real id or `""` | `Core modules/market_reasoning_producer.py` |
| Off-contract refusal `advisor_validation_mismatch` when the echo differs | same |

The ledger needed no change: `reasoning_proposals` is keyed by `proposal_id`, so
the fabricated id had corrupted document provenance only, never the store.

Tests:
- `Core tests/test_market_reasoning_producer.py` + `test_market_reasoning_proposal.py` → **35 passed**
  (new: identity preserved through request → document → applied decision;
  no-validation is an explicit empty string; a minted identity is refused).
- `Cloud tests/test_reasoning_proposal_edge.py` + `test_trading_pipeline.py` → **94 passed**
  (new: echoed identity; absent validation is `""`, never a random id, and
  `proposal_id != validation_id`).
- Schema parity test (`test_schema_copies_are_identical`) passes: the two copies
  are byte-identical.

Status: **Contract-tested, Unit-tested, Runtime-verified** — see slice R26B-4 for
the authenticated Core → live-Cloud request against a real GGUF model.

## Slice R26B-2 — Lean analysis service live and supervised

Root cause of R26-B02: `config/runtime.r23.json` had **no Lean entry**, so no
supervisor existed and Core's client (`NIBLIT_LEAN_ANALYSIS_URL`) was disabled.

Changes:
- `config/runtime.r23.json`: new `lean` section (directory, module
  `niblit_lean_algos.analysis.api:app`, 127.0.0.1:8792, `/healthz`,
  60 s readiness); `NIBLIT_LEAN_ANALYSIS_URL` added to `core.env`.
- `scripts/niblit-runtime.ps1`: `Invoke-Lean` mirroring the existing Core
  pattern (duplicate-listener refusal, recorded PID, identity file, log files),
  `lean` added to `ValidateSet`, Start/Stop-Stack, `Show-Status`, `Show-Health`.
- `modules/lean_analysis_client.py`: a NaN/infinite candle used to escape as
  `ValueError` out of a function documented "never raises; failure is a status".
  Now refused as `non_finite_candles`, plus a defence-in-depth
  `lean_request_not_serialisable` branch. Dropping such a bar was rejected:
  it would silently shorten the dataset the analysis claims to describe.

Runtime verification (`r26b-evidence/lean-roundtrip.py`, 17/17 PASS):
- `GET /healthz` 200; `/analysis/manifest` publishes `niblit.lean-analysis/1`,
  indicator library 1.0.0 and five versioned algorithms.
- `POST /analysis/run` via **Core's own client**: status `ok`, contract
  identity, request id echoed, `dataset_sha256` + `feature_sha256`, 140 bars,
  algorithm version registry, schema-valid.
- Determinism: dataset digest `a40296fd…`, feature digest `5c555657…`, features
  and algorithm versions identical across two calls. (Body digest differs by
  design: it covers the echoed request id and `computed_at`.)
- Refusals: duplicate timestamp → 422 `duplicate_timestamp:139`; non-finite
  close → `non_finite_candles`; 10 bars → `insufficient_lookback`.
- Evidence: `D:/NiblitAIOS/r26b-evidence/lean-roundtrip.json`.
- `tests/test_lean_analysis_client.py` → **passed** (0 failures).
- Supervised start proven: `D:/NiblitAIOS/runtime-state/lean.{pid,identity}.json`,
  log `D:/NiblitAIOS/r22-logs/runtime-lean-20261129-112206.log`.

Note: `scripts/niblit-runtime.ps1 restart lean` printed its status table but the
wrapper command exceeded the 150 s shell budget; the service itself was already
healthy (healthz 200, PID recorded), so this is a wrapper/console issue, not a
service failure — still to be tidied.

Status: **Runtime-verified** for the analysis service. **Partial** for the full
§5 path: Core exposes no HTTP route or governed capability backed by the Lean
client (finding B13).

## Slice R26B-3 — Lean trading runtime (Core's "Lean service" on 8100)

`modules/trading_runtime_client.py` calls the Lean repo's own trading runtime
(`main.py` → `TradingRuntimeManager` + `api/trading_api.py`) on
`NIBLIT_TRADING_API_PORT` (default 8100); this is distinct from the analysis
service on 8792.

Observed failure: `Stage selected_backend failed: Paper account state could not
be recovered: paper_state.json`. That is **correct** engineering, not a bug: the
repo-root legacy file has `executions` but no `positions`, and `_restore()`
deliberately refuses to invent recovery.

Started with the account file Core itself configures
(`%LOCALAPPDATA%/Niblit/paper/account.json`, schema v2) →
`GET /health` = `healthy: true`, `state: ready`, backend `paper`,
`mode: paper`, `execution_enabled: true`, all ten boot stages completed.

Truthfulness note: `market_data.provider = "mock"`, exchange `binance`, swap,
5 m. This runtime is **not** connected to a live venue and produces no live
market claims. No funded/live trading enabled; no credentials fabricated.

Findings registered:
- **B14**: `multi_repo_orchestrator` starts `niblit-lean-algos` without
  `NIBLIT_PAPER_STATE_FILE`, so the managed start lands on the legacy file and
  fails the backend stage. That is why R26 saw no 8100 listener.
- The running instance was started manually with the correct environment; it is
  not yet supervised by the descriptor.

## Slice R26B-4 — live advisory edge (real GGUF, authenticated)

Runtime progress closed the market side only because two live defects were fixed:

1. **Cloud is fail-closed by design.** With no `NIBLIT_TRADING_SERVICE_TOKEN` the
   live trading router answered `503 service_auth_unconfigured` — "refuses all
   requests rather than run unauthenticated". Verified before the change, and
   kept: the token is now read by the supervisor from
   `D:/NiblitAIOS/secrets/trading-service.token` (outside every repository, never
   in `runtime.r23.json`, never logged) and shared with Core.
2. **Parallel model runtime (fixed).** `app/trading/model_access.py` built its own
   `ModelManager` from `config.model_map`, which was empty (`CloudConfig.models =
   0`) while the app's manager held 3 loaded models. Every advisory request
   therefore abstained `advisor_model_unavailable` / `model_id: unknown` in ~44 ms
   without any inference. Fix: `register_model_manager()` adopts the app's
   manager, the router passes `request.app.state.model_manager` to the service
   (preferring a manager that actually resolves an active model, otherwise the
   shared accessor), and the service never constructs a second runtime.

Live proof (`r26b-evidence/advisor-live.py` → `advisor-live.json`, 7/7 PASS):
- Authenticated Core producer → live Cloud: HTTP 200, `niblit.market-reasoning-proposal/1`.
- Real local GGUF: `model_id: llama3.2-1b` (not a mock, not a hosted model).
- `validation_id` is `""` when Core has no validation, and
  `r26b-live-validation-1` is echoed verbatim when it does.
- `proposal_id ≠ validation_id`; no `approved_override`; prompt and response
  digests present; `status: ok`; proposal carries no authority.
- Latency: cold 7 577 ms, warm 1 377 ms (see B16).

Tests after these changes: Cloud `test_reasoning_proposal_edge.py` (32, incl. a
new case proving the app's manager is the one that reasons) + `test_trading_pipeline.py`
(62) → **94 passed**; Core producer + Lean client → **passed** (0 failures).
Schema copies still byte-identical.

Discovered: `scripts/niblit-runtime.ps1 restart cloud` starts the entrypoint
`main.py`, which boots `CloudRuntime` and serves an app whose manager is not the
module-level `app.state.model_manager`; per-request wiring is what makes the model
truthful, so `register_model_manager()` alone is not sufficient.

## Blockers after this slice

| ID | State | Detail |
|---|---|---|
| B02 | **Partial** | Lean analysis live + supervised + roundtrip verified; trading runtime up manually; orchestrator env defect B14 |
| B13 | new | Core has no HTTP route/governed capability exposing the Lean client; only in-process callers can use it |
| B14 | new | Orchestrator's Lean start omits `NIBLIT_PAPER_STATE_FILE` (and control file) |
| B15 | new | Cloud OTLP exporter retries a non-existent collector on every test run; spans are lost (Gate 7 observability) |
| B16 | new | Advisory cold start 7 577 ms vs Core's 8 s advisor timeout — one cold request abstained `advisor_producer_timeout` at 8 388 ms. Either warm the default model at Cloud readiness or make the timeout explicit/configured; the current margin is ~400 ms |
| B17 | resolved | Parallel Cloud model runtime: `model_access` now adopts the app manager; the router passes it per request |
| B01 | open | Chat latency targets unmeasured this slice |
| B03 | open | Binance Testnet requires operator credentials |
| B05/B06/B07 | open | Stale desktop package, Android HTTPS auth unverified, Browser host packaging |

## Next dependency-ready slice

1. Close B16 (warm the default model at Cloud readiness, or configure the Core
   advisor timeout explicitly and document the cold-start budget).
2. Secure the whole Cloud trading router (ADR outstanding item), then re-run the
   refusal matrix (Cloud down / 401 / malformed / off-contract / expired /
   mismatched ids / stale data).
3. Wire Lean into Core as one governed capability + HTTP route (B13), and fix the
   orchestrator environment (B14).
