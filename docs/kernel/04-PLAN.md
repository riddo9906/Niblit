# 04 — Migration plan

Goal: one Core process that loads Cloud, Lean/Local, Trading and the UI
transport as internal sub-modules. No rewrite. No new listening port in the
end state. Every guardrail that exists today still exists and is still tested
after every phase.

Status: proposal for ADR-0001 through ADR-0007.

---

## 1. Shape of the change

Today:

```
PC
├─ Core 8801  (owns authority)
├─ Cloud 8791 (inference)          <- HTTP + service token
├─ Lean 8792  (features)           <- HTTP + optional bearer
├─ Paper 8100 (paper account)      <- HTTP
├─ MT5 adapter 8793 (broker)       <- HTTP + peer PID (separate Python 3.10)
├─ MCP edges 8794,8795,8797,8802-8805 (transport) <- HTTP/OAuth
├─ NDC 8796 (desktop)              <- HTTP + client tokens
├─ Mobile 8214 + portal 8768       <- HTTP
├─ Memory desk 8772                <- HTTP
└─ llama.cpp 8766,8773-8775        <- HTTP + api key file
```

End state:

```
PC
├─ Core 8801  (one process: authority, kernel, sub-modules in-process)
│   ├─ cloud.inference     (llama.cpp client; no 8791 listener)
│   ├─ lean.analysis       (import; no 8792 listener)
│   ├─ trading.paper       (import; no 8100 listener)
│   ├─ memory.laboratory   (import; no 8772 listener)
│   ├─ desktop.commander   (import; no 8796 listener)
│   └─ ui.transport        (serves UI + portal from Core)
├─ MT5 adapter 8793        (stays a process: Python 3.10 wheel boundary)
├─ MCP edge 8794           (one loopback listener; VPS pair is deployment)
├─ llama.cpp 8766/8773-8775 (still processes; they are model servers)
└─ Postgres/Qdrant (Docker; unchanged)
```

Three things stay outside Core on purpose:

1. **MT5 adapter.** Core runs Python 3.14; `MetaTrader5` has no 3.14 wheel
   (`config/runtime.r23.json`, `mt5_adapter`). Moving it in would mean moving
   the whole runtime to 3.10 or vendoring a wheel. Neither is worth it. It is a
   process boundary the system needs, and it already has the strongest auth.
2. **llama.cpp servers.** They are model runtimes, not Niblit modules.
3. **MCP edge.** Remote clients need an HTTP endpoint. One listener, not seven.
   The VPS deployment keeps two by policy (primary/backup); that is deployment
   topology, not a local port.

UI: the Tauri app keeps calling `http://127.0.0.1:8801`. It is already an
HTTP client of Core and needs no change.

---

## 2. Rules for every phase

1. **Wrap, do not rewrite.** Add a module that calls the existing code path.
   Change the old route to delegate, then remove the listener last.
2. **One phase, one module.** No phase touches two authority domains.
3. **Gate before move.** The phase's test set must pass before the change and
   after it. If it fails after, roll back; do not adjust the test.
4. **Guardrail tests are a hard gate** in every phase, not only trading phases:
   `tests/test_approval_authority.py`, `tests/test_executor_api.py`,
   `tests/test_joint_trading_safety.py`, `tests/test_core_trading_sessions.py`,
   `tests/test_desktop_binding_contract.py`.
5. **The route list is frozen** at 265 paths until a phase deliberately removes
   some. A change in the count must be explained in the phase report.
6. **Rollback is a flag, a delete and a restart.** If rollback needs a data
   migration, the phase is too big.
7. **No new port.** A phase that needs one is redesigned.

---

## 3. Phases

### P0 — Baseline freeze (ADR-0001)

**Module:** none. Documentation and a test file only. P0 is the first phase
because it is provable on its own: one test runs, one list is frozen. P1 is the
first runtime phase and carries the smallest possible slice.


**Work:**
- Record the baseline: 265 paths from `/openapi.json`, 13 health routes and
  their expected bodies, the process table, `config/runtime.r23.json` revision.
- Add `tests/test_kernel_baseline.py`: asserts the frozen route set and the
  health contract shapes. It reads the app object; it starts no server.
- Name the guardrail test set in one place (`docs/kernel/04-PLAN.md` §2.4).

**Gate:** `pytest tests/test_kernel_baseline.py` plus the five guardrail files
are green on the unmodified tree.

**Rollback:** delete the test file. Nothing else changed.

**Guardrail:** all five, unchanged.

---

### P1 — One pipe, one call (ADR-0002)

**Module:** `kernel/` (new `ipc_server.py`, `envelope.py`) wrapping
`modules/memory_laboratory/runtime.py`.

**Work:**
- Add `kernel/envelope.py`: dataclass for the request/response in
  `01-IPC-CONTRACT.md` §2-3, schema check, error mapping.
- Add `kernel/ipc_server.py`: named pipe `\\.\pipe\niblit-core` with
  `multiprocessing.connection.Listener`, `authkey` from `secrets/ipc.key`,
  frame limit, deadline.
- Register exactly one method: `memory.search`, which calls the **existing**
  `runtime_memory().gateway.retrieve(...)` used at `server.py:3200`.
- Start it only when `NIBLIT_KERNEL_IPC=1`. Default off.
- `/api/memory/search` keeps its current behaviour; the pipe is an additional
  path in P1, not a replacement.

**Gate:**
- `pytest tests/test_memory_framework_runtime.py tests/test_memory_desk.py
  tests/test_memory_laboratory_gateway.py`.
- New `tests/test_kernel_ipc_memory_search.py`: writes a frame to the pipe and
  compares the result to the same query through the HTTP route. Byte-level:
  a bad length prefix and a bad envelope each return the documented error code.
- The 503 defect is *recorded*, not fixed here. The test asserts the pipe
  returns real records or a real error, not a generic "not enabled".

**Rollback:** set `NIBLIT_KERNEL_IPC=0`; delete `kernel/ipc_server.py` and
`kernel/envelope.py`. No route changed.

**Guardrail:** five guardrail tests must pass; no trading code touched.

---

### P2 — Lean and routing metadata (ADR-0003)

**Module:** `kernel/ipc_server.py` + `modules/capability_registry.py`
(metadata only) + `modules/lean_client.py` (new thin wrapper).

**Work:**
- Add `lean.analyze` to the pipe. The handler calls the same URL/client the
  evaluator uses today (`modules/evaluation_jobs.py:105`), so behaviour is
  unchanged while the caller becomes typed.
- Add `executors[]`, `approval`, `guardrails[]` fields to registry entries.
  Additive; existing readers ignore them.
- Implement `choose()` from `03-ROUTING.md` §Step 4 as a pure function with
  the static preference table. Record every decision in the trace.

**Gate:**
- `pytest tests/test_market_memory_quality_governance_r12.py` (existing).
- New `tests/test_lean_client_parity.py`: the pipe result and the HTTP result
  are equal for the same bars and contract `niblit.lean-analysis/1`.
- New `tests/test_kernel_routing_choice.py`: local chosen when cloud is
  degraded, `dependency_unavailable` when both are down, and a live intent
  never routes to cloud.

**Rollback:** remove the two registry fields and the method registration. The
Lean service keeps running on 8792.

**Guardrail:** five guardrail tests.

---

### P3 — Cloud inference in-process (ADR-0004)

**Module:** `kernel/modules/cloud_inference.py` wrapping
`niblit-cloud-server/app/` modules; `infer.chat` on the pipe.

**Work:**
- Import the Cloud app's inference path into the Core process behind
  `NIBLIT_CLOUD_INPROCESS=1`.
- Keep the Cloud process available. While the flag is on, Core uses the
  in-process path; with the flag off, Core calls 8791 exactly as today.
- The service token check is bypassed only for in-process calls, because there
  is no socket. The caller identity comes from the envelope.

**Gate:**
- Same prompt, same model id, through both paths: text, `finish_reason` and
  token counts must match inside tolerance. New
  `tests/test_cloud_inprocess_parity.py`.
- Existing chat tests: `tests/test_chat_router.py`,
  `tests/test_llm_tool_contract.py`, `tests/test_chat_stream.py`.
- Health: `/health` still reports `inference_ready` from the same source.

**Rollback:** `NIBLIT_CLOUD_INPROCESS=0` restores the HTTP path. No data
change.

**Guardrail:** five guardrail tests; inference is not an authority path, so no
trading test changes.

---

### P4 — Trading (ADR-0005)

**Module:** `kernel/modules/trading.py` wrapping `modules/venue_desk.py`,
`modules/core_trading_sessions.py`, `modules/mt5_live_orders.py`;
`venue.*` on the pipe.

**Work:**
- Route `venue.account`, `venue.positions`, `venue.intent.propose`,
  `venue.intent.execute` through the pipe. The MT5 adapter stays at 8793.
- Add the state machine (`02-STATE-MACHINE.md`) around the intent and approval
  tables. Both stay in SQLite; the machine becomes the only writer of state.
- **Add G3, one order per UTC day per live account.** Default 1. Exposed at
  `kernel.health.guardrails.daily_order_count`. This is new behaviour and needs
  its own ADR amendment note in ADR-0005.

**Gate:**
- `tests/test_joint_trading_safety.py`, `tests/test_core_trading_sessions.py`,
  `tests/test_executor_api.py`, `tests/test_approval_authority.py`,
  `tests/test_agent_tool_approval.py`.
- New `tests/test_kernel_state_machine.py` (all transitions, all refusals).
- New `tests/test_daily_order_cap.py` (second order in a day refused, survived
  restart, resets at UTC midnight).
- New `tests/test_venue_desk_pipe_parity.py` (same intent through HTTP and
  pipe produces the same `plan_hash`; approval digest mismatch refused).

**Rollback:** `NIBLIT_TRADING_PIPE=0`, restart Core. The intent DB schema is
unchanged, so existing approvals stay valid. If the schema changed, roll back
is a restore from the pre-phase copy taken at phase start.

**Guardrail:** all of G1-G16 in `02-STATE-MACHINE.md` §6, with the tests named
there. G3 is the only new one.

---

### P5 — MCP, mobile and portal (ADR-0006)

**Module:** `kernel/modules/transports.py` wrapping `modules/mcp_gateway_app.py`
and `modules/mobile_runtime_service.py`.

**Work:**
- Serve the mobile gateway and client portal inside Core. 8768 and 8214 stop
  being separate listeners; Core answers those paths.
- Keep **one** MCP listener on 8794 for remote clients. Remove 8795, 8797 and
  8802-8805 from the default local start set; the VPS deployment keeps its two
  tunnel-facing listeners by policy.
- The OAuth verification path does not change. It is authority, and it stays
  in `modules/external_identity.py`.

**Gate:**
- `tests/test_mcp_desktop_tools.py` and `tests/test_desktop_binding_contract.py`
  (both existing).
- New `tests/test_transport_consolidation.py`: every path served on 8768/8214
  is served by Core with the same status codes; no listener on
  8795/8797/8802-8805 in the default profile.
- A live external OAuth call is not a gate. It needs a remote client and cannot
  run unattended.

**Rollback:** start the old supervisor script. The code is unchanged, only the
start set moved.

**Guardrail:** five guardrail tests; external identity tests unchanged.

---

### P6 — EXE and bootstrapper (ADR-0007)

**Module:** `main.py` (`_start_runtime_dependencies`, `_run_staged_runtime_bootstrap`)
and `niblit.spec`.

**Work:**
- `main.py:582-593`: when `NIBLIT_KERNEL_INPROCESS=1`, do not start managed
  repositories. Register them as in-process modules instead.
- `main.py:645-651`: the 30 s wait becomes "wait for module `active`", with the
  same budget and the same `degraded` outcome.
- `niblit.spec`: add the new `kernel/` modules and the Cloud/Lean packages to
  `hiddenimports`. Verify the frozen build finds them (`module_loader.py`
  already handles the frozen case, `module_loader.py:43-49`).
- Startup check: exactly one process owned by the EXE. The MT5 adapter and
  llama.cpp are started by policy, not by Core.

**Gate:**
- Build the EXE. Start it on a clean shell. `kernel.health` shows every
  sub-module `active` and `listen: null` for those that lost their port.
- `netstat` shows no listener on 8791, 8792, 8768, 8100, 8772, 8795, 8796,
  8797, 8802-8805 in the default profile.
- Full guardrail test set, plus `tests/test_kernel_baseline.py` (route count
  now deliberately different — update the frozen list in the same commit and
  say why).
- `scripts/verify-desktop-runtime-chain.py` and
  `scripts/verify-desktop-build.py` pass against the new EXE (both exist).

**Rollback:** ship the previous EXE. Keep the previous `runtime.r23.json` so
the stack script still starts the old topology.

**Guardrail:** all.

---

## 4. Phase table

| Phase | ADR | Module | Gate (named) | Rollback | New guardrail |
|---|---|---|---|---|---|
| P0 | 0001 | docs + `tests/test_kernel_baseline.py` | baseline test + 5 guardrail files | delete test | none |
| P1 | 0002 | `kernel/envelope.py`, `kernel/ipc_server.py` | `test_memory_framework_runtime`, `test_memory_desk`, new IPC test | flag off, delete 2 files | none |
| P2 | 0003 | `capability_registry` metadata + `lean.analyze` | routing choice test + Lean parity | drop fields, unregister | none |
| P3 | 0004 | `kernel/modules/cloud_inference.py` | cloud in-process parity + chat tests | flag off | none |
| P4 | 0005 | `kernel/modules/trading.py` + state machine | 5 trading/approval files + 3 new | flag off, DB copy restore | G3 (one order/day) |
| P5 | 0006 | `kernel/modules/transports.py` | MCP/desktop/external + consolidation test | old supervisor | none |
| P6 | 0007 | `main.py`, `niblit.spec` | EXE start + netstat + full set | previous EXE | none |

Each phase has exactly one ADR and each ADR describes exactly one phase:
P0→ADR-0001, P1→ADR-0002, P2→ADR-0003, P3→ADR-0004, P4→ADR-0005,
P5→ADR-0006, P6→ADR-0007. ADR-0000 is the template, not a phase. A phase with
no ADR is not started; an ADR with no phase is not accepted.

---

## 5. What the blueprint deliberately does not do

- It does not move the MT5 adapter in-process.
- It does not unify memory into one store; it unifies the front door first
  (P1) and leaves the three implementations to be merged later.
- It does not change the UI. The UI already speaks HTTP to Core.
- It does not delete HTTP immediately. Each listener is removed in the phase
  that proves the replacement, and P6 is where the default start set changes.
- It does not add a daily order cap by pretending one exists. G3 is new and is
  declared as new.

---

## 6. Risks

| Risk | Mitigation |
|---|---|
| Cloud imported in-process pulls its own config and starts a second llama server | Import only the inference path; assert one `llama-server` process per model in the gate |
| In-process import changes startup time past the 120 s Core budget | Measure boot time in P3 gate; the 30 s wait in `main.py` stays as the budget |
| Trading refactor changes a state string the UI reads | Freeze the strings in P4 gate; the UI contract test covers the shape |
| Frozen EXE misses a hidden import | `niblit.spec` change plus a clean-machine start in P6 |
| A phase tempts a "small" rewrite | Rule 2: one module, wrap only. A rewrite is a rejected phase |

---

## 7. Definition of done

1. One Core process owns authority and runs the sub-modules in-process.
2. No listener on 8791, 8792, 8100, 8768, 8772, 8795, 8796, 8797, 8802-8805 in
   the default local profile. 8801 stays. 8794 stays (one, for remote clients).
   8793 stays (Python 3.10). llama.cpp ports stay (model servers).
3. Every internal call in `01-IPC-CONTRACT.md` has a schema and a handler.
4. `kernel.health` reports modules and guardrail counters from one source.
5. All guardrail tests pass, including G3.
6. The eight layers still point one way, and L8 is still the only safety spine.
