# The Niblit Architecture Book

Status: living reference · written from the code and live probes on 2026-12-02,
re-checked against the running Core on 2026-12-03.
Scope: `niblit-core`, `niblit-cloud-server`, `niblit-ui`, the shared workspace
configuration, and the BountyForge/model sidecars they observe.

This book separates three evidence classes and keeps them separate throughout:

1. **Documented** — stated here or in an ADR. May be stale.
2. **Configured** — present in a manifest, profile or settings file. May not be mounted.
3. **Observed** — returned by a live probe or a receipt from the running system.

Nothing below promotes one class to another. Where a statement is only
documented, it says so.

---

## 1. Authority model

Niblit is one authority with several runtimes:

| Layer | Owner | May decide | May not decide |
|---|---|---|---|
| Core | `niblit-core` | identity, roles, workspaces, capabilities, approvals, task lifecycle, canonical memory | model inference, broker orders |
| Cloud | `niblit-cloud-server` | model runtime, GGUF identity, derivative vectors, governed trading workflows | approvals, permissions, memory authorship |
| Lean | `niblit-lean-algos` | quantitative analysis and proposals | execution authority |
| Presentation | `niblit-ui`, Android, MCP clients | how state is shown and which governed contract is invoked | policy, approvals, local parallel state |

The rule that keeps the model coherent: **transport never becomes authority**.
A caller reaching Core over MCP, HTTP, a tunnel or the desktop UI is
authenticated and authorised the same way.

Canonical memory is Core's memory desk ledger, exposed by one API
(`modules.memory_api.MemoryStoreAPI`, port 8772). Cloud vectors carry Core
provenance and are rebuildable derivatives (`docs/MEMORY_OWNERSHIP.md`).
`niblit_memory.json`, `niblit_fused.sqlite` and `niblit_data.sqlite` are legacy
compatibility snapshots. A pipeline writes memory only through the API.

## 2. Repository map

### 2.1 niblit-core (`repositories/Niblit`)

- `server.py` — the composed FastAPI application. Mounts `/control`, `/market`,
  `/api/capabilities`, `/internet`, `/memory`, `/api/commands`, telemetry and
  the desktop control surfaces.
- `modules/control_api.py` — `/control/*`: models, services, capabilities,
  architecture, audit, doctor, runtime, listeners, MCP profiles/status/approvals,
  and (new) provider readiness plus MCP endpoint posture. A guarded read accepts
  an `Origin` only when it is in the same `NIBLIT_UI_ORIGINS` set the CORS
  middleware uses; any other origin gets `403 origin_refused`.
- `modules/approval_authority.py`, `modules/agent_tool_approval.py` — digest-bound,
  single-use approvals with TTL; the queue exposes metadata but never bearer IDs.
- `modules/agent_task_engine.py` — bounded task lifecycle, step approval, resume.
- `modules/governance_core_integration.py` — governance hooks into Core.
- `modules/mcp_server.py`, `modules/mcp_agent_bridge.py` — legacy in-process MCP
  handler routes (standalone stdio/HTTP entry points removed) and the bridge from
  external agents into Core's governed loop; the external connector is the gateway on 8794.
- `modules/capability_registry.py` — persistent SQLite registry of MCP servers,
  tools and skills; resolution is not permission, and skills supply instructions
  only.
- `modules/agent_skill_registry.py` — `SKILL.md` discovery. Roots: repo `skills/`,
  `NIBLIT_SKILL_ROOTS`, `<workspace>/.agents/skills`, `<workspace>/.claude/skills`,
  then `~/.claude`, `~/.continue`, `~/.niblit`, `~/.codex`. First name wins.
- `modules/llm_provider_manager.py` — provider availability for `hf`, `anthropic`,
  `qwen`, `llama3`, `ruflo`. Surfaced read-only at `/control/providers`.
- `modules/runtime_doctor.py` — supervisor dependency and process-identity report.
- `modules/quant_strategies_registry.py` — read-only, paper-only bridge to the
external `D:\NiblitAIOS\quant-strategies` repository; declarative registry is
`config/quant_strategies_registry.json` (`niblit.quant-strategies-registry/1`).
- `modules/native_llm/` — the native parameter pipeline (partitions, adaptation).
  The training, quantization and local-serving standard is
  [`LLM_ENGINEERING_AND_TRAINING_STANDARD.md`](LLM_ENGINEERING_AND_TRAINING_STANDARD.md).
- `docs/architecture/` — ADR series (`ADR_20261128*`, `ADR_20261129*`,
  `ADR_20261130_R48_NATIVE_MOBILE_GATEWAY_DOCTOR.md`) that this book indexes
  rather than duplicates.

### 2.2 niblit-cloud-server (`repositories/niblit-cloud-server`)

- `app/inference/` — model runtime, GGUF metadata probing.
- `app/cognitive_gateway/pgvector_store.py` — derivative vectors with
  `source_doc_id` / `text_sha256` uniqueness and supersede semantics.
- `app/cognitive_gateway/memory_runtime.py` — backend selection, durable writes.
- `app/trading/governed_workflows.py` — tunnel/MCP posture classification,
  endpoint diagnosis, governed acceptance gates.
- `app/trading/bountyforge_doctor_bridge.py` — read-only doctor command with
  `BOUNTYFORGE_ALLOW_WORKFLOW_MUTATIONS=0`.
- `app/trading/cloud_structural_diagnostics.py` — GGUF body floor plus doctor.

### 2.3 niblit-ui (`repositories/niblit-ui`)

- `src/pages/ControlPlanePage.tsx` — tabs: models, services, capabilities,
  architecture, audit, doctor, MCP.
- `src/pages/DeskPage.tsx` — read-only control desk: doctor, architecture
  verification, services, capabilities/skills, approvals, audit trail, memory,
  cloud, providers, models + GGUF verify, MCP endpoint posture. Routed at
  `/desk` and linked from the shell nav as *Control desk*.
- `src/pages/ArchitecturePage.tsx` — evidence-led layer map.
- `src/pages/CapabilitiesPage.tsx` — MCP servers, tools, skills; honours
  `?tab=` deep links so `/capabilities?tab=skills` opens the skills table. The
  shell nav carries both *Capabilities* and *Skills* entries.
- `src/components/McpControlPanel.tsx` — profiles, principals, workspace
  selection, task and desktop approvals, endpoint posture.
- `src/components/SystemInspector.tsx` — system/activity/memory/tasks/models;
  LLM providers now read `/control/providers`, research providers keep
  `/internet/capabilities`.
- `src/services/{controlPlaneApi,doctorApi,mcpControlApi,capabilitiesApi}.ts` —
  typed clients; every call surfaces the backend's own error text.
- `src-tauri/src/lib.rs` — host probes (`probe_niblit_services`,
  `probe_local_model_status`, `run_bountyforge_doctor`, Ollama streaming).

## 3. Request traces

### 3.1 A UI read

`DeskPage` → `controlPlaneApi.overview()` → `GET http://127.0.0.1:<core>/control/overview`
→ `guard(request)` (bearer token, else loopback plus known UI origin) → probes
→ JSON with `contract`, `models`, `services`, `capabilities`, `audit`,
`providers`. The UI renders the value or the error; it never substitutes a
healthy default.

### 3.2 A governed mutation

An agent proposes a step → `agent_task_engine` records it → the step needs an
approval → `approval_authority` issues a digest-bound, single-use, TTL-bound
record bound to principal, tool, workspace, target/content or argv → the operator
approves in `McpControlPanel` → execution consumes the approval once → an audit
receipt is appended → the UI shows the receipt or the refusal.

### 3.3 Model identity and GGUF

Core discovers GGUF files on disk for identity (path, size, quantisation, SHA-256
on verify). Structural checks read a 24-byte header: magic `GGUF`, version,
tensor count, metadata count, then compare the file size with
`24 + tensor_count * 24 + metadata_field_count * 13`. A header question never
requires reading the body. Cloud keeps `inspect_gguf_metadata` as the
authoritative parser.

### 3.4 Derivative memory

Core authors the memory and its embedding. Cloud's `MemoryRuntime` classifies the
derivative key (`insert`, idempotent retry, supersede, duplicate-content
conflict) and writes it through `PGVectorStore.write_derivative`, which locks the
source row, enforces one row per `source_doc_id`, and supersedes in place. The
receipt names the action and the affected doc ids.

## 4. Capability, skill and approval lifecycle

1. **Discover** — MCP manifests and native tool registrations are read.
2. **Register** — the capability registry records risk class, side-effect level,
   permissions and allowed workspaces. Registration is not permission.
3. **Resolve** — workspace, role, scope and availability decide what a caller may
   consider. A denied tool carries a reason.
4. **Approve** — mutating steps raise a bound approval; read-only steps do not.
5. **Execute** — one consumption, one audit receipt, one outcome.
6. **Report** — the UI shows the receipt or the refusal code.

Skills (`SKILL.md`) sit beside this flow: they are instructions a model may load,
never a grant. The workspace skills under `.agents/skills` are canonically
authored and mirrored into `.claude/skills` by
`scripts/sync_agent_skills.py`, which refuses silent divergence.

## 5. Diagnostics

| Question | Contract | Evidence class |
|---|---|---|
| Is the runtime ready? | `GET /control/doctor` (`niblit.system-doctor/1`) | observed |
| Which services are healthy? | `GET /control/services` | observed (probe + latency) |
| Which capabilities resolve? | `GET /control/capabilities`, `/api/capabilities/resolve` | observed |
| Which LLM providers are available? | `GET /control/providers` | observed (manager flags, 30 s cache) |
| Which MCP endpoints are declared, loopback or tunnel? | `GET /control/mcp/status` → `endpoint_posture` | configured + observed probe |
| What model files exist and match? | `GET /control/models`, `verify` action | observed |
| What is awaiting approval? | `/control/mcp/task-approvals`, `/control/mcp/desktop-approvals` | observed (metadata only) |
| What did the doctor say on Cloud? | `app/trading/cloud_structural_diagnostics.py` | observed when invoked |

A probe failure is reported as `unavailable`, `offline` or `unreachable` with its
reason. A cached value is labelled by its `probed_at`.

## 6. Intended versus observed

| Area | Intended | Observed on 2026-12-02 |
|---|---|---|
| Provider status | One honest list including `ruflo` | `GET /control/providers` on live Core `:8801` returned 5 providers on 2026-12-03 — `hf`, `anthropic`, `qwen`, `llama3` available, `ruflo` unavailable with reason — active `qwen`, `probed_at` recorded (30 s cache) |
| MCP endpoints | Distinguish loopback from tunnel | `/control/mcp/status` returned `endpoint_posture` counts `{loopback: 2, tunnel: 1, remote: 0, invalid: 0}`, one tunnel URL from `.agents/mcp.json`, loopback gateway `127.0.0.1:8794/mcp` reachable |
| Skills | Workspace skills discoverable by Core | `.agents/skills` roots added; three workspace skills authored and mirrored byte-for-byte, and after `POST /api/capabilities/sync` `/api/capabilities/registry` listed 19 skills including all three as enabled `first_party` |
| Control desk | One readiness view | `/desk` routed, present in the shell nav, composing doctor, architecture verification, services, capabilities/skills, approvals, audit, memory, cloud, providers, models and MCP posture |
| Cloud inference | Ready when models are served | depends on the Cloud process and model availability; the desk reports unreachable rather than guessing |
| Trading | Paper only | `NIBLIT_TRADING_BACKEND=paper`; no live order path was enabled |
| PostgreSQL/pgvector | Production index | not exercised against a live database in this session; fake-connection tests only |

## 7. Multi-agent roles

| Agent | Role | Boundary |
|---|---|---|
| Operator (Riyaad) | authority: approves mutations, sets policy | the only approval source |
| ChatGPT | external coding/analysis client over MCP | read-only scopes unless a mutation is explicitly approved |
| Gemini | external client over the same MCP facade | same identity, scope and workspace rules |
| Freebuff | workspace coding agent; authors skills and code, runs tests | cannot self-approve or bypass Core |
| Desktop Commander | host inspection and governed desktop actions | read-only discovery separate from approved mutation |
| Niblit loops | bounded diagnostics, learning and task execution | bounded steps, checkpoints, receipts |

Agents share one facade. None of them receives `niblit.approve` by default, and
`localmodel.agent` must never receive it.

## 8. Milestones for Niblit as a task executor

1. Core doctor reports no unresolved blocking dependency.
2. The task's workspace resolves the required capabilities as approved.
3. The needed provider or model is observed available, or the task does not need
   one.
4. Every mutating step has a matching, unconsumed approval record.
5. Execution yields a receipt and an audit entry; refusals carry stable codes.
6. Idempotent contracts (derivative dedupe, model verify) are safe to replay;
   everything else says explicitly that it is not.
7. No listener was restarted and no live trading path was enabled to reach the
   milestone.

## 9. Official references

- FastAPI — dependency injection, `APIRouter`, `TestClient`
  (https://fastapi.tiangolo.com/).
- Model Context Protocol — transports, tools, resources, prompts
  (https://modelcontextprotocol.io/specification).
- Tauri v2 — commands, capabilities, IPC (https://v2.tauri.app/).
- PostgreSQL `pgvector` — vector types, operators, indexes
  (https://github.com/pgvector/pgvector).
- GGUF — file format specification
  (https://github.com/ggml-org/ggml/blob/master/docs/gguf.md).
- SQLite — WAL mode and concurrency
  (https://www.sqlite.org/wal.html).
- Python `dataclasses`, `pathlib`, `threading` — standard library documentation
  (https://docs.python.org/3/library/).

## 10. Related internal documents

- `docs/MEMORY_OWNERSHIP.md` — one-way memory ownership.
- `docs/architecture/ADR_20261128F_R21_four_pillar_integration.md`
- `docs/architecture/ADR_20261129B_RUNTIME_SUPERVISOR_HARDENING.md`
- `docs/architecture/ADR_20261129H_NATIVE_GGUF_METADATA.md`
- `docs/architecture/ADR_20261130_R48_NATIVE_MOBILE_GATEWAY_DOCTOR.md`
- `docs/architecture/ADR_R27_EXTERNAL_CAPABILITY_GATEWAY.md`
- `docs/DESKTOP_RUNTIME_ARCHITECTURE.md`

Where this book and an ADR disagree, the ADR records the decision and this book
records the integrated view; the running receipts decide what is true now.
