# ADR 2026-11-28B — Lean Algos as a real computation service

Status: **Accepted, implemented, integrated, tested, runtime-verified.**
Model-quality measurement is **not** done (see Outstanding).

## Context

`niblit-cloud-server/app/trading/lean_bridge.py` claimed to integrate
niblit-lean-algos but in practice read a JSON signal file and, failing that,
applied hard-coded confidence rules. The file it read is documented in
`niblit-lean-algos/niblit_bridge/connector.py` as being *written by Niblit Core*
— the data flowed Core → Lean, and the Cloud bridge was reading an artefact it
did not produce. No Lean computation reached a decision.

Inspection found that the `algorithms/` tree cannot supply computation:

* every entry is a `QCAlgorithm` subclass importing `AlgorithmImports`;
* there is no importable computation entry point in the repository;
* `pandas_ta` (used by `freqtrade_strategies/*`) is not installed in the
  runtime, and `freqtrade` strategies also need a freqtrade process.

## Decision

1. **New, versioned computation interface inside the Lean repository.**
   `niblit_lean_algos/analysis/` implements the indicator mathematics from their
   published definitions (stdlib only) and five named, versioned signal rules.
   It is the executable surface; the LEAN scripts remain strategy definitions
   for the Lean engine.
2. **Contract-first.** `contracts/lean_analysis.schema.json` (JSON Schema
   2020-12) is the wire artefact, with a byte-identical copy in Core. Pydantic
   models mirror it. A cross-repository test asserts the copies agree.
3. **Provenance by digest.** Every result carries `dataset_sha256` (exact input
   candles) and `feature_sha256` (exact features and signals), plus per-signal
   algorithm ids and SemVer. Core stores them on the decision as
   `quantitative_analysis` and a citable `quantitative_evidence_id`.
4. **Evidence, not authority.** Quantitative evidence never creates, sizes or
   blocks a trade. Unlike the model advisor (which abstains when its producer
   fails), an unavailable Lean analysis is recorded and the deterministic path
   continues. Rationale: an indicator outage must not halt risk-managed trading,
   while a model opinion about a specific trade is a refusal when unavailable.
5. **Two supported execution modes.** In-process import (median 2.3 ms) for
   per-bar use, or `POST /analysis/run` over loopback (median 17.6 ms) for
   isolation. Core's client uses HTTP and validates the response against the
   schema.
6. **Lean service access control.** Token when `NIBLIT_LEAN_SERVICE_TOKEN` is
   set; otherwise loopback-only, with remote callers refused (403).

## Alternatives rejected

- *Executing `algorithms/*` directly.* They need the Lean engine and a data
  subscription; running them here would require a Lean installation that is not
  present, and would not produce per-bar features for Core.
- *Wrapping `freqtrade_strategies`.* Requires `pandas_ta` and freqtrade's
  `IStrategy`; adding those dependencies to Core to obtain six indicators was
  disproportionate and would have coupled Core to a trading bot fork.
- *Keeping the signal-file bridge.* It is Core → Lean, so it cannot supply
  Lean → Core evidence; leaving it would preserve a false integration claim.

## Verification

| Claim | Evidence | Level |
|---|---|---|
| Indicators match their published definitions | independent re-implementations in `tests/test_analysis_service.py`, plus Hypothesis bounds | tested |
| Input validation (duplicates, ordering, OHLC, non-finite) | parametrised rejection tests, HTTP 422 with reasons | tested |
| Determinism and digest reproducibility | repeated-run digest equality | tested |
| Result conforms to JSON Schema 2020-12 | `Draft202012Validator` on real output, in Lean and in Core | tested |
| Core consumes real Lean output | `TestRealLeanComputation` imports the Lean package and validates with Core's schema | tested (in-process) |
| Core ↔ Lean over HTTP with auth | live two-process run, 2026-11-28 | runtime-verified |
| Latency | in-process 2.30 ms median; HTTP 17.59 ms median | measured |
| Evidence reaches the model advisor | Cloud ledger row cites `lean:dataset:*`, `lean:features:*`, `lean:signal:*` ids | runtime-verified |
| Signals predict anything | — | **not measured** |

## Outstanding

- `lean_bridge.py` in Cloud is now superseded for evidence but still present and
  still used by the Cloud pipeline's own proposal stage; it has not been removed
  or re-pointed at the Lean service.
- The Cloud pipeline's `lean_analysis` span is emitted without a Lean call; the
  Core-side Lean call is not traced (Core has no OTel provider yet).
- No backtest, no out-of-sample evaluation, no outcome attribution of Lean
  signals against realised PnL.
- `algorithms/*` remain unexecuted and undifferentiated in capability; no
  mapping exists yet from Core symbol/timeframe to a specific LEAN strategy.
