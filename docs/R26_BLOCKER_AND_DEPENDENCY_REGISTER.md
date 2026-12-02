# R26 Blocker and Dependency Register

Every entry is measured on this machine on 2026-11-29. Nothing here is
speculative; where a cause is unproven it says so.

## Resolved in this milestone

| ID | Defect | Fix | Verification |
|---|---|---|---|
| R26-F01 | `/chat` 502 `final planner action did not include an answer` | planner `final` with no text now triggers a dedicated no-tool answer turn | 2 unit tests; old code raises, new code answers |
| R26-F02 | Ordinary conversation containing "project" routed to the forced-tool analyst → 503 | `_PROJECT_FILE_CUE` requires an inspectable artefact | live A4 now 200, answering `HALCYON-7` |
| R26-F03 | `/desktop-commander/workspace` `TypeError` | `tool_overview` accepts the dispatch argument mapping | live `status: ok`; regression test |
| R26-F04 | MT5 `/health` false negative after adapter start | `h_health` uses `_ensure_connected()` and returns a structured `error` | cold start at PID 18444 → `ok`, `terminal_connected:true`, `error:null` |
| R26-F05 | 8 stale Chat-loop tests | scripts aligned to the grounded-final contract (disclosed in the preservation matrix) | 20/20 pass |
| R26-F06 | `desktop.list_windows` exceeded its budget (`uia_timeout`) | listing now uses bounded Win32 `EnumWindows` + `SendMessageTimeoutW`/`SMTO_ABORTIFHUNG`; `inspect_window` resolves titles through it instead of the UIA root walk | 21 windows in **17.4 ms** (was >20 s); strict budget + no-UIA structural tests restored |
| R26-F07 | No durable multi-step task lifecycle | `modules/agent_task_engine.py` + `/api/tasks` (create/authorize/approve/run/pause/cancel/recover) executing only through the governed dispatcher | 9/9 unit tests; live 4-step task completed across a real Core restart |

## Open blockers

### R26-B01 — Chat latency is not product-grade (HIGH)

Measured: 10.4–19.0 s for a no-tool reply; 117.2 s for a one-tool turn.
Dependencies: memory augmentation (~5.5 s per retrieval, ledger scan 2.2 s +
candidate decode 2.3 s), planner inference, argument inference, answer
inference, and a 130-tool registry retrieval step.
Removal condition: p50 ≤ 3 s for a no-tool reply and ≤ 15 s for one tool turn,
measured over ≥ 20 requests with the same corpus.
Next step: cache/warm the memory gateway, skip augmentation below a relevance
threshold, and collapse planner+argument generation into one call for the
single-candidate case.

### R26-B02 — Lean algorithms do not run — RESOLVED 2026-11-29 (R26D)

Historical finding (kept for audit): nothing listened on 8792;
`C:/Users/Riyaad/Documents/GitHub/niblit-lean-algos` existed but no service was
started, and the runtime descriptor had no launcher entry for Lean. Note:
`niblit-lean-algos` is the **only** copy; there is no D-drive equivalent.

Current evidence (supersedes the above): Lean analysis is a managed service in
descriptor `r23.3`, doctor reports it `ready` on 8792 with contract
`niblit.lean-analysis/1`, and a real Core→Lean request was recorded —
`docs/R26D_RUNTIME_OWNERSHIP.md`, `docs/R26D_B13_GOVERNED_LEAN_CAPABILITY.md`,
`D:/NiblitAIOS/r26e-evidence/b13/`.

### R26-B02a — Lean analysis was not a governed capability — RESOLVED 2026-11-29 (B13)

Historical finding: `quant.lean_analysis` existed as a health probe and a
workspace label, but not as a discoverable tool with a schema, workspace
boundary, actor identity and audit record. It is now registered as
`run_lean_analysis` on the existing governed loop (read-only,
`permissions: [analysis:run]`, evidence only). Residual: per-request
authentication at the loopback command boundary is Stage 6 work.

### R26-B03 — Binance Testnet execution unconfigured (MEDIUM)

`execution: NOT_CONFIGURED`, `credentials_present: false` for spot, USD-M and
COIN-M; market data available. Requires operator-supplied Testnet keys; never
to be placed in chat, source or evidence.
Removal condition: keys set through the existing secret path and one Testnet
order verified end-to-end with the intent/approval flow.

### R26-B04 — Desktop Commander window enumeration — RESOLVED (R26-F06)

Root cause: UIA's root `GetChildren()` is a cross-process COM walk that reads
several properties per window under a 2 s search timeout, so one unresponsive
application could consume the entire budget. The listing now enumerates with
`EnumWindows` and reads each title with `SendMessageTimeoutW` +
`SMTO_ABORTIFHUNG` (60 ms), which cannot wait on a window. Measured after the
fix: **21 real windows in 17.4 ms**; `inspect_window` by handle 61 ms; unknown
title 110 ms. The tolerant assertions were removed and replaced with strict
budget/shape assertions plus a structural test that the listing never enters
the UI Automation path.

Residual: `inspect_window`'s own subtree walk still uses UIA and is bounded
only by `max_nodes`/`max_depth` plus the per-call search timeout; on a hung
target it can still be slow. That is a depth-inspection cost, not the listing
path, and is registered as R26-B11.

### R26-B05 — Desktop packaging is stale (HIGH)

The packaged `niblit-ui.exe` predates R25 and every R26 fix. No current
installer/bundle was found. Rebuilding requires the Tauri toolchain and the
C-drive UI source of record; it is a build the operator has not yet authorized.
Removal condition: an installer built from `C:/…/GitHub/niblit-ui` at a recorded
revision, installed, launched, and the boot screen verified inside it.

### R26-B06 — Android app-to-gateway auth unverified (MEDIUM)

R25 APK v0.4.1 (versionCode 6) is package-verified with SHA-256
`b2a2eee07385b781bc655873249b948cb444a863264bf542b9130c96a479e444`, but
`MainActivity.base()` requires `https://` and rejects loopback; there is no TLS
terminator or CA in MEmu and no Client Portal credentials.
Removal condition: TLS termination + a signed-in chat round-trip demonstrated in
MEmu.

### R26-B07 — Browser workspace needs the desktop host (MEDIUM)

`/browser/*` routes exist (sessions, tabs, inspect, research, memory proposal),
but the workspace reports its desktop host missing. The host is the packaged
Tauri shell, so this is coupled to R26-B05. A browser tab cannot substitute.

### R26-B08 — Desktop Commander workspace root is empty (LOW)

`D:\NiblitAIOS\workspace` contains 0 files and 0 directories, so every write
target would create a new tree. Not a defect, but live write verification was
deliberately not performed against an empty root.

### R26-B09 — Cloud base-URL names are inconsistent (MEDIUM)

Core's governed loop resolves Cloud through `NIBLIT_CLOUD_SERVER_URL`; the
Models workspace reports `NIBLIT_CLOUD_URL` unconfigured. One request can
succeed while a UI status panel claims Cloud is unset.
Removal condition: a single resolver with one documented name, and the UI
reporting the resolver's actual value.

### R26-B10 — Durable multi-step task engine — RESOLVED (R26-F07)

`RECEIVED → UNDERSTOOD → PLANNED → AUTHORIZED → RUNNING → VERIFYING →
COMPLETED` now exists in `modules/agent_task_engine.py`, persisted in a durable
SQLite ledger (`NIBLIT_AGENT_TASK_DB`, else `NIBLIT_DATA_DIR/agent_tasks.sqlite3`,
else `<repo>/runtime/agent_tasks.sqlite3`). Steps execute only through the
governing `LlmToolLoop.invoke`; there is no second executor.

Live proof (Gate 3): a 4-step task ran two real capability steps, stopped at a
mutation approval gate (`WAITING_FOR_APPROVAL`), **Core was restarted** (PID
21180 → 19164), the task state and both completed step results survived, the
operator approved step 2, and the resumed run executed only steps 2–3 and
reached `COMPLETED` with `verify.passed`. A read-only replay after an
interrupted mutation is allowed; an ambiguous mutation becomes `uncertain` and
requires explicit approval, never an unattended retry.

### R26-B12 — Task runs have no cross-process single-flight lease (MEDIUM)

The task engine is durable and recovers stale owners, but two `run` calls for
the same task issued concurrently would both execute pending steps; only the
step `running` marker and the `recover_stale` owner check protect the record.
The existing `TaskAuthority` lease exists and should be used per task run
rather than inventing a second lock.
Removal condition: a concurrent double-run test proves a second runner is
refused (409) while the first owns the task.

### R26-B11 — UIA subtree inspection can still be slow on a hung target (LOW)

`desktop.inspect_window` walks the target's UIA subtree (bounded by
`max_nodes`/`max_depth`). A hung application can still make that walk slow.
Removal condition: a per-node deadline inside the worker, or an explicit
`uia_partial` result returned at the deadline.

## Dependency notes

- Core runs on Python 3.14; the MT5 wheel has no 3.14 build, which is why the
  adapter must run on `D:/NiblitAIOS/toolchains/mt5-adapter` (verified working;
  the newly started PID 18444 uses that interpreter).
- `app.routes` exposes 84 base routes while `/openapi.json` advertises 188
  paths; any inventory code must use `app.openapi()`.
- Control-plane `guard()` only accepts origins in `UI_ORIGINS`
  (5173, 4173, 5000, tauri origins). Port 5178 is refused by design; the dev UI
  must run on 5173 rather than widening the allow-list.
