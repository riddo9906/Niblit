# ADR 2026-11-28 — Model reasoning as an advisory edge (abstain-only)

Status: **Accepted, implemented, partially verified** (see "Verification" and
"Outstanding").

## Context

Niblit has four relevant owners:

| Owner | Responsibility |
|---|---|
| Core (`Niblit/modules`) | Market observation, deterministic strategy comparison, risk, execution, evidence |
| Lean Algos (`niblit-lean-algos`) | Quantitative computation and signal generation |
| Cloud (`niblit-cloud-server`) | GGUF inference, model identity, contract enforcement, ledger |
| Desktop/connected runtime | Lifecycle, configuration, health, operator surfaces |

A language model is not a risk authority: it is not reproducible, its verdicts
are not calibrated, and a model that is unavailable must not become an implicit
"yes". The previous architecture had the model validate trades *inside* Cloud
(`app/trading/gguf_validator.py`) while Core never consulted it, so the two
halves of the advertised pipeline were not connected.

## Decision

1. **One wire contract, owned by a schema.** `niblit.market-reasoning-proposal/1`
   is defined as JSON Schema 2020-12 in two byte-identical copies
   (`niblit-cloud-server/app/trading/contracts/…` and
   `Niblit/contracts/…`). Both trees validate with `jsonschema`'s
   `Draft202012Validator`; a cross-repository test fails if the copies differ.
2. **Cloud produces, Core disposes.** Cloud's `POST /trading/reasoning/proposal`
   answers a request from Core's producer and returns a contract document. Core
   decides what it means.
3. **Abstain-only authority.** `modules/market_reasoning_proposal.apply()` may
   downgrade an eligible decision to ABSTAIN. It can never create a signal,
   change size, move a stop, or reach the risk engine or the execution gateway.
   Agreement returns the decision with `applied: "none"`.
4. **Fail-closed on the edge, unchanged without it.** With no
   `NIBLIT_REASONING_ADVISOR_URL`, `advise()` returns the *same* decision object
   and evaluates no new code path. With an endpoint configured, every failure
   (timeout, 401, 5xx, off-contract body, wrong `decision_id`, expired window)
   produces an abstention with a namespaced reason (`advisor_*`), never a silent
   revert to unadvised trading.
5. **Identity is preserved end to end.** The proposal carries `decision_id`,
   `correlation_id`, `validation_id`, `model_id`, and prompt/response/weights
   digests. `TradeIntentFactory.create()` now cites the originating
   `validation.validation_id` instead of minting a fresh random id, and refuses
   to build an intent at all when the validation has no identity.
6. **No forced approval.** `approved_override` was removed from
   `TradeIntentFactory.create()`. Approval is
   `validation.approved and risk.allowed`, full stop.
7. **Authenticated control plane.** The trading router's mutating control-plane
   route is guarded by a FastAPI dependency (`app/security.py`) that fails
   closed when the token is unset, and failures are RFC 9457 problem documents.

## Alternatives considered

- *Advisor inside `assess_with_context()` only.* Rejected as the sole
  integration point: the evidence ids a proposal must cite (observation,
  thesis, decision trace) are attached after assessment returns, so the proposal
  would cite incomplete evidence. The advisor is applied to the completed
  assessment record; the `reasoning_proposal=` kwarg remains available for
  callers that already hold a proposal (replay, tests, `assess_observation`).
- *Model as a second risk engine.* Rejected: mixes deterministic and
  non-deterministic authority in one component and makes MiFID II RTS 6
  pre-trade controls unauditable.
- *Optional auth.* Rejected: an unset secret must not mean "anonymous allowed"
  (CWE-1188).

## Consequences

- Core now depends on `httpx` and `jsonschema`; Cloud on `jsonschema` and
  `opentelemetry-sdk`. Both are pinned in their requirements files.
- A configured advisor makes Cloud availability a precondition for new entries.
  That is intentional and observable (`reasoning_producer` trace on the
  decision, `advisor_failure` event on a producer exception).
- Cloud's own pipeline (`gguf_validator`) and the new reasoning service remain
  two model call sites with different prompts and different purposes (validate a
  Lean proposal vs. advise a Core decision). They share model access through
  `app/trading/model_access.py`.

## Verification

| Claim | How it is checked | Level |
|---|---|---|
| Schema copies identical, 2020-12 | `test_reasoning_proposal_edge.py::TestContract`, `test_market_reasoning_producer.py::TestContractParity` | tested |
| Every Cloud failure mode abstains and conforms | `TestReasoningService` (6 cases) | tested |
| Auth rejects with RFC 9457, unset token refuses all | `TestEndpoint`, `TestEndpointWithoutConfiguredToken` | tested |
| Ledger migrates v1→v2 via `user_version`, append-only conflicts refused | `TestLedgerMigrations` (4 cases) | tested |
| Real HTTP round trip, token and correlation id on the wire | `test_market_reasoning_producer.py::TestTransport` (loopback server) | tested |
| Real two-process run: Core producer → uvicorn → ledger → abstention | live demo, 2026-11-28 | runtime-verified |
| Spans `cloud_request` + `gguf_inference` with documented attributes | `TestTelemetry` (in-memory exporter) | tested |
| Actual GGUF inference producing approve/reject | requires a loaded model | **not verified** |

## Outstanding

- Cloud whole-router auth (`/trading/*` read routes remain unauthenticated; only
  the new control-plane route is guarded).
- `config.py` still defaults the bind host to `0.0.0.0`.
- No production OTel exporter is configured (`provider_configured: false` in a
  live run); spans are created and dropped.
- Lean Algos is still reached through Cloud's `lean_bridge` signal-file and
  rule-based fallback, not a real bridge from `niblit-lean-algos`.
- `correlated_exposure` still has no producer; funded policy issuance, backtest
  and holdout gates remain open.
