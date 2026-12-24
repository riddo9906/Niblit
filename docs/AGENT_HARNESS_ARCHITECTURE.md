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

## Phase 5 — Codex CLI harness and external approval decision (done 2026-12-23)

See `docs/CODEX_HARNESS.md` for the full before/wanted/method/proof/limits
record. Summary:

- Codex is now a Core-runnable harness (`execution=core_codex_cli`) using the
  official `codex exec` CLI with `gpt-5.6-luna`, `--ignore-user-config`,
  read-only sandbox, `stdin=DEVNULL`, bounded output/timeout, and only
  `mcp_servers.niblit_mcp` passed by CLI override. `~/.codex/config.toml` was
  not edited; credentials stay in the existing ChatGPT login and `auth.json` is
  never read.
- `codex/gpt-5.6-luna` is exposed honestly as harness-backed
  (`external_subscription_harness`, `raw_model_api=false`) in `/api/models`,
  `/v1/inference/models`, `/api/models/providers`, chat and harness routes.
  Cloud `/v1/models` remains local GGUF only; default `qwen3-4b` is unchanged.
- The existing single approval store now has an external decision route,
  `POST /api/operator/approvals/{approval_id}/decision`, using the existing
  `approval_authority.decide_agent_tool_approval` binding, expiry and single-use
  rules. It records the human decision only and never executes the tool.
- Live proof: chat answer `CODEX_LIVE_CHAT_OK` with `source=codex_cli`; governed
  `niblit_shared_read` on `ROADMAP.md`; `niblit_memory_map` cited record; one
  collab post as `chatgpt.user` (seq 228); one pending `niblit_shared_edit`
  approval approved once and consumed on retry with backup; second decision
  refused with `approval_already_decided`. Focused backend tests (33) and UI
  typecheck/build passed.
- Known limits: Core cold-start can delay the first external write past the 60s
  facade timeout; external approval retry remains manual. Repository source
  reads are bounded as described in Phase 5b below (no search/glob yet;
  `niblit_list_repositories` stays denied for `chatgpt.user`). No live order
  endpoint was called; MT5 adapter stayed demo-read-only; no commit or push.

## Phase 5b — governed repository file-read for Codex (done 2026-12-23)

See `docs/CODEX_HARNESS.md` for the full record. Summary:

- New read-only policy `modules/repository_read.py` (`niblit.repository-read/1`)
  resolves only registered repository ids (`config/repositories.json`), keeps
  relative paths inside the repository root, refuses secret/auth/.env/.git/
  dependency files and binary or unsupported extensions, and bounds reads to
  `400000` bytes, `4000` request chars, optional line ranges up to 2000 lines.
- First-party repository MCP server adds `read_repository_file`; gateway adds
  `niblit_read_repository_file`; manifest and exposure declare it read-only
  (`niblit.repository.read_file` -> `mcp_repository_read_repository_file`,
  scope `niblit.read`, no approval). Only the `chatgpt.user` profile gains it
  (29 -> 30 tools); the Codex prompt names it.
- Live proof: Codex chat through the public route read `niblit-core`
  `modules/repository_read.py` lines 80-112 with `max_chars=1200` -> `ok=true`,
  `read_only=true`, bounded `end_line=102`, `total_lines=220`, matching SHA-256
  `0ec038977cd4...`, `audit_recorded=true`; `external_audit` row 951 allowed/
  success. Same turn `niblit_list_repositories` stayed denied
  (`role_not_permitted`, row 950). `tests/test_repository_read.py` 6 passed;
  related surface/profile/external suites passed; Core PID 25488 healthy,
  gateways 8794/8802/8804 healthy, Cloud default `qwen3-4b`, MT5
  `demo-read-only`.

## Phase 5c — automatic Retry Codex after approval or denial (done 2026-12-23)

See `docs/CODEX_HARNESS.md` for the full record. Summary:

- New `modules/codex_approval_retry.py` (`niblit.codex-approval-retry/1`) saves
  bounded retry context (tool, exact arguments, task, model, workspace) keyed by
  approval ID when Codex returns `pending_approvals`, and builds/runs the retry
  turn through the existing Codex harness and Niblit MCP gateway. The approval
  store and MCP handler remain the single authority; retry never executes a
  tool directly.
- Core adds `POST /api/operator/approvals/{approval_id}/retry` (trusted origin +
  `niblit.operator`) for both approved and denied decisions; it refuses pending,
  consumed, expired, missing-context and tool-mismatch records. UI calls it
  automatically after the decision route for both approve and deny.
- Proof: 38 focused backend tests passed; UI typecheck, transport tests (5) and
  production build passed. Live after Core reload (PID 10396): pending
  `niblit_shared_edit` on `ROADMAP.md` denied via the decision route, then
  `POST .../retry` returned HTTP 200 in 29.5s; Codex retried the same tool with
  the original arguments plus `approval_id` and got `approval_denied`. The file
  stayed unchanged and the approval row stayed `denied`/unconsumed. Real UI
  proof after the UI fix used a second pending `ROADMAP.md` edit; the approval
  card opened by default with tool/target/action details, retry guidance and
  both buttons. Clicking Deny triggered the retry request (HTTP 200); the card
  stayed open, showed `approval_denied`, cleared the stale approval error, and
  the file stayed unchanged. Approve button was visible but not clicked; the
  approve flow remains covered by tests and the earlier live single-use consume
  proof.

## Phase 8 — harness parity for Codex, Antigravity and Freebuff (done 2026-12-23)

Detail and live proof: `docs/CODEX_HARNESS.md` ("Harness parity slice").

- Before: `chatgpt.user` had 30 read tools; only Codex had an adapter/model
  entry. Wanted: governed operator scope for Codex plus Antigravity and
  Freebuff harnesses in the same shape.
- Method: three principals on `niblit.engineering_operator`, seven workspaces;
  71 exposure tools; three 36-tool MCP profiles; new governed
  `niblit_shared_list`, `niblit_memory_remember` (approval-gated),
  `niblit_market_desk_read`, `niblit_list_tasks`, `niblit_list_runs`;
  `modules/antigravity_harness.py` and `modules/freebuff_harness.py`; gateway
  top-level workspace fix; Codex harness retry-context saving. Ports and
  `~/.codex/config.toml` unchanged.
- Proof: `/api/models` lists Codex and eight `antigravity/<model>` entries with
  `harness_backed: true`, identity `antigravity.user`; Freebuff reports
  `freebuff_cli_not_installed` with Desktop running. Codex
  `niblit_shared_edit` requested approval
  `niblit-apr-YKzidxqntAbRVLzvrM7m6xF0agM9TkMbPekc6q8lGzg`; operator
  `approve_once` and retry succeeded, changed `D:/NiblitAIOS/workspace/docs/shared-edit-live-proof.md` to `status: after harness parity 2026-12-23`,
  consumed the approval as `human.local_operator`, and audit rows 1016/1017
  recorded principal `chatgpt.user` plus that approval ID. Codex
  `niblit_memory_remember` requested a pending approval, then denied.
  Antigravity refused in 0.01s with `antigravity_mcp_unavailable`; Freebuff
  refused in 0.23s with `freebuff_cli_not_installed`. 111 focused tests passed.
- Open: Antigravity needs interactive `agy` `/mcp`; Freebuff needs an official
  CLI headless path; dedicated gateway routing for the new identities is
  configuration-only until those paths exist.

