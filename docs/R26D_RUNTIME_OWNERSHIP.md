# R26D — Runtime ownership: validated dependency graph and a supervised Lean trading runtime

Config revision: **r23.3**. Evidence: `D:/NiblitAIOS/r26d-evidence/b14/`.
Nothing was committed, staged, merged or deployed in this slice.

## Why

`doctor` reported eight declared dependencies but only probed them. `depends_on`
was documentation the supervisor ignored: startup order was hard-coded
`cloud → lean → core`, shutdown was a separate hard-coded list, and the identity
check covered exactly three names. Port 8100 was served by a process launched
outside the supervisor, so the declared graph and the running system disagreed.

B14 was not a missing environment variable. `multi_repo_orchestrator` launched
Lean with `-m niblit_bridge`, and repository discovery prefers a bundled
`Niblit/niblit-lean-algos` directory that is a **bridge-only** subproject
(`algorithms/`, `niblit_bridge/`, `lean.json`, no `main.py`). That is a different
service from the trading runtime in `niblit-lean-algos/main.py`, so port 8100 was
never started by anything the supervisor owned. When it *was* started by hand
without `NIBLIT_PAPER_STATE_FILE`, `PaperAdapter` fell back to the repository's
legacy `paper_state.json`, which it refuses by design (executions without
positions).

## What changed

| File | Change |
|---|---|
| `config/runtime.r23.json` | r23.3. New `lean_trading_runtime` block (`main.py`, port 8100, `required_files`, full paper environment). `lean_trading_runtime` becomes `kind: managed`, `required: true`. `core.depends_on` gains `lean_trading_runtime`. Cloud/Core declare their secret via `secrets`; cloud declares `required_env_files`. `core.env.NIBLIT_LEAN_ALGOS_ROOT` points Core at the real runtime repository. |
| `scripts/niblit-runtime.ps1` | One generic `Start-ManagedService` driven by the descriptor (`module`+uvicorn or `entrypoint`), replacing the three per-service copies. `Get-DependencyOrder` validates and topologically sorts `dependencies[]`; start, stop and doctor all use it (stop is its reverse). Doctor reports per-dependency state in dependency order, marks `blocked` when a required dependency is down, and identity-checks every managed service. Each service starts with only its own declared environment, which is restored afterwards. `NIBLIT_RUNTIME_CONFIG` allows the validator to be exercised against alternate descriptors. |
| `modules/multi_repo_orchestrator.py` | Lean bootstrap launches `main.py` with an explicit paper environment when the resolved repository has one, and keeps the bridge path only for the bridge-only layout. `_existing_service_ready` no longer depends on `sys.frozen`, so a healthy service with an owner is attached to rather than duplicated. `Popen` passes the contract's declared `env`. |

The descriptor is now the single source for service arguments, environment,
prerequisites, readiness and ordering. Adding a managed service is a descriptor
edit, not a new function.

## Evidence

| # | Check | Result |
|---|---|---|
| 1 | `doctor` with an operator-started 8100 (PID 3872, no PID file) | exit **1** — `[supervised] lean_trading_runtime: recorded= listener=3872 MISMATCH` |
| 2 | `stop lean_trading_runtime` | adopted unrecorded listener 3872, terminated it |
| 3 | `start lean_trading_runtime` | PID 9772, health `ready` |
| 4 | `doctor` after supervised start | exit **0**, all four identities match |
| 5 | Paper account before/after start | sha256 `49dc15eb…`, 1839 bytes, 1 position, balance 9899.9 — identical |
| 6 | Legacy `niblit-lean-algos/paper_state.json` | unchanged (mtime Aug 24, sha256 `dbd9f99c…`) — not used |
| 7 | `restart lean_trading_runtime` | new PID 15696, health ready, account identical |
| 8 | `restart all` cold boot | **44 s**, stop `core → trading → lean → cloud`, start `cloud → lean → trading → core` |
| 9 | `doctor` after cold boot | exit **0**, four identities match |
| 10 | Pipe-delimited `restart all` result | exit 0; Core `/api/boot` `ready:true`; Cloud `/v1/models` 3 models; Lean `/healthz` `niblit.lean-analysis/1` |
| 11 | Core attachment | `/v1/capabilities` → `trading: {available: true, backend: "paper", execution_enabled: true}` |
| 12 | Invalid descriptors: cycle, missing reference, duplicate name, self-dependency | all exit **1** with a specific message |
| 13 | Valid descriptor via the same override path | exit **0** |
| 14 | Orchestrator contract | resolves `C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos/main.py`, paper env present, `argv_is_descriptor_trading_runtime: true` |
| 15 | `pytest` `test_packaged_paper_defaults`, `test_testing_build_startup`, `test_r3_packaged_boot`, `test_desktop_diagnostics` | **21 passed** (run twice: before and after the layout fix) |

`execution_enabled: true` reflects the persisted control file's `paper` mode;
the backend is `paper` and the venue feed is `mock`. No live venue is
configured and no order was placed.

## Preserved

The paper account, control file, execution database, legacy state file and all
dirty work in Core, Cloud, UI and Lean were left untouched. The supervisor
adopted the pre-existing 8100 listener instead of resetting state.

## Follow-on: B13 (closed 2026-11-29)

The Lean client is now a governed capability on the existing loop —
`run_lean_analysis` (`quant.lean_analysis` v1.0.0), with schema, workspace
boundary, `analysis:run` permission, audit and evidence-only authority.
Implementation, ADR, refusal matrix and live evidence:
`docs/R26D_B13_GOVERNED_LEAN_CAPABILITY.md` and
`D:/NiblitAIOS/r26e-evidence/b13/`.

## Still open after this slice

- **B13** — closed 2026-11-29; see the follow-on section above.
- **B15** — Cloud's OTLP exporter still targets a collector that does not exist.
- **B16** — advisory cold start 7.6 s against Core's 8 s timeout.
- Qdrant/Freqtrade are health-verified only; retrieval and DRY_RUN workflow
  acceptance are still open.
- Internal security modernisation, Webz, ScaryByte, native model lifecycle,
  memory lifecycle, workspace capability contracts, desktop packaging and
  Android are untouched.

## Rollback

Revert the three files above to their pre-slice content and restart:
`scripts/niblit-runtime.ps1 restart all`. The descriptor's `lean_trading_runtime`
entry can alternatively be set back to `kind: external` / `required: false` to
return 8100 to operator ownership; `doctor` will then stop asserting identity for
it. No data migration was performed, so no data rollback is required.
