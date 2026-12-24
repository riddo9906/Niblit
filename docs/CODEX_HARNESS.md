# Codex harness (`codex/gpt-5.6-luna`)

Date: 2026-12-23. Tree: `D:/NiblitAIOS/repositories/Niblit` and
`D:/NiblitAIOS/repositories/niblit-ui`. Codex CLI observed at
`C:/Users/Riyaad/AppData/Local/OpenAI/Codex/bin/24dcc9f70415adc7/codex.exe`
(`codex-cli 0.180.0-alpha.5`, ChatGPT login). The path is discovered at call
time; no hash path is stored in config or code.

## Before

- `config/agent_harnesses.v1.json` listed Codex as
  `desktop_client_via_niblit_mcp`, `runnable_from_core=false`, provider-managed
  models. `/api/models`, `/v1/inference/models` and `/api/models/providers` did
  not list Codex.
- Codex's user config had a local Ollama `openai_base_url` that does not serve
  `gpt-5.6-luna`. Running the official CLI with `--ignore-user-config` returned
  `CODEX_PROBE_OK`; passing `niblit_mcp` by CLI override reached the gateway.
- `niblit_shared_edit` issued a pending Core approval ID, but there was no
  generic operator route to approve or deny an external ID.

## Wanted

Make `gpt-5.6-luna` answer through Niblit chat and the harness picker; use the
existing governed Niblit MCP path; expose the subscription model honestly as
harness-backed, not as a Cloud GGUF or raw model API; let a human decide an
external pending approval through the one Core approval store; and prove the
required actions live without changing the default `qwen3-4b`, Gordon's
`qwen3-8b`, any port (including `8794`), or `~/.codex/config.toml`.

## Method

- New `modules/codex_harness.py` (`niblit.codex-harness/1`):
  - resolves the newest `%LOCALAPPDATA%/OpenAI/Codex/bin/*/codex.exe` at call
    time (`NIBLIT_CODEX_BIN` override supported);
  - probes `--version` and `login status` without a model turn or reading
    `auth.json`;
  - runs official `codex exec --json --ephemeral --ignore-user-config --model
    gpt-5.6-luna --sandbox read-only --skip-git-repo-check` with
    `stdin=subprocess.DEVNULL`, bounded timeout/output, `approval_policy="never"`,
    only `mcp_servers.niblit_mcp.url`, and a per-tool Codex pre-call override
    `mcp_servers.niblit_mcp.tools.niblit_shared_edit.approval_mode="approve"`;
  - parses JSONL for the final answer, `niblit_mcp` tool calls, error-prefixed
    `approval_required` payloads, pending approvals and errors;
  - returns chat-shaped `source=codex_cli`, `model=codex/gpt-5.6-luna`,
    `tool_trace` and `pending_approvals`.
- Security reason for the per-tool override: Codex refuses destructive MCP tools
  before dispatch under `approval_policy="never"`. The override only lets the
  call reach Niblit; `niblit_shared_edit` still returns `approval_required` and
  Core's single approval store stays authoritative. No server-wide override and
  no `workspace-write` / `danger-full-access`.
- `config/agent_harnesses.v1.json` now uses `execution=core_codex_cli`,
  `models.mode=codex_cli`, `available_models=["gpt-5.6-luna"]`,
  `default_model="gpt-5.6-luna"`, `chat_model_id="codex/gpt-5.6-luna"`,
  `sandbox=read-only`, and the Niblit MCP URL. Backup:
  `config/agent_harnesses.v1.json.bak-buffy-codex-20261223`.
- `modules/harness_registry.py` accepts `core_codex_cli`, probes binary/login,
  reports `available`/runnable honestly and selects the model with a core route.
- `modules/harness_runtime.py` adds `_run_codex_task` and returns the existing
  `niblit.harness-run/1` receipt with `pending_approvals`. It reuses the shared
  prompt block, workspace, roadmap, memory and collab definitions, and its Codex
  guidance now names `niblit_search_repository` to discover source paths and
  `niblit_read_repository_file` for bounded registered-repo source reads.
- `modules/repository_read.py` (new, contract `niblit.repository-read/1`) owns the
  read-only file policy: registered repository id only (resolved from
  `config/repositories.json`: `niblit-core`, `niblit-cloud`, `niblit-ui`),
  relative path only, traversal/symlink escape and absolute paths refused,
  secret/auth/credential/.env/.git/dependency files refused, text/code
  extensions only, max file `400000` bytes, max request chars `4000` (kept under
  the capability bridge's 12000-char result cap), optional line range up to 2000
  lines, SHA-256 and bounds metadata, structured refusals. The same module
  also owns the read-only search/file-list policy: omit `query` to list up to
  200 permitted files, pass `query` to match paths and UTF-8 text lines (up to
  30 matches, 240-char previews), bounded by the same 400000-byte file cap,
  600-file / 2000-directory scan caps, and secret/unsupported-file skips.
- The first-party repository MCP server (`modules/mcp_servers/repository_server.py`)
  adds `read_repository_file` and `search_repository`; the first-party gateway
  (`modules/mcp_servers/niblit_gateway_server.py`) adds
  `niblit_read_repository_file` and `niblit_search_repository`;
  `config/mcp_servers/niblit.repository.json` declares both read-only;
  `config/external_exposure.json` declares them as capabilities
  `niblit.repository.read_file` -> `mcp_repository_read_repository_file` and
  `niblit.repository.search` -> `mcp_repository_search_repository`, scope
  `niblit.read`, roles include `niblit.external_agent`, no approval. Only
  `chatgpt.user` profile gains the tools (`expected_tool_count` 29 -> 31);
  `niblit_list_repositories` remains denied for `chatgpt.user` by role.
- `modules/model_providers_api.py` adds provider `codex` with
  `kind=external_subscription_harness`, `harness_backed=true`,
  `raw_model_api=false`; model discovery reads the configured model from the
  registry instead of a second hard-coded copy.
- `server.py` adds `codex/gpt-5.6-luna` to Core `/api/models` and
  `/v1/inference/models` when available; routes `codex/` in `/chat`,
  `/v1/inference/chat` and `/chat/stream` (buffered, honest non-streaming) to
  the adapter; keeps Cloud `/v1/models` local GGUF only; adds
  `POST /api/operator/approvals/{approval_id}/decision` (trusted local/Tailscale
  origin + `niblit.operator`), which only records the decision using the
  existing `approval_authority.decide_agent_tool_approval` single-use rules.
- `modules/codex_approval_retry.py` (`niblit.codex-approval-retry/1`) saves
  bounded one-hour retry context (`data_directory()/codex_approval_retries.json`,
  max 128 records, atomic replace, lock) when `_codex_chat_run` returns
  `pending_approvals`, and builds/runs the retry turn through
  `harness_runtime.run_task(harness_id="codex")` with the original arguments
  plus `approval_id`. Context is skipped for arguments over 12000 chars or
  prompts over 18000 chars; missing context falls back to manual retry.
- `server.py` adds `POST /api/operator/approvals/{approval_id}/retry` (same
  trusted-origin and `niblit.operator` gate). It refuses pending, consumed,
  expired, missing-context and tool-mismatch IDs with structured errors; accepts
  both approved and denied records (`deny` retries so Core returns
  `approval_denied`) and returns the chat-shaped Codex result plus approval
  attributes and `retry.automatic=true`. It never executes a tool directly.
- `modules/chat_stream.py` treats `codex/` as non-streaming so Core returns one
  final answer with `done.streaming=false`.
- UI: `ChatPage.tsx` adds the Codex provider group from
  `/api/models/providers`, routes `codex/` through Core (not paid OpenAI),
  renders external approval details and calls the decision route, then calls the
  automatic Retry Codex endpoint for both approve and deny decisions;
  `HarnessesPage.tsx` shows the Codex model picker; `agenticChatApi.ts` adds
  `decideExternalApproval` and `retryExternalApproval`; the chat page shows
  retrying/retried/failed state and appends retry tool traces.
- Tests: `tests/test_codex_harness.py` (new), `tests/test_agent_harness.py`,
  `tests/test_agent_tool_approval.py`, `tests/test_model_list_contract.py`,
  `tests/test_codex_approval_retry.py` (new), and
  `src/__tests__/agenticChat.test.ts`.

## Proof

- Focused backend tests: `python -m pytest tests/test_codex_harness.py
  tests/test_agent_harness.py tests/test_agent_tool_approval.py
  tests/test_model_list_contract.py -q` passed (33 tests); parser test rerun
  passed (`8 passed` in `test_codex_harness.py`).
- UI: `npx tsc --noEmit` passed; `npm run build` passed.
- Live Core after final restart: `GET /api/harnesses` showed Codex
  `status=available`, `runnable_from_core=true`, `execution=core_codex_cli`,
  `available_models=["gpt-5.6-luna"]`; `GET /api/models` included
  `codex/gpt-5.6-luna`; `/api/models/providers` reported `codex` available with
  `codex-cli 0.180.0-alpha.5`, `Logged in using ChatGPT`,
  `kind=external_subscription_harness`. `POST /api/harnesses/select` persisted
  Codex with `chat_model_id=codex/gpt-5.6-luna`.
- Chat: `POST /chat` with `model=codex/gpt-5.6-luna` returned
  `reply=CODEX_LIVE_CHAT_OK`, `model=codex/gpt-5.6-luna`, `source=codex_cli`.
- Repository source read (2026-12-23 follow-up, after Core PID 25488 and
  chatgpt gateways reloaded): `POST http://127.0.0.1:8801/chat` with
  `model=codex/gpt-5.6-luna` returned HTTP 200 in 69.8s. Codex called
  `niblit_read_repository_file {"repository_id":"niblit-core","path":"modules/repository_read.py","start_line":80,"end_line":112,"max_chars":1200}`
  -> `ok=true`, `read_only=true`, `principal_id=chatgpt.user`,
  `capability_id=niblit.repository.read_file`, `audit_recorded=true`,
  `governed_command=mcp_repository_read_repository_file`, `approval_required=false`;
  result `start_line=80`, `end_line=102` (bounded by `max_chars=1200`),
  `total_lines=220`, `size=9105`, `returned_chars=1200`, `truncated=true`,
  `sha256=0ec038977cd4f2024b2c7ef9f59e1bd3d6b87337d102ba59388d30096d1cc866`
  (matches disk). In the same turn Codex called `niblit_list_repositories` and
  received HTTP 403 `role_not_permitted` (still denied for
  `niblit.external_agent`); `external_audit` row 950 is denied/denied, row 951 is
  `niblit_read_repository_file` allowed/success for `chatgpt.user`. Final reply
  contained `REPO_READ_LIVE_OK`; `pending_approvals=[]`; no write tool was
  called. Focused test: `tests/test_repository_read.py` 6 passed; related suites
  `test_external_tool_surface_r27.py`, `test_external_integration_r27.py`,
  `test_mcp_profile_workspace_settings.py`, `test_mcp_control_api.py`,
  `test_shared_workspace_edit.py`, `test_buffy_mcp_access.py` passed. Core
  `/health` `core_bound=true`; `mcp_gateway` 8794 PID 25088 and VPS chatgpt
  backends 8802/8804 healthy; `/api/stack/status` health ok with `10 gateways
  ok`, Cloud default `qwen3-4b`, MT5 adapter `demo-read-only`.
- Governed MCP read: Codex called `niblit_shared_read` on `ROADMAP.md`
  (`audit_recorded=true`, external_audit row 895 allowed/success).
- Memory: Codex called `niblit_memory_map` and returned record
  `08522b80-4b8e-5020-b077-95e9b88bb07b` with citation (audit row 896).
- Collab: Codex posted as `chatgpt.user` message
  `msg-3b4e85e3b6d64002999f` at room seq 228; body
  `Codex harness live proof 2026-12-23: gpt-5.6-luna reached Core through the
  governed Niblit MCP path.`; audit row 897 allowed/success.
- Approval proof: Codex called `niblit_shared_edit` for
  `ROADMAP.md` replacing `## Current phase status (updated 2026-12-21)` with
  `## Current phase status (updated 2026-12-23)` and got `approval_required`,
  pending ID `niblit-apr-24VLUDcz4FMMWmq6vtPni6BXo-SzrL_yeH6D5t2CQcY`. The
  roadmap SHA-256 stayed `7631b57024507d95…` before approval. After explicit
  user approval, `POST /api/operator/approvals/{id}/decision` returned HTTP 200
  with `executed=false`, `retry_required=true`, `approval_scope="single
  invocation"`, `principal_id=chatgpt.user`. Codex retried the same call with
  the approval ID; edit succeeded, backup
  `D:/NiblitAIOS/workspace/ROADMAP.md.bak.1798053006` was created, new SHA-256
  `ff707c607c529fdb…`, and the approval row became `consumed`. Re-posting the
  decision returned HTTP 409 `approval_already_decided`.
- No live order endpoint was called; stack status showed `mt5_adapter`
  `mode=demo-read-only`. Cloud stayed `default_model=qwen3-4b`; ports were not
  changed; `~/.codex/config.toml` was not edited; no commit or push.

## Automatic Retry Codex (2026-12-23 follow-up)

- `modules/codex_approval_retry.py` stores `tool`, exact `arguments`, task,
  model and `workspace_id` keyed by `approval_id` when a Codex chat turn returns
  pending approvals. Records expire after 3600s, max 128, atomic replace with a
  lock. It retries through the official Codex harness with read-only sandbox
  and the same Niblit MCP gateway; the approval store and MCP handler remain
  the sole authority and enforce exact binding and single use.
- Retry prompt includes the approval ID, decision, tool and exact original
  arguments with `approval_id` added, requires that same one MCP call, and asks
  for truthful reporting. Denied decisions still retry the same call so Core
  returns `approval_denied`; they never claim execution.
- Core route `POST /api/operator/approvals/{approval_id}/retry` refuses
  `pending`, `consumed`, `expired` (including expired approved), missing
  context, invalid IDs and tool mismatches with structured errors. UI calls it
  automatically after `decideExternalApproval` for both approve and deny.
- Tests: `tests/test_codex_approval_retry.py` plus
  `test_agent_tool_approval.py`, `test_codex_harness.py`,
  `test_agent_harness.py` passed (38 tests); `py_compile` passed; UI
  `npx tsc --noEmit` passed, `npx vitest run src/__tests__/agenticChat.test.ts`
  passed (5 tests), `npm run build` passed.
- Live denial proof after Core reload (PID 10396): `POST /chat` created pending
  `niblit_shared_edit` ID `niblit-apr-kI4fOuPuMUbdt9amqHW4q4qvhyFM7L0mqw9op7VhWSg`
  for the `ROADMAP.md` heading and saved retry context. `POST .../decision`
  returned HTTP 200 `denied` (`executed=false`); `POST .../retry` returned HTTP
  200 in 29.5s with `retry.automatic=true`, `source=codex_cli`, model
  `codex/gpt-5.6-luna`, text `Tool result: approval_denied. The edit did not
  run.`, and one `niblit_shared_edit` trace with the original arguments plus
  that approval ID, error `approval_denied`. The `ROADMAP.md` heading stayed
  unchanged and the approval row stayed `denied`/unconsumed. The approve branch
  is covered by the retry unit tests and the earlier live single-use approve
  proof; no live write was self-approved. Real Niblit UI proof used
  `niblit-apr-nr8DByOvyIO1cgY7lSjh8YAFAQjCUiaPkSfHoeej-UY` for a pending
  `ROADMAP.md` edit: the card opened by default and showed tool, target, action,
  approval ID, digest, retry guidance, Approve once and Deny; clicking Deny
  recorded `denied`, then the browser sent the retry route (HTTP 200), showed
  `approval_denied`, cleared the old `approval_required` result and left the
  card open. The `ROADMAP.md` heading stayed unchanged and the approval remained
  denied/unconsumed. `npx tsc --noEmit`, 5 focused UI tests and `npm run build`
  passed after the UI fixes. The approve button was visible but not clicked in
  this live check.
- Live Approve once UI proof (2026-12-23 follow-up, real Niblit UI at
  `http://127.0.0.1:5173/chat`, model `codex/gpt-5.6-luna`): a disposable
  shared-workspace file `docs/ui-approve-once-live-20261223.md` started at
  SHA-256 `6e8f634afc73375e2316b6dc5d9ff6f820298f2dcdb7881148b8077cd8c913e1`
  with `before-ui-approve-20261223`. Codex called `niblit_shared_edit` and the
  real UI displayed the pending card with Approve once and Deny for approval
  `niblit-apr-iZTYGk8aWXyB2wP7XSNQx2OvQR5fGDTt8PMF8nZqdkg`; the file was still
  unchanged before the click. Clicking Approve once in the UI posted
  `POST /api/operator/approvals/<id>/decision` (HTTP 200) and automatically
  posted `POST /api/operator/approvals/<id>/retry` (HTTP 200). The UI showed
  `Decision recorded; Retry Codex finished`, a `niblit_shared_edit` trace with
  `Success` carrying the approval ID, and Codex's final reply `Success:
  replaced before-ui-approve-20261223 with after-ui-approve-20261223.` The
  disposable file changed to `after-ui-approve-20261223` (SHA-256
  `1a98d5043ba145114814cbaeb8cff14157ba19d4f92b8cd25a9bc364e66af30a`); the
  approval row is `consumed`, approved by `human.local_operator`; `external_audit`
  recorded `niblit_shared_edit` allowed/success for `chatgpt.user`. The
  disposable file and its backup were removed afterwards; `ROADMAP.md` stayed
  at SHA-256 `ff707c607c529fdb329184fdd4586e6674dc768a880dd5f74ac3019148ab00eb`.

## Cold-start first-call fix (2026-12-23)

- Problem: after a Core restart, the first Codex `niblit_shared_edit` call
  could hit the 60 s external tool timeout while the governed loop was still
  building and return `capability_timeout`, even though the handler then stored
  a pending approval.
- Fix: startup external warm-up is on by default again
  (`NIBLIT_EXTERNAL_WARMUP=0` opts out), `CapabilityFacade` single-flights the
  build, and `/v1/external/invoke` waits for an in-flight warm-up before starting
  the per-tool execution timeout (`NIBLIT_EXTERNAL_WARMUP_WAIT_SECONDS`,
  default 150 s). Expiry returns HTTP 503 `capability_warming_up`, not 504
  `capability_timeout`. `warmup.state` now reports `running` while building.
- Tests: `tests/test_external_integration_r27.py` covers single-flight warm-up,
  default-on/opt-out server import, and a first `niblit_shared_edit` call whose
  tool timeout is shorter than the in-flight warm-up; it returns the pending
  approval rather than timing out. Focused external integration, limits and
  metrics suites passed.
- Live proof: Core PID 26208 restarted; warm-up was `running` when the Codex
  chat call started and `ready` at 117,802.5 ms (core 21,683.3 ms, governed
  loop 84,010.8 ms, reconciled 12,108.4 ms, 65 tools). The first
  `niblit_shared_edit` call returned HTTP 200 in 106.7 s with pending approval
  `niblit-apr-7EhTNUtJGhaSU3OrpPMc-U0bNjLm-6mdTY97SFInx9o` for `ROADMAP.md`;
  external audit recorded 38 ms `allowed`/`approval_required`. The roadmap
  SHA-256 stayed `ff707c607c529fdb...`; the approval was denied with HTTP 200
  (`executed=false`). Proof: `D:/NiblitAIOS/r27-evidence/latency/cold-start-first-codex-call-20261223-225340.json`.
- No port, `qwen3-4b`, Gordon `qwen3-8b`, or `~/.codex/config.toml` change.

## Limits and follow-ups

- Codex local shell remains blocked by the read-only sandbox. Source access is
  now through the governed bounded read tool above: registered repository ids
  only, relative paths, text/code extensions, secret/auth/.env/.git/dependency
  refusals, 400000-byte file cap and 4000-char request cap; large files require
  bounded line ranges (max 2000 lines). `niblit_list_repositories` remains
  denied (`role_not_permitted`) for `niblit.external_agent`. Repository
  discovery is through `niblit_search_repository` (file list when `query` is
  omitted, bounded path/content search when supplied), then detailed reads go
  through `niblit_read_repository_file`; both apply the same secret and size
  limits.
- Automatic retry needs saved context: if context is missing/expired, the
  approval has already been consumed, or the approval is expired/tool-mismatched,
  the retry route refuses with a structured error and the user must ask Codex to
  retry manually. Context is bounded (12000 argument chars, 18000 prompt chars,
  3600s TTL, 128 records) and pending approvals created before this change have
  no saved context.
- Live proof covered the deny branch end to end; the approve branch was
  verified by unit tests (same tool/arguments plus approval ID) and by the
  earlier live approve/consume flow, not by a self-approved live write in this
  follow-up.
- `qwen3-4b` remains the Cloud default; the persisted harness selection is a
  separate picker and can change if another client selects a harness.
- Remaining documented gap from the Codex review: separate chat/harness
  selection surfaces. It is a follow-up, not hidden behavior.

## Harness parity slice (2026-12-23)

### Before
- `chatgpt.user` had 30 read-only MCP tools. Workspace edits were the only
  approval-gated write; memory writes, market desk reads, task/run status and
  the shared-list alias were absent.
- Only `codex/gpt-5.6-luna` appeared in `/api/models`. Antigravity and Freebuff
  had no harness adapters, identities or model entries.

### Wanted
- Governed operator scope for `chatgpt.user`: repository read/search/list,
  workspace read/list/edit, memory read/write, collab post/read, market desk
  read, runs and task status read; `niblit_list_repositories` stays denied.
- One change per approval, exact arguments, single use, audit with principal
  and approval ID.
- Antigravity and Freebuff harnesses in Codex shape, with `/api/models`
  entries, identities and the same 36-tool profile; absent/unconnected tools
  refuse clearly, never hang.
- No port changes, no change to `qwen3-4b` default, Gordon `qwen3-8b` or
  `~/.codex/config.toml`; port 8794 remains the Freebuff MCP port.

### Method
- `external_principals.json`: `chatgpt.user`, `antigravity.user`,
  `freebuff.user` use role `niblit.engineering_operator`, seven workspaces,
  scopes read/tasks.write/engineering/research.write/collab.
- `external_exposure.json`: 71 tools; `niblit_list_repositories` denied for
  these principals. `mcp_client_profiles.v1.json`: three 36-tool profiles.
- New governed tools: `niblit_shared_list`, `niblit_memory_remember`
  (approval-gated; `modules/memory_write.py`), `niblit_market_desk_read`,
  `niblit_list_tasks`, `niblit_list_runs`.
- `modules/antigravity_harness.py` and `modules/freebuff_harness.py` follow the
  Codex adapter shape: resolve CLI at call time, workspace
  `D:/NiblitAIOS/workspace`, no config edits, no auth reads, no shell takeover.
- Gateway fix: `niblit_shared_edit` sends `workspace_id="chat"` top-level, not
  inside arguments. Codex harness runs save retry context for pending approvals.
### Proof (live)
- `/api/models`: `codex/gpt-5.6-luna` available; eight `antigravity/<model>`
  entries with `harness_backed: true`, identity `antigravity.user`,
  `availability: cli_ready_mcp_unavailable`; Freebuff exposes no models while
  not runnable.
- Providers: Codex available (CLI `0.180.0-alpha.5`, logged in); Antigravity
  `available=true`, `runnable=false`, reason `antigravity_mcp_unavailable`;
  Freebuff `available=false`, `runnable=false`, reason
  `freebuff_cli_not_installed`, `desktop_running=true`, `cli_found=false`.
- `/api/harnesses`: Codex `available`; Antigravity `antigravity_mcp_unavailable`;
  Freebuff `freebuff_cli_not_installed`.
- Codex approval write: `POST /api/harnesses/codex/run` returned pending approval
  `niblit-apr-YKzidxqntAbRVLzvrM7m6xF0agM9TkMbPekc6q8lGzg` for
  `niblit_shared_edit` on `docs/shared-edit-live-proof.md` in 25.4s.
  `POST /api/operator/approvals/{id}/decision` (`approve_once`) returned 200.
  `POST /api/operator/approvals/{id}/retry` returned 200 in 19.9s. The file now
  has `status: after harness parity 2026-12-23`; the approval row is `consumed`
  by `human.local_operator`; `external_audit` rows 1016 (`approval_required`)
  and 1017 (`allowed`/`success`) carry principal `chatgpt.user`, role
  `niblit.engineering_operator`, and that approval ID.
- Codex memory write: `niblit_memory_remember` returned pending approval
  `niblit-apr--SUuL18r-n52oQlFxG-1jlOLzrhryAEM3PiLLgVoC70` in 27.6s; denied,
  so no memory was written.
- Antigravity run refused in 0.01s with HTTP 503 `antigravity_mcp_unavailable`:
  `agy` has no cached niblit MCP schemas; open `agy`, run `/mcp` and
  authenticate/connect niblit. No config edits.
- Freebuff run refused in 0.23s with HTTP 503 `freebuff_cli_not_installed`:
  Desktop is open, no official CLI on PATH or `%APPDATA%
pm`. Desktop alone
  has no documented Core-driven headless path.
- 111 focused tests passed across `test_codex_harness.py`,
  `test_external_integration_r27.py`, `test_harness_parity.py`,
  `test_agent_harness.py`, `test_model_list_contract.py`,
  `test_codex_approval_retry.py` and `test_memory_write.py`.
- Restarts: Core/runtime gateways via normal runtime script; VPS-primary
  chatgpt gateway 8802 restarted by its watchdog after stopping the old PID.
  Ports 8801/8794/8802 unchanged.

### Limits and open items
- Antigravity live run needs interactive `agy` `/mcp` connection.
- Freebuff live run needs an official CLI with a documented headless mode.
- No live tool call through Antigravity or Freebuff; identities and 36-tool
  profiles are configured and covered by tests.
- Dedicated gateway identity routing for `antigravity.user`/`freebuff.user` is
  configured but not live-proven; 8794 remains the Freebuff MCP port and
  Antigravity's MCP URL points at the shared funnel.

