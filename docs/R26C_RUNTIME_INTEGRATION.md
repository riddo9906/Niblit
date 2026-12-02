# R26-C — unified runtime descriptor and dependency gate

Date: 2026-11-29. Continues `R26B_CONTINUATION_LEDGER.md`. Scope: the runtime /
integration floor (brief step 3), not new features.

## Why this exists

Niblit had managed Cloud and Core, but every other participant — Lean, MT5, the
paper trading runtime, Qdrant, Freqtrade, the UI dev server — lived outside any
authoritative description. "Is Niblit up?" therefore had no single answer, and a
process on a port could be mistaken for a healthy service.

## One descriptor (`config/runtime.r23.json`, revision **r23.2**)

`dependencies[]` is now the authoritative service map. Each entry declares
`name`, `owner`, `kind` (`managed` — started and stopped by the supervisor;
`external` — operator/Docker owned), `required`, `url` (a real readiness
endpoint), `depends_on`, and `description`.

| Dependency | Kind | Required | Owner | Readiness endpoint |
|---|---|---|---|---|
| cloud | managed | yes | niblit-cloud-server | `/healthz` |
| lean | managed | yes | niblit-lean-algos (analysis) | `/healthz` |
| core | managed | yes | repositories/Niblit | `/health` |
| mt5_adapter | external | no | services/mt5_adapter | `/health` |
| lean_trading_runtime | external | no | niblit-lean-algos (runtime) | `/health` (8100) |
| qdrant | external | no | docker | `/healthz` |
| freqtrade | external | no | docker | `/api/v1/ping` |
| ui_dev | external | no | niblit-ui (C: source of record) | `/` |

`required: false` means Core boots without it; it does **not** mean the
capability exists. MT5 execution, retrieval and DRY_RUN strategies still need
their own acceptance.

## The gate: `scripts/niblit-runtime.ps1 doctor`

Readiness, not process existence:

1. Probes every dependency's declared endpoint, recording HTTP status and a
   truncated evidence body.
2. Records `required` dependencies that are unavailable.
3. For each managed service, compares the **recorded PID** with the **actual
   port listener**; a mismatch is a failure (a stale or duplicate instance
   serving the port).
4. Prints a table and exits **1** when anything required is unready, **0**
   otherwise.

Negative test (proves the gate is not vacuous): with the stack stopped the
doctor reports `NOT READY: cloud, lean, core` plus identity mismatches and exits
1. Evidence: `r26b-evidence/doctor-coldboot.txt`.

## Cold boot, dependency order

`restart all` → Cloud ready → Lean ready → Core ready, `34 s` end to end
(`r26b-evidence/coldboot.log`, `coldboot-start/end.txt`). Post-boot:

- `doctor` exit 0, all eight dependencies `ready`, all three supervised
  identities `match`.
- Core `/api/boot` → `ready: true`.
- Core `/api/tasks` → `niblit.agent-task/1` with the durable R26 task
  `task-26ea017d107f7828` (`COMPLETED`) still present.
- Cloud `/v1/models` → `llama3.2-1b`, `qwen2.5-0.5b`, `qwen2.5-coder-3b`.
- Lean live roundtrip → 17/17 PASS (contract, digests reproducing, invalid-data
  refusals).

## Recovery

- Stop Core → `doctor` exits **1**.
- Start Core → `doctor` exits **0**.
- Durable task state survives the restart (same task id, `COMPLETED`).

That is process recovery plus durable state; it is not yet a mid-task resume
proof for a task interrupted *while running* (see B10 / B18).

## Live reconciliation

The two failures reported in the 29 November inspection are resolved:

| Reported | Now |
|---|---|
| Core `/api/boot` timed out | 200, `ready: true` (reader's probe predated the restart) |
| Lean 8792 refused | 200 on `/healthz`, supervised, contract-verified |
| Qdrant / Freqtrade unprobed | Both `ready` under `doctor` (health only — workflow acceptance still open) |

## Preservation

No repository was merged, synchronised or overwritten in this slice. Changes are
additive: the `lean` and `dependencies` descriptor sections, the `Invoke-Lean` /
`Show-Doctor` supervisor functions, the provenance and model-manager fixes from
`R26B`, and new documentation. Dirty and untracked work in Core, Cloud, UI and
Lean is untouched.

## Still open after this slice

- B14: **closed in R26D** (`docs/R26D_RUNTIME_OWNERSHIP.md`). The Lean trading
  runtime is a supervised descriptor entry with an explicit
  `NIBLIT_PAPER_STATE_FILE`, and the orchestrator launches `main.py` rather than
  the bridge. The graph and identity gates that used to be advisory now run.
- The supervisor's `depends_on` enforcement, topological start/stop and generic
  managed-service supervision also land in R26D; this document's hard-coded
  `cloud → lean → core` order describes the pre-R26D behaviour.
- B13: Core has no route/capability exposing the Lean client.
- B15: Cloud's OTLP exporter targets a collector that does not exist.
- B16: advisory cold start 7.6 s against Core's 8 s timeout.
- Qdrant/Freqtrade are health-verified only; retrieval and DRY_RUN workflows
  remain unaccepted.
- Desktop observation, UI packaging and Android auth are untouched here.
