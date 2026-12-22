# Niblit engineering documentation register

Last updated: 2026-11-28. Scope: the model-reasoning advisory edge
(Core → Cloud → Core) and the components it touches. This register records
*which* documented method was followed, *where* it is implemented, *how* it is
verified, and *what is still missing*. It is not a conformance claim: a row
marked "partial" or "not implemented" is a known deviation.

Legend for **State**: implemented · integrated · tested · runtime-verified ·
partial · not implemented. A capability is only "runtime-verified" if it ran as
two real processes over a real socket.

## Register

| # | Discipline | Governing document (edition/version) | Sections applied | Implementation decision | Files | Verification | State |
|---|---|---|---|---|---|---|---|
| 1 | Software architecture description | ISO/IEC/IEEE 42010:2022 | Stakeholders/viewpoints, correspondence rules, rationale (cl. 5–6) | Four owners declared (Core/Lean/Cloud/Desktop); the advisory edge is one correspondence: a schema-owned contract with a single producer and a single consumer; rationale recorded as an ADR | `docs/architecture/ADR_20261128_MODEL_REASONING_ADVISORY_EDGE.md` | Document review against cl. 6.10 rationale requirement | implemented |
| 2 | Interface contracts | JSON Schema 2020-12 (`json-schema.org/draft/2020-12`) | `$schema`, `$id`, `required`, `additionalProperties: false`, `const`, `enum`, `pattern`, `if/then/else`, `uniqueItems` | Contract is a schema file, not prose. Two byte-identical copies (Cloud + Core) validated with `Draft202012Validator`. Cross-field invariants JSON Schema cannot express (`expires_at > created_at`, evidence citation) are documented in `description` and enforced in code | `app/trading/contracts/market_reasoning_proposal.schema.json`, `app/trading/contract.py`, `contracts/market_reasoning_proposal.schema.json`, `modules/market_reasoning_producer.py` | Parity test (bytes equal), positive/negative schema tests, `if/then` abstention test | tested |
| 3 | Contract versioning | Semantic Versioning 2.0.0 | MAJOR on breaking wire change | Version lives in the `contract` const (`…/1`); a mismatch is refused with `unsupported_contract_version` (422), never coerced | `app/security.py`-guarded route, `modules/market_reasoning_proposal.py` (`CONTRACT`) | `test_unsupported_contract_version_is_refused`, `test_contract_mismatch_is_refused` | tested |
| 4 | HTTP semantics | RFC 9110 (HTTP Semantics), RFC 9111 not used | Method semantics (POST non-idempotent), status code classes, `Authorization`, custom headers | `POST /trading/reasoning/proposal`; 200 document, 401/422/503 problems; correlation via `X-Request-Id`; contract digest via `X-Niblit-Contract` | `app/trading/router.py` | TestClient cases per status; live curl 401/200 | runtime-verified |
| 5 | Problem details | RFC 9457 (obsoletes RFC 7807) | `type`, `title`, `status`, `detail`, `instance`, extension members, `application/problem+json` | Custom `Problem` exception + one app-level handler; extension members `code` and `WWW-Authenticate`; OpenAI-compatible routes keep their legacy shape deliberately | `app/problem_details.py`, `app/security.py`, `app/main.py` | Content-type and body assertions; live curl output | tested + runtime-verified |
| 6 | API engineering | FastAPI 0.161.1 documented dependency injection, Pydantic 2.14 models | `Depends`, router-level dependencies, `ConfigDict(extra="forbid")`, `Field` bounds, `responses` documentation | Auth is attached to the route's dependency structure, not re-implemented per handler; request models reject unknown fields; no business logic in the route beyond mapping | `app/trading/router.py`, `app/trading/api_models.py`, `app/security.py` | 422-on-extra-field test; auth tests | tested |
| 7 | Distributed systems | RFC 9110 §15 (status semantics), OWASP API Security Top 10 2023 (API2/API8) | Explicit timeouts, no retry storm, correlation id, faithful error classification | Core uses explicit connect/read timeouts (2 s / 8 s default, configurable, capped), `trust_env=False`, `follow_redirects=False`; response must echo the requested `decision_id`; timeouts and auth failures are distinct reasons | `modules/market_reasoning_producer.py` | Loopback-server tests: timeout, 401, 5xx, wrong decision id | tested |
| 8 | Application security | OWASP ASVS 4.0.3 (V2, V4, V7) / CWE-1188 | Authentication required, constant-time comparison, no insecure default, no secret in telemetry | Service token read only through `app.config`; `hmac.compare_digest`; unset token = refuse every request (503); minimum length enforced; token never logged or attached to spans | `app/security.py`, `app/config.py` | Unset-token test (503), wrong-token test (401), trace-serialisation assertion | tested |
| 9 | Algorithmic trading controls | MiFID II RTS 6 — Del. Reg. (EU) 2017/589, Art. 5 (records), 12 (kill), 15 (pre-trade), 17 (post-trade) | Change records, pre-trade gates, evidence retention | Model output may only *withhold* an order; approval requires model verdict **and** deterministic risk; intents cite the validation that authorised them and refuse to exist without one | `app/trading/trade_intent.py`, `app/trading/pipeline.py`, `modules/market_reasoning_proposal.py` | Intent-identity tests, forced-approval-free test, pipeline gate source invariants | tested |
| 10 | Model risk governance | SR 11-7 / OCC 2011-12; NIST AI RMF 1.0 (AI 100-1) + Generative AI Profile (NIST AI 600-1) | Model inventory fields, validation evidence, outcome monitoring, documented limitations | Each model-influenced record carries `model_id`, weights/prompt/response digests, evidence ids, producer, TTL and correlation id; `unknown` is used rather than a fabricated identity; limitations stated in the ADR | `app/trading/reasoning_service.py`, `app/trading/model_access.py`, `app/trading/validation_ledger.py` | Ledger round-trip, digest assertions, `unknown`-model test | partial (no evaluation dataset, no drift monitoring) |
| 11 | Persistence | SQLite documentation: transactions, WAL, `PRAGMA user_version`, `PRAGMA foreign_keys` | Atomic migration per version, WAL journal, append-only writes, conflict detection | Numbered migration scripts under `BEGIN IMMEDIATE … COMMIT`, `user_version` set inside the same transaction; `INSERT` (not `INSERT OR REPLACE`); identical replay is idempotent, conflicting payload is refused | `app/trading/validation_ledger.py` | v1→v2 upgrade test, fresh-DB version test, replay and conflict tests | tested |
| 12 | Observability | OpenTelemetry specification + SDK 1.45.2 (traces, attributes, span status) | Span names per pipeline stage, attribute hygiene, exception recording | Real SDK spans named for the required chain; attributes limited to identity, contract, latency, error class; prompt text never attached; status route reports whether a provider/exporter exists instead of implying export | `app/trading/telemetry.py`, `app/trading/pipeline.py`, `app/trading/reasoning_service.py` | In-memory exporter test asserting span names and attributes; live `contract/status` shows `provider_configured: false` | partial (no exporter configured in runtime) |
| 13 | Testing | ISO/IEC/IEEE 29119-3 (documentation), pytest 8.4, contract + failure-path testing | Test basis, expected results, traceability | Each test file states what it proves and what it does not; failure paths are first-class (timeout, 401, 5xx, off-contract, mismatch, expiry); no mock is presented as runtime proof | `tests/test_reasoning_proposal_edge.py`, `tests/test_market_reasoning_producer.py`, `tests/test_model_gate_invariants.py` | 86 Cloud cases + 61 Core cases green | tested |
| 14 | Supply chain | PEP 621 / pip requirements pinning; SLSA v1.0 (not adopted) | Reproducible dependency set | New dependencies pinned to the installed version (`jsonschema==4.26.0`, `opentelemetry-sdk==1.45.2`, Core also `httpx==0.28.1`) | `niblit-cloud-server/requirements.txt`, `Niblit/requirements.txt` | Version check against the interpreter | partial (no hashes, no SBOM, no provenance attestation) |
| 15 | Numerics / quantitative correctness | Not yet applicable to this edge | — | The advisor performs no arithmetic on the decision; all numbers come from Core's deterministic assessment or the model's own stated confidence, which the schema bounds to [0,1] | — | Schema bounds test | not implemented (Lean Algos numerical work untouched) |

## R17 addendum — 2026-11-28 (Lean analysis + operational hardening)

| # | Discipline | Governing document | Sections applied | Implementation decision | Files | Verification | State |
|---|---|---|---|---|---|---|---|
| 16 | Numerical computation | Published indicator definitions (EMA, Wilder RSI/ATR, Supertrend, Bollinger, MACD, OLS) | Formula, seeding convention, unit of the output | Pure-Python, stdlib-only implementation with documented seeding; a value that cannot be computed is `None`/absent, never zero | `niblit-lean-algos/niblit_lean_algos/analysis/indicators.py` | Reference re-implementations + Hypothesis bounds (bounds, RSI range, band ordering, ATR ≥ 0) | tested |
| 17 | Quantitative contract | JSON Schema 2020-12, SemVer | `const` version, per-algorithm version map, `if/then` (no features when not `ok`) | Result is evidence only; every signal names its algorithm and version; digests of input and output | `contracts/lean_analysis.schema.json` (Lean + Core copies) | Byte-identical copies test; `Draft202012Validator` on real output in both trees | tested |
| 18 | Property-based testing | Hypothesis documentation (`@given`, `@settings`, strategies) | Strategies for price series, bounded integers; deadline disabled for numerical work | Properties assert invariants an implementation cannot fake (bounds, ordering, range), not restatements of the code | `niblit-lean-algos/tests/test_analysis_service.py` | 36 cases green, including 5 property tests at 40–60 examples | tested |
| 19 | Service access control | OWASP ASVS 4.0.3 V2/V4 | Authentication, constant-time compare, explicit refusal | Lean: token when configured, otherwise loopback-only with remote refused (403). Cloud: router-level read dependency (loopback or token) plus control-plane dependency (token always) | `niblit_lean_algos/analysis/api.py`, `app/security.py`, `app/trading/router.py` | HTTP-level tier tests + unit tests with a non-loopback caller | tested + runtime-verified |
| 20 | Browser workspace extension (R21 follow-up) | JSON Schema 2020-12, Tauri v2 multi-webview + WebView2 `WebResourceRequested` docs, EasyList filter syntax, Ruffle 0.8.0 docs, Windows DPAPI docs | Additive contract defs, network-layer request filtering, one-time Core approval binding, OS-store encryption, untrusted page labeling | Core owns settings, history, vault metadata, action audit and the governed browser tools on the existing `LlmToolLoop`; Rust owns rendering and executes only approved actions in the active child view; ad/tracker requests are blocked at the WebView2 network layer; Flash runs only through locally bundled Ruffle with limits stated | `modules/browser/settings.py`, `history.py`, `vault.py`, `action.py`, `tools.py`, `modules/browser_api.py`, `contracts/niblit.browser-workspace-1.schema.json`, `niblit-ui/src-tauri/src/browser.rs`, `niblit-ui/src/pages/BrowserPage.tsx`, `docs/architecture/BROWSER_WORKSPACE_R21_EXTENSIONS.md` | `tests/test_browser_extensions.py` (10 passed), `cargo test --lib browser` (7 passed), `npx vitest run browser-extensions workspace-browser`, `npm run build`; live Tauri UI run pending | tested |
| 20 | Network posture | OWASP ASVS V14 / CWE-1188 | Secure default, environment-specific opt-out | Code default in `app/config.py` is `0.0.0.0`; the local runtime descriptor sets `NIBLIT_CLOUD_BIND_HOST=127.0.0.1` and `NIBLIT_PORT=8791`; container/Fly manifests set `0.0.0.0` explicitly | `app/config.py`, `config/runtime.r23.json`, `fly.toml`, `Dockerfile` | Config default test + manifest inspection | implemented |
| 21 | Telemetry export | OpenTelemetry SDK 1.45.2 + OTLP/HTTP exporter 1.45.2; `OTEL_EXPORTER_OTLP_ENDPOINT` convention | `TracerProvider`, `Resource` (service.name/version), `BatchSpanProcessor`, `force_flush` | Exporter configured from the standard env convention at app start; absence is reported in `/trading/contract/status`, never implied | `app/trading/telemetry.py`, `app/main.py` | Local OTLP collector test (`/v1/traces`, `application/x-protobuf`) + live run where the collector received 2 exports (1859 and 3166 bytes) | runtime-verified |
| 22 | Dependency pinning | pip requirements pinning | Exact versions for new dependencies | `jsonschema==4.26.0`, `opentelemetry-sdk==1.45.2`, `opentelemetry-exporter-otlp-proto-http==1.45.2`, `httpx==0.28.1`, `hypothesis` (dev) | `*/requirements.txt`, `pyproject.toml` | Version check against the interpreter | partial (no hashes/SBOM) |

### Revised outstanding list after R17

1. Cloud `lean_bridge.py` still reads a signal file and is still used by the Cloud
   pipeline's own proposal stage; it is superseded for Core evidence but not yet
   removed or re-pointed at `POST /analysis/run`.
2. Core has no OpenTelemetry provider of its own, so the Lean and advisor hops
   performed inside Core are not exported as spans.
3. No backtesting, dataset separation (train/validation/holdout/forward), or
   outcome attribution exists for strategies, algorithms or model proposals.
4. `correlated_exposure` still has no producer.
5. `niblit-ui` was not modified; it still displays whatever its existing API
   clients return, and no new Lean/model state has been surfaced there.
6. No lockfile with hashes, no SBOM, no SLSA provenance.
7. The model's approve/reject branch remains unverified against real GGUF
   inference: no model is installed in this environment.

## Explicitly not claimed

- **Not a regulatory certification.** RTS 6 and SR 11-7 are used as engineering
  targets for what the code records and refuses; no competent-authority
  conformance has been assessed.
- **Not verified inference.** The live demonstration ran without a GGUF model, so
  the observed Cloud answer was a fail-closed abstention
  (`advisor_model_unavailable` / `advisor_model_inference_error`). The
  approve/reject branches are exercised only with a fake model object.
- **Not a real Lean bridge.** `app/trading/lean_bridge.py` still reads signal
  files and applies rule-based fallbacks.

## Outstanding deviations, in priority order

1. `/trading/*` read routes (portfolio, history, market state) are unauthenticated;
   only the new control-plane route is guarded.
2. `app/config.py` defaults the bind host to `0.0.0.0`; loopback default not yet
   applied.
3. No OTel exporter configured anywhere, so production spans are discarded.
4. `correlated_exposure` has no producer; portfolio-level concentration checks
   are therefore advisory only.
5. Backtest, holdout and forward-evidence gates for the model's actual
   discriminative power do not exist.
6. `Niblit` lockfile still has no pinned versions (only requirement floors).
7. The Cloud pipeline's `gguf_validator` and `reasoning_service` issue two
   different prompts for two different questions; the relationship between them
   is documented but not yet evaluated.

## R18 addendum — 2026-11-28 (runtime integration and ownership reconciliation)

| # | Discipline | Governing document | Sections applied | Implementation decision | Files | Verification | State |
|---|---|---|---|---|---|---|---|
| 20 | Architecture description | ISO/IEC/IEEE 42010:2022 | Viewpoints, correspondence, rationale (cl. 5–6) | Six-level views naming real files; every cross-pillar edge is one correspondence with a named contract; absences listed explicitly | `docs/architecture/R18_ARCHITECTURE_VIEWS.md`, `ADR_20261128C_R18_RUNTIME_INTEGRATION.md` | Document reviewed against the source tree | implemented |
| 21 | ML runtime lifecycle | llama.cpp server documentation (release b9205), OpenAI-compatible API | Model load/unload, `/health` readiness, `--jinja` chat template, `response_format`, context limits | Cloud supervises one `llama-server` child process per GGUF file on a loopback ephemeral port; readiness requires `/health` `ok`; readiness failure stops the process and raises | `app/inference/llama_server.py`, `app/main.py` (`_engine_type`, `engine_identity`) | Unit argv/refusal tests; real Qwen3-4B generation verified through Cloud HTTP | runtime-verified |
| 22 | Model identity | NIST AI RMF 1.0 (AI 100-1) MAP/MEASURE; SR 11-7 inventory fields | Identify by artefact, not display name | Model id + weights SHA-256 + runtime version + binary path + context/GPU profile + prompt/response digests recorded per proposal | `app/inference/llama_server.py` (`identity`), `app/trading/model_access.py`, `app/trading/reasoning_service.py` | `weights_sha256` equals file digest; live proposal carries all digests | runtime-verified |
| 23 | Provenance retention | NIST AI 600-1 (provenance), RFC 9110 §8 (representation metadata) | Reconstruction from identifiers | Core copies contract, validation id, TTL, rationale and prompt/response/weights digests onto the decision record | `modules/market_reasoning_proposal.py` (`provenance`) | Live chain shows the full record; 14 proposal tests green | runtime-verified |
| 24 | Distributed tracing | OpenTelemetry spec + Python SDK 1.45.2; W3C Trace Context | Provider/resource, span attributes, context propagation, shutdown flush | One provider per process created from `OTEL_EXPORTER_OTLP_*`; no-op when unset; `inject()` writes `traceparent` to Lean and Cloud requests | `modules/telemetry.py`, `modules/lean_analysis_client.py`, `modules/market_reasoning_producer.py`, `modules/core_trading_sessions.py` | 3 telemetry tests (disabled, configured, idempotent) | partial (no collector run; export unobserved) |
| 25 | Algorithm description | ISO/IEC/IEEE 42010 rationale; reproducible-research documentation practice | Identity, assumptions, seeding, complexity | Frozen `AlgorithmDescriptor` per rule with mathematical definition and lookback function; manifest fails on drift | `niblit_lean_algos/analysis/registry.py`, `analysis/service.py` | 6 registry tests incl. drift rejection | tested |
| 26 | Dataset identity | Published hashing practice; JSON Schema 2020-12 (adjacent) | Canonical serialisation, deterministic digest | SHA-256 over canonical bar arrays; digest states identity/integrity only, never accuracy | `niblit_lean_algos/evaluation/datasets.py` | Determinism + content-sensitivity tests | tested |
| 27 | Evaluation methodology | Standard backtesting methodology (no-look-ahead, next-bar fills, cost modelling, chronological splits) | Execution model, cost model, ambiguity handling, split discipline | Signals on closed bar *i*, fill at *i+1* open; stop assumed first on ambiguity; costs both sides; contiguous non-overlapping splits | `niblit_lean_algos/evaluation/{backtest,splits}.py` | No-look-ahead index assertions, cost-sensitivity test, reproducibility test | tested |
| 28 | Performance metrics | Definitions published with each metric | Win rate, profit factor, expectancy, drawdown, R-multiple, per-trade Sharpe | Metrics computed from closed trades with assumptions and limitations returned alongside; Sharpe withheld below 10 trades; not annualised | `niblit_lean_algos/evaluation/metrics.py` | Hand-computed value test; null-when-undefined test | tested |
| 29 | Testing discipline | ISO/IEC/IEEE 29119-3; pytest 8.4; Hypothesis | Layered tests, stated scope, real vs mocked distinction | Unit tests never spawn processes; the only real-inference test is opt-in and skipped without a binary and model | `tests/test_inference_runtime.py`, `tests/test_core_telemetry.py`, `niblit-lean-algos/tests/test_evaluation.py` | See the R18 verification section of the report | tested + runtime-verified |
| 30 | Architectural honesty | OWASP ASVS V14 (configuration), ISO 42010 correspondence rules | Status must reflect observation | `/trading/contract/status` separates `registered` from `loaded`; unbacked UI routes are declared, not simulated | `app/trading/router.py`, `docs/architecture/R18_ARCHITECTURE_VIEWS.md` | Live status before/after a request shows the transition | runtime-verified |

### R18 outstanding deviations

1. `/control/*` and `/market/*` have no producer; `ControlPlanePage.tsx` and
   `MarketDeskPage.tsx` therefore cannot display real state. Owner: Core.
2. Cloud `app/trading/evaluation_engine.py` is a stub superseded by the Lean
   evaluation subsystem but still present and callable.
3. No OTLP collector was run for Core or Cloud in this pass.
4. Correlated exposure, portfolio aggregation and policy lifecycle remain
   unimplemented.
5. No lockfile hashes, SBOM or build provenance were produced.
6. Lean still does not execute QuantConnect or Freqtrade strategies.

## R19 addendum — 2026-11-28 (control plane, market services, risk, evaluation, delivery)

| # | Discipline | Governing document | Sections applied | Implementation decision | Files | Verification | State |
|---|---|---|---|---|---|---|---|
| 31 | API design | OpenAPI 3.1; RFC 9110 (methods, status codes); RFC 9457 (problem details shape) | Resource naming, method semantics, refusal status codes | `/control/*` and `/market/*` are registered on the existing Core host; refusals use 409/422/403 with a `code` and a human-readable `detail`; no route invents a success for an operation the owner cannot perform | `modules/control_api.py`, `modules/market_api.py`, `server.py` | 31 HTTP tests across the two surfaces | contract-tested |
| 32 | Authentication and authorisation | OWASP API Security Top 10 2023 (API1, API2, API5, API8); OWASP ASVS 4.0.3 V2/V4 | Token or loopback boundary; read/write separation; object-level checks; origin restriction | Bearer token when `NIBLIT_CONTROL_API_TOKEN` is set, otherwise loopback plus known UI origins; mutations refused in read-only mode; every control appends an audit entry | `modules/control_api.py` (`guard`, `AuditLog`) | Token-required, foreign-origin, read-only, audit-content tests | tested |
| 33 | Numerical risk | Published correlation and portfolio-variance definitions; ISO/IEC/IEEE 29119-4 (test techniques) | Pearson on returns; symmetry/unit-diagonal/finiteness; `w^T Sigma w` | Correlation on simple returns with no imputation; covariance from `D R D`; variance from signed weights over gross notional; refusals instead of plausible numbers | `modules/portfolio_risk.py` | 14 tests incl. hand-computed Pearson and variance, refusals for misalignment, constants and missing prices | unit-tested |
| 34 | Governance lifecycle | ISO/IEC/IEEE 12207:2017 (transition and change control); ISO 42010 (decision records) | Append-only state transitions; separation of duties; revision identity | `DRAFT→VALIDATED→APPROVED→ACTIVE` with `REVISED`/`SUSPENDED`/terminal `REVOKED`; owner cannot self-approve; revision clears approval; full document stored per transition | `modules/policy_lifecycle.py`, `modules/market_policy.py` | 10 lifecycle tests incl. restart durability and illegal transitions | unit-tested |
| 35 | Evaluation lifecycle | ISO/IEC/IEEE 29119-3 (test process artefacts); published backtesting methodology | Persistent job identity, state machine, cancellation, dataset identity | Lean computes under `niblit.lean-evaluation/1`; Core persists the job, the dataset (by digest) and the result digest; Lean unavailability fails the job | `modules/evaluation_jobs.py`, `niblit_lean_algos/evaluation/api.py` | 10 job tests + 10 Lean evaluation tests + one live backtest on real market bars | runtime-verified |
| 36 | Observability | OpenTelemetry Python SDK and OTLP/HTTP exporter; W3C Trace Context | One provider per process; batch processor; context extraction on the server side | Core and Lean create one provider each and no-op when unset; Lean joins the caller's trace; a local OTLP/HTTP receiver decodes protobuf for verification | `modules/telemetry.py`, `niblit_lean_algos/telemetry.py`, `tools/otlp_capture.py` | 8 spans captured; Core root and Lean server span share one trace id with correct parentage | runtime-verified |
| 37 | Supply chain | CycloneDX 1.6 specification; PEP 621 (project metadata); npm lockfile v3 | Component inventory, purl identity, hashes, limitation disclosure | `tools/generate_sbom.py` inventories installed distributions, Node lock entries, native binaries and model assets; it states that it describes the resolved environment rather than a reproducible lock | `tools/generate_sbom.py`, `artifacts/*-sbom.json` | Four SBOMs generated (118/118/119/168 components) | generated |
| 38 | Reproducible delivery | uv lockfile format; SLSA v1.1 (provenance principles, no level claimed) | Resolved dependency graph; artifact identity; builder disclosure | `uv lock` produced `uv.lock` for Core (252 packages) and Lean (63); provenance records source path, lock identity, artifact digests and the actual interpreter, and claims no SLSA level | `uv.lock` (Core, Lean), `tools/generate_sbom.py` | `uv lock` exit 0 in both repositories; SBOM digests match the files | implemented |

### R19 deviations

1. Cloud `app/trading/evaluation_engine.py` is retained pending a caller audit;
   no consumer was found in the inspected trees.
2. Core does not proxy model load/unload to Cloud; the action is refused with the
   owning pillar named.
3. `GET /market/exposure` discloses its instrument-mapping assumptions; validated
   metadata is accepted by `POST /market/exposure`.
4. Position stop/target modification has no owner implementation and is refused.
5. Cloud's telemetry export was not exercised against the local collector.
6. Build provenance is inventory plus artifact hashes; no SLSA level is claimed.
7. Desktop pages compile and their endpoints were exercised over HTTP, but no
   click-through of the running application was performed.

## R20 — Internet Manager and Memory Intelligence (2026-11-28)

| # | Item | Owner | Implementation | Evidence |
|---|---|---|---|---|
| 39 | Research request lifecycle and orchestration | Core | `modules/internet/orchestrator.py`, `modules/internet/api.py` | `tests/test_internet_r20.py`; live `research-fedfed3c66cc4e83` |
| 40 | Query planning (deterministic decomposition, budget, deadline) | Core | `modules/internet/plan.py` | `test_query_planning_decomposes_the_demo_objective` |
| 41 | Provider registry with declared availability | Core | `plan.py` (`wikipedia`, `seed_urls`, configured JSON, `internet_manager`) | `GET /internet/capabilities`; `test_registry_reports_unavailable_providers_without_pretending` |
| 42 | SSRF-safe acquisition, robots, caching, size/time limits | Core (guard from R18 `governed_research`) | `modules/internet/acquire.py` | `test_url_guard_blocks_private_and_non_http`; live fetches |
| 43 | HTML/PDF extraction with parser identity and passages | Core | `acquire.py` (`lxml.html`, `pypdf`) | 107 passages across 4 documents in live run |
| 44 | Lexical index and retrieval (FTS5/BM25) | Core | `modules/internet/store.py` | `test_store_lexical_index_and_delete`; live `passages_indexed` |
| 45 | Evidence, claims and citation validation | Core | `orchestrator.py` (`validate_citation`) | 24/24 and 3/3 live citations resolved; `test_tampered_quote_is_reported_unresolved` |
| 46 | Retrieval metrics (precision/recall/MRR/nDCG/RRF) | Lean | `niblit_lean_algos/evaluation/retrieval.py`, `/evaluation/retrieval` | `tests/test_retrieval_metrics.py` (5 passed); live POST |
| 47 | Versioned memory records and lifecycle | Core | `modules/memory_intel/store.py`, `engine.py` | `tests/test_memory_intel_r20.py`; live archive/restore/delete |
| 48 | Ingestion with unit normalisation, subject resolution, conflicts | Core | `engine.py` (`ingest_research`, `match_subject`) | live ingestion; `test_contradiction_creates_new_version_and_preserves_history` |
| 49 | Memory retrieval with filters, provenance and supersession reporting | Core | `engine.py` (`retrieve`) | live `/memory/search`; `test_retrieval_filters_and_reports_superseded_as_excluded` |
| 50 | Deletion propagation and manifest | Core | `store.purge` | live delete manifest; `test_deletion_purges_records_links_and_index` |
| 51 | Shared contracts | Core | `contracts/*.schema.json` | Draft 2020-12 validation in both test modules |
| 52 | Desktop research/memory workspace | Desktop | `src/services/intelApi.ts`, `src/pages/IntelPage.tsx`, `App.tsx`, `AppShell.tsx` | `tsc --noEmit`, `npm run build`, live `/intel`; `artifacts/r20-intel-memory.png` |
| 53 | Architecture decision record | Core | `docs/architecture/ADR_20261128E_R20_INTERNET_MEMORY.md` | this register |

### R20 outstanding

1. Semantic retrieval is refused, not implemented: no verified embedding
   contract for the installed Cloud build.
2. Model-assisted extraction/synthesis not exercised (Cloud not running).
3. Contradiction across two real documents not produced live; versioning and
   condition handling are test-verified and lifecycle operations are live.
4. DNS pinning for rebinding resistance not implemented (see ADR §6).
5. Telemetry: research and memory spans are not yet instrumented, so a
   three-pillar R20 trace does not exist (R19's Cloud-leg gap remains).
6. Desktop verified in the Vite/browser surface at `/intel`; the packaged Tauri
   application was not rebuilt or click-tested.

## Governing directive — Unified Evolution (GOV-01)

Adopted 2026-11-28 at operator request. It governs every Niblit engineering task
from this point on, not only the milestone that introduced it.

> All existing Niblit layers, subsystems, managers, modules, capabilities,
> interfaces and code are part of the evolving architecture. They must never be
> casually bypassed, replaced, abandoned or left indefinitely deprecated in
> favour of newly created parallel implementations. Inspect and understand their
> purpose, dependencies, ownership and current condition. Enhance and modernise
> them using current official documentation, officially documented engineering
> disciplines, security practices, compatibility methods and verifiable
> implementation procedures. Where replacement is genuinely necessary, implement
> a controlled migration with tested compatibility, preserved data, documented
> decisions and verified removal of obsolete components.

The target end state is one coherent AI operating environment (Market Desk,
Chat, Research, Learning/Studying, Building/Construction, Work/Business, Code,
Planning, Architecture/Design, Creativity), each workspace with its own
interface, tools, skills, plugins, workflows and domain capabilities, all using
the shared native AI architecture: local models, managed inference, memory,
Internet Manager, Lean algorithms, security, evaluation and observability.
Workspaces cooperate through explicit contracts and shared orchestration, and a
single feedback loop connects intent → planning → execution → verification →
evaluation → feedback → authorised memory → continuous improvement.

### Compliance rules derived from GOV-01

1. **Extend before adding.** A new module is justified only when no existing
   owner can carry the responsibility. The owner and the reason are recorded.
2. **No parallel implementations.** One authentication policy, one HTTP
   transport, one research store, one memory store, one inference runtime.
3. **No silent deprecation.** A component is removed only with a verified
   replacement path, preserved data and a documented decision.
4. **No superficial tab theatre.** A workspace is complete only when its
   capability is implemented, tested and verified against real runtime
   behaviour; a navigation entry is not a capability.
5. **Contracts at every seam.** Cross-pillar and cross-workspace interaction
   uses versioned contracts; UI state is never treated as system of record.
6. **Feedback loop is mandatory.** Every capability defines how intent,
   planning, execution, verification, evaluation, feedback, memory and
   improvement are connected, or states explicitly which link is missing.
7. **Verification honesty.** Designed / Implemented / Tested / Runtime-verified
   / Packaged-verified are reported separately; nothing is claimed beyond its
   evidence.

### R21 completion record (2026-11-28)

Decision record: `ADR_20261128F_R21_four_pillar_integration.md`.
No service, port, database server or parallel acquisition stack was added: every
capability below extends an existing layer, per GOV-01 rules 1–3.

| Capability | Classification | Evidence |
| --- | --- | --- |
| Connection-bound DNS/IP pinning and per-hop revalidation in acquisition | Implemented, unit-tested, runtime-verified (refusals) | `tests/test_internet_r21.py`; `r21-evidence/demo-security.log` (metadata, loopback, RFC1918, `file:` each `failed:blocked_destination` with reason) |
| Embedding identity contract (Cloud provider + Core validation + versioned vectors) | Implemented, unit-tested, contract-tested, runtime-verified | `contracts/niblit.embedding-1.schema.json`; `GET /v1/embeddings/model` and a real 384-dim embed; research `retrieval.index` records model id, revision and weights SHA-256 |
| Explicit lexical / semantic / hybrid retrieval with no silent substitution | Implemented, unit-tested, runtime-verified | `demo-hybrid-research.log`: `executed_mode hybrid`, `degraded false`, Jaccard overlap 0.4286; `capabilities.cloud.available false` reported separately |
| Lean retrieval metrics (graded nDCG, ranking stability, latency, evidence/contradiction quality) with labelled-only computation | Implemented, unit-tested | 11 Lean tests; `/evaluation/contract` 200 |
| Memory contradictions (disjoint-source, different-value) and resolve path | Implemented, unit-tested | 50 Core tests incl. `test_memory_intel_r20.py` |
| Cross-pillar trace capture and `/telemetry/*` | Implemented, runtime-verified for Core→Cloud | `demo-hybrid-research.log` trace lists `core` and `cloud` spans; `/telemetry/status` reports capture files |
| Browser Workspace (real WebView2 tabs, navigation, inspection, memory proposal/admission) | Implemented, unit-tested (Core routes), runtime-verified and driven end-to-end in the packaged desktop | `test_browser_r21.py`; CDP-driven desktop session: child WebView2 target `Steel - Wikipedia`, address-bar navigation, inspection 201, research probe, `memory-283d5ecb86f843bf` v1 admitted |
| Third status-bar tab replaced; trading preserved at `/trading` | Implemented, runtime-verified | Desktop screenshot `r21-evidence/desktop-browser-workspace.png`; trading route untouched |
| Cloud-assisted synthesis / claim extraction | **Not implemented — externally blocked** | Cloud `/health` 503 (no chat weights on this machine); synthesis remains `extractive.evidence_only` and the UI states it |
| Installer / release bundle | **Not produced** | Debug build only (`cargo build`); `tauri build` bundling not run |

Known limitation recorded against the browser: page inspection uses the Windows
WebView2 COM API and returns an explicit error on other platforms. A whole-page
reload can leave child views visible briefly before `browser_close_all` runs on
the next mount.

### R22 completion record (2026-11-28)

Decision record: `ADR_20261128G_R22_unified_desktop_experience.md`.
Security policy, threat model and permission matrix:
`R22_DESKTOP_COMMANDER_SECURITY.md`. Full report: `D:/NiblitAIOS/r22-final-report.md`.
GOV-01 was applied: one workspace registry, one tool registry, one command
executor and one desktop gateway; no parallel services were added.

| Capability | Classification | Evidence |
| --- | --- | --- |
| Backend-authoritative workspace registry (22 entries, probe-derived availability) | Implemented, runtime-verified | `modules/workspace_registry.py`; `GET /api/workspaces`; packaged launcher 22 tiles, 18 available / 4 degraded |
| Desktop-like launcher, search/filter, pinned/recent, system inspector | Implemented, runtime-verified in packaged Tauri app | CDP session at `http://tauri.localhost/`; `r22-evidence/packaged-targets.json` |
| Internet Search workspace over the existing Internet Manager | Implemented, runtime-verified | `discover()`; packaged query returned 3 passages from 3 fetched sources (`r22-evidence/packaged-search-results.json`) |
| Irrelevant-provider rejection and labelled unranked fallback | Implemented, unit-tested, runtime-observed | `tests/test_search_discovery_r22.py`; `r22-evidence/search-tauri2.json` (`rejected_irrelevant` with URLs) |
| Shared capability registry across Chat, Command and gateway | Implemented, contract-tested, runtime-verified | `/api/commands/governed` 75 commands incl. 12 desktop tools; `desktop_inspect_repository` via `/api/commands/execute` returned real git state; `desktop_write_file` returned `authorization_required` |
| Governed Desktop Commander gateway (read wide, write workspace-only) | Implemented, security-tested, runtime-verified | `tests/test_desktop_commander_r22.py` (49 passed / 1 skipped in the targeted run); inside write verified, `C:/Windows/...` refused with nothing created |
| Process containment (allow-list, workspace cwd, no metacharacters) | Implemented, unit-tested | same suite; `ALLOWED_EXECUTABLES` is `git, python, python3, pytest, node, npm, npx, cargo, rustc, uv` |
| Chat model-driven tool selection | **Not verified** | No chat weights; Cloud `/health` 503 |
| Chat file attachment, extraction and output | **Not implemented** | Phase F deferred; no extraction claims made |
| UI Automation desktop observation | **Not implemented** | Observation is filesystem/process/repository only |
| MCP server/client gateway | **Not implemented** | Native HTTP gateway only; no protocol claims |
| Command workspace visual modernisation | **Partial** | Registry-backed invocation delivered; page redesign not delivered |
| Cross-pillar OpenTelemetry spans for desktop operations | **Not implemented** | JSONL audit only |
| Installer / release bundle | **Not produced** | Release exe via `tauri build --no-bundle` only |

### R22.1 follow-up record (2026-11-28)

| Capability | Classification | Evidence |
| --- | --- | --- |
| Chat attachments end to end (upload, DOCX/XLSX/PDF/text extraction, cited answer) | Implemented, unit-tested, runtime-verified in packaged app | `test_chat_attachments.py` (7); packaged file input `2/2 pages`, reply `9876 (page 2)`; `r22-evidence/packaged-r22-final.json` |
| Extractive attachment answer when inference is unavailable | Implemented, unit-tested | `extractive_answer()`; `/chat` returns `source=extractive.evidence_only`, `degraded=true` |
| Read-only UI Automation window observation | Implemented, unit-tested, runtime-verified in packaged app | `desktop.list_windows` / `desktop.inspect_window`; packaged execution returned `ok` with 11 windows, audit `dc-ac66023002634689` |
| UIA COM apartment isolation | Implemented, runtime-verified | all calls on one COM thread; 5 sequential executions, 0 `Fatal` in Core log after previously crashing with 0x80010108 |
| Search planner relevance (verbatim objective first, no invented facets) | Implemented, unit-tested, runtime-verified | `plan_queries` tests; Tauri query returned 6 `v2.tauri.app` passages, no provider errors |
| Packaged private-network preflight (JSON POST from `tauri.localhost`) | Implemented, runtime-verified | `allow_private_network=True`; OPTIONS returns `access-control-allow-private-network: true`; packaged execute and chat POSTs succeed |
| Chat model selection/routing | **Still not verified** | No chat weights on this machine |
| MCP integration | **Not implemented** | Native HTTP gateway only |
| UI navigation / screenshot capture | **Not implemented** | Observation is read-only tree data |

### R22.2 model-layer record (2026-11-28)

| Capability | Classification | Evidence |
| --- | --- | --- |
| GGUF discovery with real metadata (8 models) | Implemented, runtime-verified | `GET /control/models`; `r22-evidence/model-inventory-r22.json` |
| Model file identity via SHA-256 | Implemented, runtime-verified for 2 models | `qwen2-5-0-5b…` / `llama-3-2-1b…` verify responses |
| Runtime usability distinguished from file presence | Implemented, unit-tested, runtime-verified | `runtime_binary_probe`; `test_model_inventory_r22.py`; `inference_available=false` |
| Managed GGUF load, switch and real inference | **Blocked — not implemented** | No llama.cpp server binary on this machine; Cloud runtime has 0 models |
| Per-model tool-call/structured-output verification | **Not implemented** | Requires a runnable runtime |
| Niblit Auto / model routing, embeddings, market cognition, demo execution, Market View | **Not started** | Out of scope for this increment; stated in the report |

### R22.3 native inference record (2026-11-29)

| Capability | Classification | Evidence |
| --- | --- | --- |
| Official llama.cpp runtime discovery and registration | Implemented, runtime-verified | version 9205, MSVC build with Vulkan/CPU DLLs; `llama-server` started by Cloud |
| Managed model loading through the runtime | Implemented, runtime-verified | `/v1/runtime` engines loaded for llama3.2-1b and qwen2.5-coder-3b |
| Real GGUF inference with usage and model identity | Implemented, runtime-verified | `cloud-inference-qwen3b.json`: HTTP 200, 39/30 tokens, 14.2 s |
| Core Chat using the selected model | Implemented, runtime-verified | `core-chat-qwen3b.json`, `core-chat-llama1b.json`, `fallback: false` |
| Model switching honoured (no substitution) | Implemented, runtime-verified | two sequential requests, executed model matches requested each time |
| Truthful availability from runtime residency | Implemented, unit-tested, runtime-verified | `control_api._cloud_loaded_models`, `/control/models` |
| Model-initiated governed tool calls | **Not implemented** | Requires tool-loop verification against the running model |
| Packaged-UI model selector verification | **Not verified** | API proven; packaged UI not exercised |
| Embeddings, market cognition, demo execution, Market View | **Not implemented / blocked** | No broker binding, no MT5 module; polling UI unchanged |

## R23 architecture-hardening record (2026-12-18)

Scope: pre-fine-tune security, audit, status, loopback and live-proof hardening.
No port was changed; the new Gordon gateway is loopback port 8807. No commit
or push was made, and fine-tune datasets, adapters and training files were not
touched.

| # | Discipline | Implementation decision | Files | Verification | State |
|---|---|---|---|---|---|
| 1 | Fail-closed security boundary | Missing or raising chat membrane/InputGuard/OutputGuard returns 503/400; `NIBLIT_PORT_GATE=off` is the only rollback switch | `modules/chat_security_membrane.py`, `modules/port_security_gate.py`, `server.py` | Focused membrane/port-gate pytest cases | implemented, unit-tested |
| 2 | Local-client containment safety | Loopback/trusted clients are never added to sandbox/adaptive-firewall holds; sandbox TTL 120 s; loopback-only authenticated release endpoint; exempt paths stay reachable while held | `modules/chat_security_membrane.py`, `modules/port_security_gate.py`, `modules/attack_sandbox.py`, `server.py` | Loopback containment, release auth and TTL tests | implemented, unit-tested |
| 3 | Untrusted data handling | Tool observations and memory records are delimited, scanned by InputGuard and cleaned; absolute paths/`..` and unbound workspace args refused; paraphrase patterns and lower prompt_injection/ssti thresholds | `modules/chat_tools.py`, `modules/chat_prompt.py`, `modules/niblit_cyber_membrane.py`, `tests/test_chat_tools.py` | Memory and file-content injection regression tests | implemented, unit-tested |
| 4 | Single-principal MCP profiles | Separate `buffy.agent` (8806), `gemini.collaborator` (8795) and new `gordon.collaborator` (8807) gateways; each refuses other principals' tokens | `config/runtime.r23.json`, `config/external_principals.json`, `config/mcp_client_profiles.v1.json`, `tests/test_hardening_r23.py` | Profile isolation tests | implemented, tested; live listener verified by checklist |
| 5 | Native model integrity | `NIBLIT_NATIVE_VERIFY_CHECKSUM=0` bypass removed for non-mock; missing/short/invalid hash returns 409; cache key includes inode; mock path unchanged | `modules/native_inference_gateway.py`, `tests/test_native_inference_gateway.py` | Bypass, missing/short/mismatch/valid hash tests | implemented, unit-tested |
| 6 | Stdlib profiler noise control | TrackerSensor ignores stdlib `profile`, `cProfile`, `trace`, `coverage` unless tracing is active or path is outside stdlib; operator-only `cyber rebaseline` | `modules/niblit_cyber_membrane.py`, `niblit_router.py`, `tests/test_hardening_r23.py` | TrackerSensor and rebaseline tests | implemented, unit-tested |
| 7 | Audit actor integrity | Desktop Commander, capability registry and chat tool audits record the authenticated principal; historical rows were not rewritten | `modules/core_tool_runtime.py`, `modules/desktop_commander_api.py`, `modules/chat_tools.py`, `server.py` | Actor tests; live checklist audit-row check | implemented, tested; live proof via checklist |
| 8 | Honest status and boot | Real wired brain/router/Cloud status; quiet optional HF without token; `local_files_only=True` embeddings; 6 s Cloud probe; UI Cloud card accepts Core/degraded state; boot timeout is a warning | `niblit_brain.py`, `niblit_core.py`, `modules/hf_brain.py`, `niblit_hf.py`, `modules/vector_store.py`, `modules/control_api.py`, `niblit-ui/src/pages/DeskPage.tsx`, `src/components/BootScreen.tsx` | Status/probe/boot tests; UI `tsc --noEmit` and `npm run build` | implemented, unit-tested; UI build passed |
| 9 | Network posture | Shared client-IP loopback guard on Core 8801, DC 8796, MCS 8798, mobile 8214 and memory desk 8772, returning 403 `loopback_required`; firewall script prepared at `D:/NiblitAIOS/tmp/apply-niblit-loopback-firewall.ps1` | `modules/loopback_guard.py`, `server.py`, `niblit-desktop-commander/niblit_desktop_commander/api/app.py`, `worktrees/mcs-20261209/app/main.py`, `modules/mobile_runtime_service.py`, `modules/memory_laboratory/web.py` | Per-service non-loopback client tests; firewall log proof required before claiming applied | implemented, unit-tested; firewall not applied (UAC prompt timed out) |
| 10 | Repeatable live evidence | Script prints PASS/FAIL per check, exits non-zero on failure, keeps Buffy token in memory and cleans disposable file/approvals in `finally` | `scripts/live-hardening-checklist.py`, `docs/runtime/LIVE_HARDENING_CHECKLIST.md` | Live run against restarted stack: 7/7 PASS (output below and `D:/NiblitAIOS/logs/live-hardening-checklist-20261218.log`) | implemented, runtime-verified |

### R23 verification evidence (2026-12-18)

Focused Core command:

```text
/c/Python314/python -m pytest tests/test_chat_security_membrane.py tests/test_port_security_gate.py tests/test_chat_tools.py tests/test_chat_prompt.py tests/test_native_inference_gateway.py tests/test_hardening_r23.py tests/test_defense_evolution_workflow.py tests/test_desktop_binding_contract.py tests/test_niblit_conversation.py -q -k 'not local_onnx_embedding_provider_real_model'
exit 0; 1 skipped (test_hardening_r23 desktop commander loopback covered by its own suite)
```

Service loopback tests:

```text
Core: tests/test_hardening_r23.py -k 'memory_desk or core_and_mobile' -> 2 passed, exit 0
Desktop Commander (.venv): pytest tests/test_loopback_guard.py -> 1 passed, exit 0
MCS: pytest tests/test_loopback_guard.py -> 1 passed, exit 0
```

UI checks (from earlier in this change): `npx tsc --noEmit` exit 0 and `npm run build` exit 0.

Full Core `tests/` run: completed, exit 1. Many unrelated environment/legacy failures exist (missing `NIBLIT_MT5_KNOWN_ACCOUNTS`, stale test doubles, existing `Memory.add_exchange(model=...)` errors). The failures tied to the hardening were fixed in this change; this is not claimed as a green full suite.

Live stack: `scripts/niblit-runtime.ps1 restart` exit 0; all 13 managed services healthy, including `gordon_mcp` on 8807. Latest Core boot log had no `NO LLM TOKEN`, `not initialised` or `LLM responses unavailable` messages.

Live checklist output:

```text
PASS 1. declared managed ports up and healthy: checked 13 managed services
PASS 2. Core /chat real reply: HTTP 200, reply_chars=309
PASS 3. approvals overview responds: HTTP 200, agent_tools=True
PASS 4. governed Buffy gateway write: request=approval_required, approval_id=issued, approve_http=200, write_ok=True, file_ok=True, readback_ok=True, tools=41
PASS 5. outside-jail attempt refused: ok=False, reason=execution_failed
PASS 6. pending approval queue empty: overview=0 agent-tools=0, ours=0
PASS 7. buffy.agent audit rows in desktop and Core stores: desktop_rows=1, core_execution_rows=16
SUMMARY passed=7 failed=0 total=7
```

Firewall script: `D:/NiblitAIOS/tmp/apply-niblit-loopback-firewall.ps1` was created, but the single UAC elevation request timed out and was not approved. No firewall rule was applied and `D:/NiblitAIOS/logs/niblit-loopback-firewall.log` does not exist. Riyaad must run the script as administrator to apply the rules.

### Piece 3/4 record (2026-12-21)

- **Mandatory chat and approval audit:** `/chat` writes `core.chat.turn` synchronously and returns 503 `chat_audit_unavailable` on failure; approval lifecycle audit is inside the SQLite transaction before commit. Files: `modules/capability_registry.py`, `server.py`, `modules/approval_authority.py`, `tests/test_chat_audit_row.py`, `tests/test_approval_authority.py`. Tests pass. Stream route remains a harness-owned gap.
- **Guarded task-admission recovery:** helper, CLI, refusal checks and audited rollback tested in `modules/task_admission.py`, `scripts/runtime-task-status.py`, `tests/test_task_admission_recovery.py`. Exact steps and command are in `docs/SHARED_TASK_ADMISSION.md`. Live ledger remains `quarantined`; recovery was not run.
- **Workspace list and MT5:** reply reconciliation in `server.py` and regression in `tests/test_file_understanding_flow.py`; MT5 test-double accounts in `conftest.py`; unknown trade mode expectation updated in `tests/test_core_trading_sessions.py` to match the unchanged live guard. `tests/test_trading_desk_live_routes.py` now supplies required take-profit values.
- **Boot optimisation (measured):** external-surface warm-up is opt-in (`NIBLIT_EXTERNAL_WARMUP=1`), default on demand. Live supervised Core logs measured 74,979.1 ms and 81,461.3 ms of warm-up work at boot. After both changes, a fresh `import server` measured 7,083.9–9,352.7 ms (previously 18,999–24,683.8 ms wall with warm-up disabled) and loaded none of `modules.vector_store`, `modules.trading_brain` or `sentence_transformers`. Files: `server.py`, `tests/test_external_integration_r27.py`; docs synced in `docs/R27_RUNTIME_OPERATIONS.md`, `docs/R27_FINAL_REPORT.md` and `CHANGELOG.md`.
- **Chat/tool-loop baseline (isolated, fake model):** direct in-process warm turns measured 0.3–0.6 ms plain and 13–16 ms for a workspace-list tool turn (cold first calls 57.6 ms and 137.1 ms); no chat code change was made because the measurement showed no real hot spot. Live `/chat` timing remains blocked by the quarantined admission row.
- **Portability note (not changed):** fixed `D:/NiblitAIOS` paths remain across runtime config and scripts; duplicate interpreter/venv starts and mixed Python environments remain for the later portability piece.
