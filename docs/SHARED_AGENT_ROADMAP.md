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

## Standing rules

1. One governed executor, one approval store, one safety spine in Core/L8, one
   memory API, one shared API schema, one prompt assembler. Do not add a second
   tool executor, approval store, workspace or message authority.
2. Read-only MCP identities stay read-only. Writes and commands go through the
   governed executor with Riyaad's approval per command.
3. No fixed machine paths in code. Nothing heavy on boot.
4. Credentials stay in files. Never inline secrets in config, logs or chat.
5. Local model ceiling: 4B for chat, 8B for hard questions.
