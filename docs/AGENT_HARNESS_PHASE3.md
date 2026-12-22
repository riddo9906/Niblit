# Agent Harness Phase 3 - Collab/Shared Grants, Stream Audit, UI Picker and Playbook

Date: 2026-12-21. Scope: collab + shared tools for Freebuff and Claude Code,
`/chat/stream` audit fail-closed fix, UI harness picker and playbook page, live
proof, docs. Not committed, not pushed. Core was not restarted.

## Before

| Area | Before state on this PC |
| --- | --- |
| Claude Code (`claude-svc-01`) | Profile had 23 tools (shared read + memory map, no collab tools); `config/external_principals.json` had no `niblit.collab` scope. Gateway 8811 had been proven in Phase 2 with the old tool list. |
| Freebuff (`freebuff.agent`) | Profile had 24 tools; real `config/external_principals.json` did **not** have `niblit.collab` for `freebuff.agent` (despite the decision note saying it might). Freebuff app manifest (`~/.freebuff/mcp.json`) had 26 allowed tools including the six collab tools but not `niblit_shared_read` / `niblit_memory_map`. |
| Layer 8 policy | `contracts/governance/layer8-policy.v1.json` had no explicit `workspace.read` allow action and no action overrides mapping `workspace_read` to `workspace.read` or `memory_map` to `memory.search`. |
| `/chat/stream` | `modules/chat_stream.py` could stream reply tokens before the trace/audit write, and `server.py:_write_trace` could swallow a trace-writer failure. A streamed reply could leave without an audit row. `/chat` already failed closed. |
| UI | No harness picker or playbook page or nav entries. Production Core PID 23528 (port 8801) is still running code from before Phase 1, so `/api/harnesses` returns 404 there. |
| Gordon CLI | Not installed on this PC (do not install or invent it). |

## Wanted

1. Every harness and external collaborator has the collab room and shared tools:
   - six `niblit_collab_*` tools in `claude-svc-01` and `freebuff.agent` profiles;
   - `niblit.collab` scope on both principals;
   - exact Freebuff app manifest change stated (or applied if editable);
   - exposure/gateway/L8 bindings as needed;
   - restart only gateways that load changed profiles (8794, 8811; 8806 untouched).
2. `/chat/stream` fails closed: a trace-writer failure ends the stream, sends an
   error/done frame, and writes no reply tokens; a test proves it.
3. UI harness picker (list, selected state, pick) and playbook page for Buffy,
   Codex/ChatGPT, Gemini, Claude Code and Gordon CLI, with screenshot proof.
4. Live proof for Freebuff and Claude Code: one collab message each, shared
   roadmap read and memory read by each, with audit rows.
5. Docs: before, wanted, method, proof. No Core restart, no commit, no push.

## Method

### Scope and profile config

- `config/external_principals.json`: added `niblit.collab` to `claude-svc-01`
  and `freebuff.agent` (verified the real file; neither had it). Both keep
  their existing roles and scopes.
- `config/mcp_client_profiles.v1.json`: added the six collab tools
  (`niblit_collab_list_rooms`, `niblit_collab_read_messages`,
  `niblit_collab_wait_messages`, `niblit_collab_post_message`,
  `niblit_collab_join_room`, `niblit_collab_leave_room`) to `claude-svc-01`
  (23 -> 29 tools) and `freebuff.agent` (24 -> 30 tools). Both already had
  `niblit_shared_read` and `niblit_memory_map`.
- `config/external_exposure.json` and the gateway server already exposed the
  six collab tools and both shared tools from Phase 2; no new exposure entry
  was needed.
- `contracts/governance/layer8-policy.v1.json`: added allow action
  `workspace.read` (scope `niblit.read`, ttl 30) and action overrides
  `workspace_read` -> `workspace.read`, `memory_map` -> `memory.search`.
- `tests/test_agent_collab_room.py`: `NAMED` now includes `freebuff.agent` and
  `claude-svc-01`; read-only/excluded profile lists updated.

### Freebuff app manifest (outside the repo, app-managed)

`C:\Users\Riyaad\.freebuff\mcp.json` is app-managed hashed state (`generation:
10`, `launchHash`, `manifestHash`, `approvedManifest` + `allowedTools`). It is
not safe to hand-edit and the hash algorithm is not documented. The `niblit
mcp` entry (key `39e1ca0fade16cc620f966c3b21c0511`) already contains the six
collab tools in `allowedTools` and `approvedManifest`.

Exact change Riyaad must approve in Freebuff:
- In Freebuff's MCP server tools/approval UI for the `niblit` server, add and
  approve `niblit_shared_read` and `niblit_memory_map`.
- That writes them into `allowedTools` and into `approvedManifest` (name,
  description, inputSchema, annotations) for key
  `39e1ca0fade16cc620f966c3b21c0511`, plus new hashes. Tool descriptions and
  schemas are the gateway's: `niblit_shared_read` (`path`, optional
  `max_chars`) and `niblit_memory_map` (`query`, optional `limit`).
- Do not edit the JSON by hand; let the app regenerate its hashes.

### Gateway restarts (Core not restarted)

- Claude local gateway on `127.0.0.1:8811`: old PID 13580 stopped, restarted
  from `D:\NiblitAIOS\tmp\harness-phase2\start_claude_gateway.ps1` (new PID
  21808); `/healthz` reports `status ok`, issuer `http://127.0.0.1:8811`,
  subject `claude-svc-01`, 29 tools.
- `mcp_gateway` on 8794 restarted via `scripts/niblit-runtime.ps1 restart
  mcp_gateway`; `/healthz` ok (`chatgpt.user`).
- 8795 (Gemini edge) profile unchanged; already running 29 tools and healthy.
- 8806 Buffy and 8807 Gordon profiles were not touched; not restarted.
- Core PID 23528 on 8801 was not restarted. It still serves pre-Phase-1 code,
  so `/api/harnesses` returns 404 on production until Riyaad restarts Core.
  Core reads the exposure file and policy per call; live direct Core invokes
  of `niblit_shared_read` and `niblit_memory_map` after the L8 edit both
  returned HTTP 200 `ok`, `success`, `audit_recorded: true`.

### `/chat/stream` fail-closed

- `modules/chat_stream.py`: added `StreamAuditUnavailable`. When
  `trace_writer` is present, reply tokens are buffered/deferred; the trace and
  audit write runs before any reply token or done frame. If the writer fails,
  the stream ends with error `chat_audit_unavailable` and a `done` frame with
  `error: true`; no reply tokens are sent. Live streaming without
  `trace_writer` is unchanged.
- `server.py:_write_trace`: runs `_record_chat_audit(turn)` then
  `TraceWriter().write(turn)` inside `try/except`; logs "Chat stream audit
  unavailable: %s" and raises `RuntimeError('chat_audit_unavailable')`.
  `_record_chat_memory_turn` runs only after success.
- `tests/test_chat_stream_route_trace.py`: added
  `test_trace_writer_failure_fails_closed_and_sends_no_reply`,
  `test_streaming_trace_writer_failure_holds_back_every_token`,
  `test_stream_endpoint_fails_closed_when_audit_is_unavailable`.
  `python -m pytest -q -p no:warnings tests/test_chat_stream_route_trace.py`
  -> 7 passed.

### UI harness picker and playbook (`repositories/niblit-ui`)

- Added `src/services/harnessApi.ts` (`GET /api/harnesses`,
  `GET /api/harnesses/selection`, `POST /api/harnesses/select`).
- Added `src/pages/HarnessesPage.tsx`: lists harnesses with status, selected
  badge/banner, shared workspace/roadmap/memory/room facts, local model picker
  for the local harness, Select button per harness; refresh button; clear
  error if the Core process does not yet expose `/api/harnesses`.
- Added `src/pages/PlaybookPage.tsx`: shared workspace, roadmap, memory ledger,
  collab room and tools, plus sign-in steps for Buffy, Codex/ChatGPT,
  Gemini/Antigravity, Claude Code and Gordon CLI (noting Gordon CLI is not
  installed and waits on Riyaad).
- Added `src/pages/harnesses.css`; wired lazy routes `/harnesses` and
  `/playbook` in `src/App.tsx` and nav items under Intelligence in
  `src/components/AppShell.tsx`.
- Checks: `node node_modules/typescript/bin/tsc -b` exit 0;
  `node scripts/generate-runtime-config.mjs --check` exit 0;
  `node node_modules/vite/bin/vite.js build` exit 0 (built `dist/` while
  preview on 4173 kept running).
- Live UI proof used the Phase 1 proof Core instance on `127.0.0.1:8812`
  (current repo code, own data dir `D:\NiblitAIOS\tmp\harness-proof-20261221\data`)
  with the browser preference `coreUrl` set to `http://127.0.0.1:8812`.
  The picker loaded harness data and clicking Select on Freebuff Desktop
  posted `/api/harnesses/select` and persisted `{harness: "freebuff", model:
  "provider_managed"}` in the proof data dir. The proof Core was stopped
  after the check; production Core was not touched.
- Screenshot proof (workspace `artifacts/`):
  - `artifacts/niblit-harness-picker-top-proof.png` - picker page with selected
    Freebuff Desktop banner, shared facts and cards.
  - `artifacts/niblit-harness-picker-selected-proof.png` - card list after the
    UI click selected Freebuff Desktop (status message + button state).
  - `artifacts/niblit-harness-playbook-proof.png` - playbook page with shared
    surfaces and the five collaborators.

## Proof (live, 2026-12-21 after profile and gateway changes)

### Claude Code (`claude-svc-01` via local gateway 8811)

- Real OAuth flow (DCR + PKCE + consent + token) against
  `http://127.0.0.1:8811/mcp`: tools/list = **29**, 6 collab tools,
  `niblit_shared_read` and `niblit_memory_map` present.
- `niblit_collab_post_message` to `agent-collab`: `ok=true status=success
  audit=true`; collab row **seq 28**, message id `msg-0abd86896f0046d48c5f`,
  sender `claude-svc-01`, body "Niblit Phase 3 proof (Claude Code identity
  claude-svc-01): collab room, shared roadmap and shared memory ledger work
  after scope grant."
- `niblit_shared_read` `{"path":"ROADMAP.md","max_chars":100}`: `ok=true
  status=success audit=true`; `path=ROADMAP.md`, `size=5407`,
  `returned_chars=200` (Core returns at least the requested window).
- `niblit_memory_map` `{"query":"harness-proof-note","limit":1}`: `ok=true
  status=success audit=true`; result id
  `a00354f9-3f86-5d34-9dcb-8a9a5e35f7e6`, citation
  `task_summary://ddfa9e49b8fc4bb5bcbe47e5538cab36-summary#offset=0` (Phase 1
  record written by local GGUF harness).

### Freebuff (`freebuff.agent` via stdio server `niblit-freebuff-stdio.py`)

- Probe with a fresh minted `freebuff.agent` token (issuer
  `https://mentor-pensions-assumption-java.trycloudflare.com`), profile
  `freebuff.agent`: initialize ok, tools/list = **30**, 6 collab tools,
  `niblit_shared_read` and `niblit_memory_map` present.
- Calls executed through stdio:
  - `niblit_shared_read` `ROADMAP.md` -> `external_audit` row 620 allowed /
    success.
  - `niblit_memory_map` "harness-proof-note" -> row 621 allowed / success.
  - `niblit_collab_post_message` -> row 619 allowed / success; collab row
    **seq 29**, message id `msg-426dd937b3ff45c0840d`, sender `freebuff.agent`,
    body "Niblit Phase 3 proof (Freebuff identity freebuff.agent): collab
    room, shared roadmap and shared memory ledger work after scope grant."
  (The stdout probe printed empty content fields for the three calls due to
  response framing in the helper; the DB rows and collab message confirm the
  calls succeeded.)

### Audit rows

`D:\NiblitAIOS\r21-data\external_integration.sqlite3`, table `external_audit`:

| id | principal_id | capability_id | tool_name | authorization_outcome | execution_outcome |
| --- | --- | --- | --- | --- | --- |
| 616 | claude-svc-01 | niblit.collab.messages.post | niblit_collab_post_message | allowed | success |
| 617 | claude-svc-01 | niblit.shared.read | niblit_shared_read | allowed | success |
| 618 | claude-svc-01 | niblit.memory.map | niblit_memory_map | allowed | success |
| 619 | freebuff.agent | niblit.collab.messages.post | niblit_collab_post_message | allowed | success |
| 620 | freebuff.agent | niblit.shared.read | niblit_shared_read | allowed | success |
| 621 | freebuff.agent | niblit.memory.map | niblit_memory_map | allowed | success |

All rows have `workspace_id=chat` and `reason_code=NULL`.

`D:\NiblitAIOS\r21-data\capability_registry.db`, table `audit_events` (latest
rows): `external.invoke success` for `freebuff:niblit.memory.map`,
`freebuff:niblit.shared.read`, `freebuff:niblit.collab.messages.post`,
`claude:niblit.memory.map`, `claude:niblit.shared.read`,
`claude:niblit.collab.messages.post`; `core.policy.decision allow` for
`workspace.read`, `memory.search`, `collab.post_message`; `collab.message.posted
ok` for `freebuff.agent`.

`D:\NiblitAIOS\r21-data\agent_collab_room.sqlite3`, table `collab_messages`:
seq 28 sender `claude-svc-01`, seq 29 sender `freebuff.agent` (seq 26
`buffy.agent`, seq 27 `gemini.collaborator` remain earlier history).

### Other tests

- `tests/test_agent_collab_room.py`,
  `tests/test_mcp_profile_workspace_settings.py`,
  `tests/test_external_tool_surface_r27.py`,
  `tests/test_mcp_gateway_hardening.py` passed (52) after profile edits.
- `tests/test_agent_harness.py`,
  `tests/test_layer8_dispatch_integration.py`,
  `tests/test_policy_decision_point.py`,
  `tests/test_agent_collab_room.py` passed (434) after L8 edits.
- Chat suite: 76 passed, 1 pre-existing failure unrelated to the audit change:
  `tests/test_chat_work_cycle.py::test_stream_turn_carries_work_cycle_in_done_frame_and_trace`
  expects `"work_cycle"` in the SSE text, but `server.py:_chat_sync` has an
  early regex for `^(...research\s+)` that routes "Research stream
  durability" to `_niblit_assistant_chat` (real model reply) before
  `_chat_work_turn`; that branch exists in the dirty tree before this change.
  Left untouched and reported.
- UI build/typecheck above; `tools/list` counts checked live:
  `claude-svc-01` 29, `freebuff.agent` 30.

## Needs Riyaad

1. **Restart Core** (PID 23528) when convenient so production serves the
   existing Phase 1 harness routes (`/api/harnesses`, selection/select/run).
   Until then the UI picker shows "Harness API unavailable ... restart Core"
   against production Core; the playbook page works without Core.
2. **Freebuff app**: approve/add `niblit_shared_read` and `niblit_memory_map`
   to the `niblit` server in the Freebuff MCP tools UI (see exact manifest
   change above), then restart Freebuff and sign in/consent. The six collab
   tools are already in the manifest; they become usable in the app after
   restart/approval. The Freebuff desktop app itself was not restarted.
3. **Claude Code**: restart Claude Code and consent to `niblit` at
   `http://127.0.0.1:8811/mcp`; confirm `/mcp` lists 29 tools. Local gateway
   8811 is running under the Phase 2 helper script (not a managed runtime
   service); decide whether to add it to runtime config and fix/retire the
   public 443 Claude route (port 8806 is Buffy).
4. **Codex/Antigravity**: restart and re-consent only if prompted; their
   configs and tools were proven in Phase 2 and unchanged.
5. **Gordon CLI**: install it on this PC and sign in to
   `https://niblit.tail9bfde8.ts.net:10007/mcp` (gateway is up; CLI not
   installed).
6. **UI**: reload/rebuild the running Niblit UI if it serves a packaged build
   (the repo `dist/` was rebuilt here; preview on 4173 served it).
7. **External approvals**: task proposals from external harnesses still stop at
   `approval_required`; approving/running them needs the signed operator flow
   or UI.

## Left

- Production Core restart for the UI harness routes (per instruction, not done
  here).
- Freebuff app manifest approval of the two shared tools and app sign-in.
- Claude Code / Codex / Antigravity app restarts and consents as above.
- Gordon CLI install and sign-in; external task approval UX.
