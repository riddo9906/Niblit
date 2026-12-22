# Niblit Agent Harness Architecture

One architecture for every Niblit agent harness. Local GGUF models (llama.cpp
Vulkan and Ollama), Freebuff, Antigravity, Codex/OpenAI and Claude Code are
selectable through one registry and share one governed executor, one approval
store, one memory API with provenance, one prompt assembler, one workspace, one
documentation roadmap and the `agent-collab` room.

Status: **Phase 1 delivered and proven live** (2026-12-21). Phase 2 (external
harness wiring and verification) is listed at the end.

## Before

What already existed, and what was missing:

| Area | Existed before | Missing before |
| --- | --- | --- |
| Tool execution | `modules/llm_tool_loop.py` `LlmToolLoop` (single governed loop), `modules/core_tool_runtime.py` (registered tools, Layer 8 policy check) | No way for a local GGUF model to receive the shared agent tool surface as a selectable harness |
| Approvals | `modules/approval_authority.py` (one-time approvals, role `niblit.operator`) and `/api/agent/tools/approve-once` in Core | No harness flow calling it |
| Policy | `contracts/governance/layer8-policy.v1.json`, `desktop-tool-policy.v1.json`, PDP | - |
| Memory | `modules/memory_api.py`, memory lab ledger + gateway, `memory_map` / `memory_remember` tools via `NativeMemoryBridge` | No shared memory scope declaration for harnesses |
| Prompt | `modules/chat_prompt.py` `build_chat_prompt` (persona + memory retrieval with citations), `modules/context_assembler.py` | No harness prompt block describing the shared architecture |
| Workspace | `modules/workspace_selection.py` (`niblit-workspace` root, workspace `chat`), governed workspace tools | No shared roadmap document and no harness-facing shared definition |
| Local models | `modules/local_inference/` layer over llama.cpp + Ollama, contract `niblit.inference-harness/1`; Cloud `/v1/chat/completions` serves managed llama.cpp GGUFs | `LlmToolLoop.chat` could only call the Cloud endpoint; no injectable inference transport for the local backend |
| External agents | Niblit MCP gateway + client profiles (`config/mcp_client_profiles.v1.json`); real local configs: `~/.freebuff/mcp.json` (niblit mcp enabled), `~/.codex/config.toml` (`[mcp_servers.niblit_mcp]`), `~/.claude.json` (desktop-commander only), `~/.gemini/antigravity-cli` (no Niblit entry) | No registry entry, no honest local detection |
| Collab | `modules/agent_collab_room.py`, room `agent-collab`, scope `niblit.collab` | Not referenced from a harness definition |

Note on naming: "harness" already meant the inference backend wrapper in
`modules/local_inference` (`niblit.inference-harness/1`). That meaning is kept
untouched. The new selectable-harness contract is `niblit.agent-harness/1`.

## Wanted

1. One registry contract `niblit.agent-harness/1` with selectable harnesses
   `local`, `freebuff`, `antigravity`, `codex`, `claude-code`. Each entry holds
   connection facts and credential **file paths only**, never secrets.
2. Local GGUF specialists appear as models in the same list, with the same
   tools, skills, prompt, memory and workspace access as any other harness.
3. Every harness and model uses the one existing stack:
   - workspace read/search/list/write/edit tools,
   - CLI commands only through the governed executor and one approval store,
   - memory read/write with provenance,
   - one prompt assembler, docs and roadmap.
4. External harnesses are reported honestly from their real local CLI/MCP
   configuration. No invented bridge, no fake launch.
5. One shared workspace + roadmap doc + memory scope for all harnesses, local
   models and collab clients.
6. Tests for registry, selection, tool exposure, approval behaviour, shared
   workspace and memory. No existing behaviour broken.

## Method

No second authority was added. Every harness borrows the same ones.

### New files

| File | Role |
| --- | --- |
| `config/agent_harnesses.v1.json` | Registry: 5 harnesses, shared block, tool surface `shared_agent_v1` |
| `modules/harness_registry.py` | Load/validate registry, on-demand local model probe (Cloud `/health` + local inference layer), read-only external config detection, selection store (`<data dir>/harness_selection.json`) |
| `modules/shared_workspace.py` | `niblit.shared-workspace/1`: shared workspace root (`niblit-workspace`, workspace id `chat`), roadmap path + one-time seeding, memory scope, collab room, governance references |
| `modules/harness_runtime.py` | `run_task`: runs the selected local harness through the ONE `LlmToolLoop`; local inference transport adapter |
| `docs/SHARED_AGENT_ROADMAP.md` | Template source for the shared roadmap |
| `tests/test_agent_harness.py` | 13 tests |

### Changed files

- `modules/llm_tool_loop.py`: `_complete_chat` seam and optional
  `inference=` argument on `chat()` / `_select_tool_action()`. Default is the
  existing Cloud call. A harness may pass a local inference callable with the
  same OpenAI-shaped request/response. Tool validation, permissions, Layer 8
  policy, approvals, trace and receipts stay in the loop.
- `server.py`: routes `GET /api/harnesses`,
  `GET /api/harnesses/selection`, `POST /api/harnesses/select`,
  `POST /api/harnesses/run`, `POST /api/harnesses/{harness_id}/run`. They use
  the same `control_api.guard`, local-operator principal context, agent
  principal (`agent.niblit`, role `niblit.engineering_operator`), workspace
  guard and approval registration as the governed chat route.

### Shared workspace, roadmap and memory

- Shared workspace root: `niblit-workspace` root from the existing
  `modules/workspace_selection.py` (`NIBLIT_WORKSPACE_ROOT`, here
  `D:\NiblitAIOS\workspace`), workspace id `chat`.
- Shared roadmap: `<shared root>/ROADMAP.md`, seeded once from
  `docs/SHARED_AGENT_ROADMAP.md`; an existing roadmap is never overwritten.
- Shared memory scope: memory-lab defaults namespace `desktop`, principal
  `desktop_operator` (overridable with `NIBLIT_MEMORY_LAB_NAMESPACE` /
  `NIBLIT_MEMORY_LAB_PRINCIPAL`); records carry provenance.
- Shared collab room: `agent-collab`, scope `niblit.collab`, Core-owned.
- `GET /api/harnesses` returns the `shared` block on every harness entry.

### Tool exposure per harness

- Local models (`execution: core_governed_loop`): loop receives exactly the
  `shared_agent_v1` schemas: `workspace_list`, `workspace_search`,
  `workspace_read`, `workspace_inspect_python`, `workspace_write`,
  `workspace_edit`, `run_tests`, `memory_map`, `memory_remember`,
  `mcp_desktop_run_bounded_command`. `run_task` fails closed if the loop lacks
  any listed tool.
- External harnesses (`execution: desktop_client_via_niblit_mcp`): Core does
  not spawn or drive the desktop app. `POST /api/harnesses/run` returns HTTP 409
  `harness_runs_on_desktop` for them. They reach the same architecture through
  the existing Niblit MCP gateway profiles (`recommended_profile` per harness)
  and the `agent-collab` room; the registry reports what their local config
  actually contains:
  - freebuff: `~/.freebuff/mcp.json` has an enabled `niblit mcp` server, 20
    allowed tools -> `configured`
  - codex: `~/.codex/config.toml` has `[mcp_servers.niblit_mcp]` -> `configured`
  - antigravity: `~/.gemini/antigravity-cli` exists, no Niblit MCP entry ->
    `client_found_mcp_not_configured`
  - claude-code: `~/.claude.json` has only `desktop-commander` ->
    `client_found_mcp_not_configured`

### Local model discovery and limits

`GET /api/harnesses` probes on demand with bounded timeouts: Cloud `/health`
(managed llama.cpp GGUFs) and the local inference layer `models()` (llama.cpp /
Ollama) run concurrently; the layer's blocking probe runs in a worker thread.
Model tier comes from the parameter count in the model id: `chat` <= 4B, `hard`
<= 8B, larger is `above_ceiling` and refused by select/run. Non-chat models
(no `chat` capability, e.g. `nomic-embed-text`) are not listed as selectable
chat models.

## Proof (live, 2026-12-21)

### Environment

- Production Core (port 8801, PID 12008) was not touched or restarted.
- A second Core instance ran from the repo tree on `127.0.0.1:8812` with its
  own data directory (`D:/NiblitAIOS/tmp/harness-proof-20261221/data`), sharing
  Cloud 8791, the memory-lab ledger and `NIBLIT_WORKSPACE_ROOT=D:/NiblitAIOS/workspace`.
  Proof-instance overrides: `NIBLIT_TOOL_LOOP_SINGLE_PASS=1`,
  `NIBLIT_CHAT_TOOL_TOP_K=10`, `NIBLIT_RUNTIME_SUPERVISOR_MANAGED=0`,
  `NIBLIT_SHARED_ADMISSION=0` (so the live production session keeps the shared
  admission lease).
- Model: Cloud-served managed llama.cpp GGUF `qwen2.5-coder-3b` (tier `chat`).
- Evidence files: `D:/NiblitAIOS/tmp/harness-proof-20261221/` (`harnesses.json`,
  `select.json`, `run2.json`, `run3.json`, `approve3-result.json`,
  `approve3-replay.json`, `core-8812.log`).

### 1. Registry lists harnesses and shared definition

`GET /api/harnesses` -> HTTP 200 in 6.3s, contract `niblit.agent-harness/1`:

- local: `status=available`, models `llama3.2-1b`, `qwen2.5-0.5b`,
  `qwen2.5-0.5b-behaviour`, `qwen2.5-coder-3b`, `qwen3-4b` (managed llama.cpp,
  `core_loop_default`) and `qwen3:8b` (Ollama, `local_inference_layer`, tier
  `hard`); both sources `available: true`.
- freebuff `configured`; codex `configured`; antigravity and claude-code
  `client_found_mcp_not_configured`.
- `shared`: workspace root `D:\NiblitAIOS\workspace`, roadmap
  `D:\NiblitAIOS\workspace\ROADMAP.md` (`exists: true`), memory scope
  `desktop`/`desktop_operator`, collab room `agent-collab`.

### 2. Select harness

`POST /api/harnesses/select {"harness":"local","model":"qwen2.5-coder-3b"}` ->
HTTP 200 in 5.1s:

```json
{"contract":"niblit.agent-harness/1","harness":"local","model":"qwen2.5-coder-3b",
 "tier":"chat","runnable_from_core":true,"selected":true,"execution":"core_governed_loop"}
```

Persisted to `data/harness_selection.json`; `GET /api/harnesses/selection`
returns the same record.

### 3. Run a task: shared workspace read/write and memory read/write

`POST /api/harnesses/run` (request `ddfa9e49b8fc4bb5bcbe47e5538cab36`) -> HTTP
200 in 163.6s. The local GGUF model itself emitted the tool calls; Core executed
them through the one governed loop. Trace (verified receipts):

| Tool | Status | Evidence |
| --- | --- | --- |
| `workspace_read {"path":"ROADMAP.md"}` | success | content returned from `D:\NiblitAIOS\workspace\ROADMAP.md` |
| `workspace_write {"path":"harness-proof-note.md", ...}` | success | `written: true`, `workspace_root: D:\NiblitAIOS\workspace`; file on disk (103 bytes, "# Harness proof note ...") |
| `memory_remember {"subject":"harness-proof-note", ...}` | success | `stored: true`, `id: a00354f9-3f86-5d34-9dcb-8a9a5e35f7e6`, `kind: task_summary`, `verification: unverified`, `store: memory_desk` |
| `memory_map {"query":"harness proof note"}` | success | returned that record with `citation: task_summary://ddfa9e49b8fc4bb5bcbe47e5538cab36-summary#offset=0`, `confidence: 0.6` |
| `mcp_desktop_run_bounded_command` | rejected, then `authorization_required` | model sent a wrong `root_id`; handler later refused it honestly (`workspace_root_mismatch`); the approval was recorded and consumed |

Prompt memory read: `memory_retrieval.enabled = true` with 4 citations from the
memory-lab ledger (for example `task_summary://ee4c9d5da013481680780786a8b4311e-summary#offset=0`).
The 3B model's prose was unreliable after tool use, so Core appended the
verified tool receipts; the receipts are Core execution records, not model prose.

### 4. Run a task: governed CLI command waiting for approval

`POST /api/harnesses/run` (request `6f9cc064cce5492ebd027c86a77eb72f`) -> HTTP
200 in 24.7s. The model called
`mcp_desktop_run_bounded_command {"command_id":"python_version"}`.

- Trace: `status: authorization_required`, error
  `Layer 8 policy denied this capability: approval_required`, workspace `chat`.
- Pending approval `niblit-apr-3UuqN_yq9d91uyFKGwn_99SW1rqTUtqfzrN68L-F1y8`,
  display `python --version`, cwd `D:\NiblitAIOS\workspace`, timeout 30s.
- Reply: "Core needs your approval before it can run
  mcp_desktop_run_bounded_command. No action ran yet."

### 5. Approve once and execute through the same loop

`POST /api/agent/tools/approve-once` with `Origin: http://127.0.0.1:8812` and
`Host: 127.0.0.1:8812` -> HTTP 200 in 0.09s:

```json
{"status":"success","tool":"mcp_desktop_run_bounded_command","error":null,
 "approval_recorded":true,"persistent_permission_changed":false,
 "result":{"ok":true,"command_id":"python_version","executable":"python",
           "argv":["--version"],"cwd":"D:\\NiblitAIOS\\workspace",
           "exit_code":0,"stdout":"Python 3.14.6\n",
           "side_effect_level":"PROCESS_EXEC","approval_required":true,
           "audit_recorded":true}}
```

Replay of the same approval id -> HTTP 404
`{"detail":"Tool approval is unavailable or already consumed"}` (single use).

One approval store row (`data/core_operator_approvals.sqlite3`,
`operator_approvals`): `principal_id=agent.niblit`,
`tool_name=desktop_run_bounded_command`, `workspace_root=D:\NiblitAIOS\workspace`,
`status=consumed`, `approved_by=human.local_operator`,
`approver_role=niblit.operator`, `channel=operator_ui`, action bound to
`command_id=python_version` + `target_path`.

### 6. Tests

- `python -m pytest tests/test_agent_harness.py --basetemp=<abs>` -> 13 tests
  pass: registry contract and no inline secrets; shared tool surface is a
  subset of the governed loop; model tiering/ceiling; selection persistence and
  validation; honest external detection; harness listing; shared workspace,
  roadmap seeding and memory scope; injected-inference loop keeps Layer 8
  approval gating; single-use approval executes `python_version` once then
  returns `approval_replayed`; local inference transport adapter; harness run
  wiring; honest refusal of external harness run.
- Existing tests also pass: `tests/test_layer8_dispatch_integration.py`,
  `tests/test_agent_tool_approval.py`, `tests/test_chat_prompt.py`,
  `tests/test_local_inference_layer.py`, `tests/test_local_model_mcp_profile.py`.
- `tests/test_core_tool_runtime.py::test_inference_chat_tools_branch` fails in
  this tree for a pre-existing reason unrelated to this change: it asserts the
  `/v1/inference/chat` prompt starts with the raw user text, while the existing
  `_assembled_chat_prompt` sends the persona prompt first. The other tests in
  that file pass.

## Phase 2 (next)

1. Freebuff: verify its `niblit mcp` server tools (governed write/memory/collab)
   against the shared workspace roadmap and record a live collab message.
2. Codex/OpenAI: confirm its token scopes include `niblit.collab`; add the
   shared roadmap path to its project instructions.
3. Antigravity: add the Niblit MCP server entry (endpoint + approved profile,
   start with `gemini.collaborator`), then verify tools.
4. Claude Code: add the Niblit MCP server entry (profile `claude-svc-01`), then
   verify tools.
5. UI follow-up: show harness list and selected model in the Niblit UI (API
   only so far; no UI change was made or viewed).

## Phase 2 (done 2026-12-21)

See `docs/AGENT_HARNESS_PHASE2.md` for external harness configs, the shared
read-only MCP tools (`niblit_shared_read`, `niblit_memory_map`), live proof and
audit rows.
