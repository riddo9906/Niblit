# ADR-0001 — Freeze the baseline before moving anything

## Status

Proposed. 2026-12-13.

## Context

The migration touches authority paths. Today there is no frozen record of the
Core surface: `server.py` declares 86 routes, mounts 14 routers, and the live
`/openapi.json` reports 265 paths. No document states which of them existing
clients depend on. Without that record, a later phase can remove a route and no
test notices.

## Decision

Before any module moves, record and test the baseline:

- Freeze the 265 openapi paths and the 13 health contracts in
  `tests/test_kernel_baseline.py`.
- Name the five guardrail test files as a hard gate for every phase
  (`04-PLAN.md` §2.4).
- Record the process table and `config/runtime.r23.json` revision in
  `00-AUDIT.md`.

The test reads the FastAPI app object. It starts no server and opens no socket.

## Consequence

- Easy: every later "this should not change" claim has a test.
- Easy: rollback can be checked against the same list.
- Harder: any deliberate removal needs the frozen list edited in the same
  change, with a reason.
- Not decided: which routes are public vs internal. That is P5.

## Alternatives considered

- Document the routes only. Rejected: prose does not fail a build.
- Snapshot via `openapi.json` at test time only. Rejected: it compares the app
  to itself and catches nothing.

## Links

`00-AUDIT.md` §1, F7. `04-PLAN.md` P0.
