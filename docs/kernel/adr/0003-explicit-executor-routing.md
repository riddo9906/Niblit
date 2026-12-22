# ADR-0003 — Capabilities declare executors; routing chooses explicitly

## Status

Proposed. 2026-12-13.

## Context

Routing is split over `intent_parser`, `intent_engine`, `cognitive_router`,
`brain_router`, `model_orchestrator` and `capability_registry`
(`03-ROUTING.md`). No component says "this capability can be served by these
executors, under these guardrails". Local-vs-cloud is decided implicitly and
differently per path. Lean is reached through HTTP with an optional token that
is empty in the running config.

## Decision

- Add `executors[]`, `approval` and `guardrails[]` to capability registry
  entries. Additive fields; existing readers ignore them.
- Implement one `choose(capability, intent)` function in Core with the rule
  order in `03-ROUTING.md` §Step 4.
- Record every choice and its outcome in the trace.
- Add `lean.analyze` to the pipe, calling the same URL/client
  `modules/evaluation_jobs.py:105` uses today.

The quality estimate starts as a static per-capability preference. It becomes
measured only after real outcomes are recorded.

## Consequence

- Easy: one place to see why a request went local or cloud.
- Easy: live intents can be excluded from cloud by rule, not by convention.
- Harder: registry entries need maintenance. A capability without executors is
  unroutable, and that is a deliberate failure.
- Watch: choice latency and the `dependency_unavailable` rate.
- Not decided: the quality model. It needs data.

## Alternatives considered

- Keep implicit routing. Rejected: it cannot be audited.
- Put routing in the UI. Rejected: authority must stay in Core.

## Links

`03-ROUTING.md`. `04-PLAN.md` P2. `tests/test_kernel_routing_choice.py`.
