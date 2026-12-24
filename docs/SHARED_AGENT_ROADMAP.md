# Niblit Shared Agent Roadmap

This is the one roadmap document for every Niblit agent harness and every
collaboration client: local GGUF models (llama.cpp / Ollama), Freebuff,
Antigravity, Codex/OpenAI, Claude Code, and external clients that reach Niblit
through the Niblit MCP gateway and the `agent-collab` room.

**Where it lives:** `ROADMAP.md` in the shared workspace root
(`NIBLIT_WORKSPACE_ROOT`, default `D:\NiblitAIOS\workspace`, workspace id
`chat`, root id `niblit-workspace`). The template source is
`docs/SHARED_AGENT_ROADMAP.md` in `repositories/Niblit`; Core copies it into
the shared workspace only when `ROADMAP.md` is absent, so an edited roadmap is
never overwritten.

**How to use it:** read it before planning work; update the status lines when
work lands; reference the roadmap path in collab room messages and commits.

## One architecture, no second authorities

| Concern | One authority |
| --- | --- |
| Tool executor | `modules.core_tool_runtime.LlmToolLoop` (governed loop) |
| Approval store | `modules.approval_authority` (one-time approvals, role `niblit.operator`) |
| Policy | `contracts/governance/layer8-policy.v1.json` + `modules.policy_decision_point` |
| Memory API | `modules.memory_api.MemoryStoreAPI` + memory lab gateway, provenance required |
| Prompt assembler | `modules.chat_prompt.build_chat_prompt` |
| Workspace | shared root `niblit-workspace`, workspace id `chat` |
| Roadmap | this document, copied to `<shared root>/ROADMAP.md` |
| Collaboration room | `agent-collab`, scope `niblit.collab`, Core-owned |
| Harness registry | `config/agent_harnesses.v1.json` (`niblit.agent-harness/1`) |

## Current phase status (updated 2026-12-21)

### Phase 1 - harness registry + local harness end to end (in progress)

- [x] One harness registry contract `niblit.agent-harness/1` with selectable
      harnesses: `local`, `freebuff`, `antigravity`, `codex`, `claude-code`.
      Credentials are file paths only, never inline secrets.
- [x] Shared workspace, roadmap and memory-scope definition
      (`niblit.shared-workspace/1`, `modules/shared_workspace.py`).
- [x] Core routes: `GET /api/harnesses`, `GET /api/harnesses/selection`,
      `POST /api/harnesses/select`, `POST /api/harnesses/run`,
      `POST /api/harnesses/{harness_id}/run`.
- [x] Local GGUF models run through the one governed loop with the shared agent
      tool surface (`workspace_list`, `workspace_search`, `workspace_read`,
      `workspace_inspect_python`, `workspace_write`, `workspace_edit`,
      `run_tests`, `memory_map`, `memory_remember`,
      `mcp_desktop_run_bounded_command`), one approval store and the one prompt
      assembler.
- [x] Live proof recorded in `docs/AGENT_HARNESS_ARCHITECTURE.md`
      (select harness, governed tool use, approval, memory read, shared
      workspace read/write). Proven 2026-12-21 with local GGUF
      `qwen2.5-coder-3b` on a second Core instance.

### Phase 2 - external harnesses over the Niblit MCP gateway (proven 2026-12-21)

Detail and audit rows: `docs/AGENT_HARNESS_PHASE2.md`.

- [x] Freebuff: stdio discovery (24 tools) and governed reads of the shared
      roadmap and shared memory ledger proven; collab refused with exact gap
      (`niblit.collab` scope, collab tools in profile and app manifest).
- [x] Codex/OpenAI: entry resolves (`win-vi96ovqi4i6` :10000/mcp), 28 tools
      including 6 collab tools, collab message posted as `chatgpt.user`, shared
      roadmap path added in `~/.codex/AGENTS.md`.
- [x] Antigravity: Niblit MCP entry added to `~/.gemini/config/mcp_config.json`,
      `agy mcp list` shows it, 29 tools incl. collab, collab message posted as
      `gemini.collaborator`, task proposal stopped at operator approval.
- [x] Claude Code: Niblit entry added to `~/.claude.json` (local gateway 8811,
      profile `claude-svc-01`), 23 tools, shared roadmap and memory reads
      proven; collab refused (no `niblit.collab` scope / collab tools).
- [x] Shared read-only MCP tools `niblit_shared_read` (governed `workspace_read`)
      and `niblit_memory_map` (governed `memory_map`) exposed to the named
      harness profiles; shared roadmap and Phase 1 memory record read by
      non-local harnesses.
- [x] Collab room messages reference the shared roadmap and workspace paths.
- [ ] Riyaad: restart apps, sign in/consent, approve collab scope grants and
      external task approval UX (see `AGENT_HARNESS_PHASE2.md`).

### Phase 3 - collab/shared grants, stream audit, UI picker and playbook (done 2026-12-21)

Detail and audit rows: `docs/AGENT_HARNESS_PHASE3.md`.

- [x] Claude Code `claude-svc-01` and Freebuff `freebuff.agent`: added
      `niblit.collab` scope and the six `niblit_collab_*` tools (profiles now
      29 and 30 tools). Claude local gateway 8811 and mcp_gateway 8794
      restarted; Core not restarted; Buffy 8806/Gordon 8807 untouched.
- [x] Layer 8 policy: explicit `workspace.read` allow action and overrides
      `workspace_read` -> `workspace.read`, `memory_map` -> `memory.search`.
- [x] `/chat/stream` audit fail-closed: trace/audit writes before reply
      frames; trace-writer failure ends the stream with no reply tokens
      (`chat_audit_unavailable`); 3 tests added, 7 passed.
- [x] UI: `/harnesses` picker (list, selected state, model pick, Select) and
      `/playbook` page (Buffy, Codex/ChatGPT, Gemini, Claude Code, Gordon CLI)
      in `repositories/niblit-ui`; typecheck and build pass; screenshots in
      workspace `artifacts/niblit-harness-*.png` (proven against proof Core on
      8812 because production Core still serves pre-Phase-1 routes).
- [x] Live proof: Claude Code (`claude-svc-01`) and Freebuff
      (`freebuff.agent`) each posted a collab message (seq 28, seq 29), read
      `ROADMAP.md` and queried the Phase 1 memory record; `external_audit`
      rows 616-621 allowed/success; Core audit events allow/success.
- [ ] Riyaad: restart Core for production `/api/harnesses`; approve
      `niblit_shared_read` + `niblit_memory_map` in the Freebuff app manifest
      (`~/.freebuff/mcp.json` is app-managed hashed state) and restart/sign in;
      restart Claude Code/Codex/Antigravity and consent as needed; install and
      sign in Gordon CLI (not installed); external task approval UX remains.

### Phase 4 - room loop, runtime health and shared write design (2026-12-21)

- [x] Room ping state machine and relay worker implemented: pending -> leased ->
      acked | dlq, duplicate open-ping collapse, lease owner check, bounded
      retry and idle relay worker. Verified: 46 tests pass in
      `tests/test_agent_collab_step_a.py`, `tests/test_agent_collab_room.py`
      and `tests/test_agent_relay_worker.py` after adding `unity.agent` to the
      named-principal test roster and docs.
- [x] Runtime health verified through `scripts/niblit-runtime.ps1 status`:
      15 declared services show verified identity and healthy endpoints,
      including Cloud 8791, `local_model_mcp` 8797 and MCS 8798. The earlier
      Cloud PID mismatch is closed.
- [ ] Open: public Claude gateway 8812 is healthy but not in `startup_order`;
      public Gordon gateway 8813 is not listening; no managed-service block for
      8813 exists yet.
- [ ] Open: shared workspace write for external agents. Design only:
      `docs/architecture/AGENT_SHARED_WRITE_PROPOSAL.md`. It proposes one
      approval-gated `niblit_shared_edit` first, bound to exact path and exact
      edit strings, through the existing governed executor and approval store.
      Riyaad must decide scope, allowed files, limits and TTL.
- [ ] Open: agent session attribution is stored in room messages, but Claude
      Code and claude.ai still share `claude-svc-01`. A separate principal or
      explicit session label needs Riyaad's decision because it affects sign-in.

### Phase 5 - Codex CLI harness and external approval decision (done 2026-12-23)

Detail: `docs/CODEX_HARNESS.md`.

- [x] Codex harness runs from Core through official `codex exec` with
      `gpt-5.6-luna`, `--ignore-user-config`, read-only sandbox,
      `stdin=DEVNULL`, CLI-only `niblit_mcp` config and bounded timeout/output.
- [x] Honest model discovery: `codex/gpt-5.6-luna` appears in Core model lists
      and `/api/models/providers` as `external_subscription_harness`
      (`raw_model_api=false`); Cloud `/v1/models` stays local GGUF only; default
      `qwen3-4b` unchanged.
- [x] External approval gap closed with
      `POST /api/operator/approvals/{approval_id}/decision` records the human
      decision only, using the existing single-use approval authority; it never
      executes the tool. Codex retries the same MCP call with the approval ID.
- [x] Live proof: Codex chat `source=codex_cli`; `niblit_shared_read`,
      `niblit_memory_map` and one `niblit_collab_post_message` as
      `chatgpt.user` (seq 228, audit rows 895-897); pending `niblit_shared_edit`
      approved once, retried with approval ID, edit applied with backup, approval
      consumed; second decision refused `approval_already_decided`.
- [x] UI: Codex provider group in chat model picker, external approval card and
      decision route, harness model picker; `tsc --noEmit` and `npm run build`
      passed.
- [x] Automatic "Retry Codex" action after approve or deny (Phase 7,
      2026-12-23).
- [ ] Open: Core cold-start warm-up before first external write.

### Phase 6 - governed repository file-read for Codex (done 2026-12-23)

Detail: `docs/CODEX_HARNESS.md`.

- [x] Added `modules/repository_read.py` (`niblit.repository-read/1`): registered
      repository ids only (`niblit-core`, `niblit-cloud`, `niblit-ui`), relative
      paths only, traversal/absolute/secret/auth/.env/.git/dependency refusals,
      text/code extensions only, `400000`-byte file cap, `4000`-char request cap,
      optional 2000-line range, SHA-256 metadata and structured refusals.
- [x] Published as first-party MCP tool `read_repository_file` and gateway tool
      `niblit_read_repository_file` -> governed read-only
      `mcp_repository_read_repository_file` (`niblit.repository.read_file`,
      scope `niblit.read`, no approval); only `chatgpt.user` profile gains it
      (29 -> 30 tools); Codex guidance names it.
- [x] Live proof through Codex on the public route: read `niblit-core`
      `modules/repository_read.py` with `ok=true`, `read_only=true`,
      `audit_recorded=true` (`external_audit` row 951 allowed/success), bounded
      lines 80-102 with `max_chars=1200`, matching SHA-256 `0ec038977cd4...`;
      `niblit_list_repositories` remained denied (`role_not_permitted`, row 950).
- [ ] Open: repository search/glob or line-index tool for discovering paths and
      navigating large files; `niblit_list_repositories` remains denied for
      `chatgpt.user`.

### Phase 7 - automatic Retry Codex after approval or denial (done 2026-12-23)

Detail: `docs/CODEX_HARNESS.md`.

- [x] New `modules/codex_approval_retry.py` saves bounded retry context keyed by
      approval ID and builds/runs one Codex turn through the existing harness
      and Niblit MCP gateway with the same tool and exact arguments plus
      `approval_id`.
- [x] Core adds `POST /api/operator/approvals/{approval_id}/retry` (trusted
      origin + `niblit.operator`) for approved and denied decisions; refuses
      pending, consumed, expired, missing-context and tool-mismatch IDs. UI
      calls it automatically after approve or deny and shows retrying, finished
      or failed state with retry tool traces.
- [x] Tests: `tests/test_codex_approval_retry.py` and related Codex/approval
      suites 38 passed; UI typecheck, `agenticChat` tests (5) and build passed.
- [x] Live proof: pending `niblit_shared_edit` denied through Core, automatic
      retry returned HTTP 200 in 29.5s with the same arguments plus approval ID
      and `approval_denied`; `ROADMAP.md` unchanged, approval stayed
      `denied`/unconsumed. Real UI then showed the approval card open by default,
      with action details, retry guidance and approve/deny buttons. Clicking
      Deny sent the retry request (HTTP 200); the open card showed
      `approval_denied` without the stale approval error; `ROADMAP.md` stayed
      unchanged. UI typecheck, 5 tests and build passed after the fix.
- [ ] Open: live self-approved write was not performed; approve branch remains
      covered by unit tests and the earlier live single-use consume proof.

### Phase 8 - harness parity for Codex, Antigravity and Freebuff (done 2026-12-23)

Detail: `docs/CODEX_HARNESS.md` ("Harness parity slice").

- [x] Raised `chatgpt.user` to a 36-tool governed operator scope; exposure 71
      tools; profiles `chatgpt.user`, `antigravity.user`, `freebuff.user` at 36
      tools each; `niblit_list_repositories` stays denied.
- [x] Approval-gated memory write and shared edit remain single-use, bound to
      exact arguments, with principal and approval ID in audit.
- [x] Added `antigravity` and `freebuff` harness entries/adapters in Codex shape,
      `/api/models` entries with identity, workspace `D:/NiblitAIOS/workspace`,
      no config edits, no auth reads, no shell takeover.
- [x] Live: Codex shared-edit approval
      `niblit-apr-YKzidxqntAbRVLzvrM7m6xF0agM9TkMbPekc6q8lGzg` approved once and
      retried; file changed to `status: after harness parity 2026-12-23`;
      approval consumed; `external_audit` rows 1016/1017 carry `chatgpt.user`
      and the approval ID. Codex memory write requested a pending approval,
      then denied.
- [x] Live refusals: Antigravity HTTP 503 `antigravity_mcp_unavailable` in
      0.01s; Freebuff HTTP 503 `freebuff_cli_not_installed` in 0.23s. 111
      focused tests passed.
- [ ] Open: connect Antigravity `agy` `/mcp` interactively; install an official
      Freebuff CLI headless path; dedicated gateway identity routing for the two
      new identities is configured but not live-proven.

## Standing rules

1. One governed executor, one approval store, one safety spine in Core/L8, one
   memory API, one shared API schema, one prompt assembler. Do not add a second
   tool executor, approval store, workspace or message authority.
2. Read-only MCP identities stay read-only. Writes and commands go through the
   governed executor with Riyaad's approval per command.
3. No fixed machine paths in code. Nothing heavy on boot.
4. Credentials stay in files. Never inline secrets in config, logs or chat.
5. Local model ceiling: 4B for chat, 8B for hard questions.
