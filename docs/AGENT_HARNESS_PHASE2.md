# Agent Harness Phase 2 - External Harnesses Over the MCP Gateway

Date: 2026-12-21. Scope: Freebuff, Codex/OpenAI, Antigravity, Claude Code and
the shared workspace/roadmap/memory/governed executor proof. Not committed,
not pushed. Core was not restarted.

## Before

| Harness | Before state on this PC |
| --- | --- |
| Freebuff | `~/.freebuff/mcp.json` is app-managed (hashed entries); `niblit mcp` stdio entry had 20 allowed tools (read + tasks). Profile `freebuff.agent` had 22 tools and no collab tools. Scopes: `niblit.read`, `niblit.tasks.write`. No roadmap instruction file. |
| Codex | `~/.codex/config.toml` had `[mcp_servers.niblit_mcp]` enabled with `url = "https://win-vi96ovqi4i6.tail9bfde8.ts.net:10000/mcp"` already (public `chatgpt.user` route, includes `niblit.collab`). No global `~/.codex/AGENTS.md`. Model settings untouched. |
| Antigravity | `~/.gemini/config/mcp_config.json` was empty; `agy mcp list` printed "No MCP servers configured." Old Gemini CLI file `~/.gemini/settings.json` held a dead cloudflare URL (not Antigravity's config). |
| Claude Code | `~/.claude.json` `mcpServers` had only `desktop-commander`. No `~/.claude/CLAUDE.md`. No `claude-svc-01` gateway was running; port 8806 is now Buffy, and the public 443 route does not serve `claude-svc-01`. |
| Shared surfaces | No MCP connector tool could read `<shared root>/ROADMAP.md` or the canonical memory ledger scope (`desktop` / `desktop_operator`). Only `niblit_search_memory` existed (Core recent interaction list). |

## Wanted

1. Freebuff: local MCP config checked, shared roadmap path known, one collab message as its identity or the exact missing scope.
2. Codex: entry resolves, tools list, one collab message or exact refusal.
3. Antigravity and Claude Code: Niblit MCP entry in each config, tool listing proven, collab message or exact refusal.
4. One shared workspace, roadmap, docs and memory proven with a non-local harness, plus one governed executor with approval and audit rows.
5. UI hook only if cheap; not done, left for Phase 3.

## Method

### Config edits (backups first, no secrets)

- Antigravity: backed up `~/.gemini/config/mcp_config.json` to `mcp_config.json.bak-20261221-phase2`; wrote `{"mcpServers":{"niblit":{"serverUrl":"https://win-vi96ovqi4i6.tail9bfde8.ts.net:8443/mcp"}}}`; wrote `~/.gemini/config/AGENTS.md` with the shared workspace, roadmap, docs, memory, collab room and governed executor block.
- Codex: `config.toml` already used the right URL, so it was not edited. Wrote `~/.codex/AGENTS.md` with the same shared block.
- Claude Code: backed up `~/.claude.json` to `~/.claude.json.bak-20261221-phase2`; added `mcpServers.niblit = {"type":"http","url":"http://127.0.0.1:8811/mcp"}` (all other keys kept); wrote `~/.claude/CLAUDE.md` with the shared block.
- Freebuff: `~/.freebuff/mcp.json` is app-managed hashed state and was not hand-edited.

### Shared read-only MCP tools (same Core, no Core restart)

- `config/external_exposure.json`: added two governed read-only tools, roles operator/external agent/engineering operator, scope `niblit.read`, approval none:
  - `niblit_shared_read` -> governed command `workspace_read` (read-only, jailed to the shared workspace root `D:\NiblitAIOS\workspace`).
  - `niblit_memory_map` -> governed command `memory_map` (canonical memory ledger, shared scope `desktop` / `desktop_operator`, citations required).
- `modules/mcp_servers/niblit_gateway_server.py`: added `niblit_shared_read` and `niblit_memory_map` tool wrappers; both call Core `/v1/external/invoke` through `_call`.
- `config/mcp_client_profiles.v1.json`: added both tools to `chatgpt.user` (26 -> 28), `gemini.collaborator` (27 -> 29), `claude-svc-01` (21 -> 23), `freebuff.agent` (22 -> 24).
- No new executor, approval store, workspace or message authority was added. Core reads the exposure file per call and both governed commands already exist in Core's read-only command registry, so Core did not need a restart.

### Service changes

- Restarted MCP gateways so they serve the new tools: `mcp_gateway_gemini` (8795) and `mcp_gateway` (8794) via `scripts/niblit-runtime.ps1 restart`; VPS backends 8802-8805 were restarted by the existing `Watch-Niblit-VPS-MCP-Backends.ps1` watchdog after their PIDs were stopped.
- Started a local Claude Code gateway on `http://127.0.0.1:8811` (`modules.mcp_gateway_app:app`, issuer `http://127.0.0.1:8811`, profile `claude-svc-01`, OAuth on, subject `claude-svc-01`, data dir `D:\NiblitAIOS\data\mcp-claude-local`, logs in `D:\NiblitAIOS\tmp\harness-phase2`).
- The user's Codex, Antigravity, Claude Code and Freebuff apps were not restarted.

### Live proof method

- Real OAuth flow on each gateway: dynamic client registration, PKCE authorize, operator consent code read from the secrets file, token exchange. Tokens stayed in memory and were never printed.
- Freebuff was driven through its real stdio entry point `D:\NiblitAIOS\integrations\freebuff\niblit-freebuff-stdio.py` (profile `freebuff.agent`) with a short-lived operator-minted token for `freebuff.agent` and Core's external issuer.
- No secrets were written to any harness config file.

## Proof

### Freebuff

- Config: `~/.freebuff/mcp.json` unchanged; `niblit mcp` entry enabled, 20 app-allowed tools. Profile now has 24 tools.
- Stdio discovery: `initialize` ok, 24 tools, 0 collab tools, new tools present (`niblit_shared_read`, `niblit_memory_map`).
- Governed calls succeeded: `niblit_list_workspaces`, `niblit_shared_read` (`ROADMAP.md`, 4562 bytes), `niblit_memory_map` (returned record `a00354f9-3f86-5d34-9dcb-8a9a5e35f7e6`).
- Collab attempt: `Unknown tool: niblit_collab_post_message`.
- Exact gap: principal `freebuff.agent` has no `niblit.collab` scope in `config/external_principals.json`, and its profile allowlist + the Freebuff app approved manifest lack the six `niblit_collab_*` tools. The app manifest also needs `niblit_shared_read` and `niblit_memory_map` added before the app can see the new tools.
- Shared roadmap path: `D:\NiblitAIOS\workspace\ROADMAP.md` (workspace `chat`, root `niblit-workspace`).

### Codex / OpenAI

- Discovery: `codex mcp get niblit_mcp --json` -> enabled, streamable_http, `https://win-vi96ovqi4i6.tail9bfde8.ts.net:10000/mcp`; `codex mcp list --json` -> `niblit_mcp` enabled true. `~/.codex/AGENTS.md` contains the shared roadmap path.
- Live gateway backend for the public route (8802, same config as `win-...:10000`): OAuth ok, 28 tools, 6 collab tools, both new tools.
- Calls: `niblit_collab_post_message` success -> room seq 14 `msg-531e1ac93b4c4ed5b339` as `chatgpt.user`; `niblit_shared_read` `ROADMAP.md` success; `niblit_memory_map` success (Phase 1 record id above).
- App restart and in-app sign-in are still Riyaad's steps.

### Antigravity

- Config: `mcp_config.json` contains `niblit` with `serverUrl` `https://win-vi96ovqi4i6.tail9bfde8.ts.net:8443/mcp`; `agy mcp list` shows `niblit http enabled https://win-vi96ovqi4i6.tail9bfde8.ts.net:8443/mcp`. `~/.gemini/config/AGENTS.md` written.
- Live gateway (8795 and public-route backend 8803): OAuth ok, 29 tools, 6 collab tools, both new tools.
- Calls (as `gemini.collaborator`): `niblit_collab_post_message` success -> room seq 13 `msg-39333ed4385e43d78170`; `niblit_shared_read` `ROADMAP.md` success; `niblit_memory_map` success (Phase 1 record id above); `niblit_request_engineering_change` -> HTTP 409 `approval_required` (`niblit.engineering.request`, workspace `code`), self-approval refused, no task created.
- The app was not restarted; in-app tool listing after restart and OAuth sign-in are Riyaad's steps.

### Claude Code

- Config: `~/.claude.json` `mcpServers` now has `desktop-commander` and `niblit` (`http://127.0.0.1:8811/mcp`); `~/.claude/CLAUDE.md` written.
- Local gateway 8811 `/healthz`: `status ok`, issuer `http://127.0.0.1:8811`, OAuth subject `claude-svc-01`, Core reachable.
- OAuth ok, 23 tools, 0 collab tools, both new tools. `niblit_shared_read` `ROADMAP.md` success; `niblit_memory_map` success (Phase 1 record id above).
- Collab attempt: `Unknown tool: niblit_collab_post_message` (exact refusal). Needed fix: add `niblit.collab` scope to principal `claude-svc-01` in `config/external_principals.json` and the six `niblit_collab_*` tools to its profile in `config/mcp_client_profiles.v1.json`, then restart the Claude gateway.
- The app must restart and sign in to the local gateway. The public 443 Claude route is still misrouted (to the chatgpt gateway) and 8806 is held by Buffy.

### Shared workspace, roadmap, memory and executor (audit rows)

- Shared roadmap read: `gemini.collaborator`, `chatgpt.user`, `claude-svc-01` and `freebuff.agent` all read `ROADMAP.md` (4562 bytes) through `niblit_shared_read` -> governed `workspace_read`. `external_audit` rows show `principal_id`, `tool_name=niblit_shared_read`, `workspace_id=chat`, `capability_id=niblit.shared.read`.
- Shared memory scope: all four identities called `niblit_memory_map` and received the record written by the local GGUF harness `qwen2.5-coder-3b` in Phase 1: id `a00354f9-3f86-5d34-9dcb-8a9a5e35f7e6`, citation `task_summary://ddfa9e49b8fc4bb5bcbe47e5538cab36-summary#offset=0`. This proves one memory ledger across local and external harnesses.
- Collab room rows (`D:\NiblitAIOS\r21-data\agent_collab_room.sqlite3`, table `collab_messages`): seq 13 sender `gemini.collaborator` (Antigravity identity), seq 14 sender `chatgpt.user` (Codex identity).
- Audit rows (`D:\NiblitAIOS\r21-data\external_integration.sqlite3`, table `external_audit`): success rows for `gemini.collaborator` / `chatgpt.user` / `freebuff.agent` on `niblit_shared_read`, `niblit_memory_map`, `niblit_collab_post_message`; one `gemini.collaborator` row `niblit_request_engineering_change`, `reason_code=approval_required`.
- Audit events (`D:\NiblitAIOS\r21-data\capability_registry.db`, table `audit_events`): `external.invoke success`, `collab.message.posted ok`, `core.policy.decision allow` and `denied`; `external_exposure` shows both new tools `executable=1`, `side_effect_level=read_only`.
- Approval rows (`D:\NiblitAIOS\r21-data\core_operator_approvals.sqlite3`, table `operator_approvals`): Phase 1 consumed approval for principal `agent.niblit`, tool `desktop_run_bounded_command`, approved by `human.local_operator`, role `niblit.operator`, channel `operator_ui`. Phase 2 Antigravity's task proposal stopped at the approval gate (`approval_required`, no task row created).

### Tests

- `tests/test_mcp_profile_workspace_settings.py` (expected counts 29/28 updated), `tests/test_external_tool_surface_r27.py`, `tests/test_mcp_gateway_hardening.py`, `tests/test_local_model_mcp_profile.py`, `tests/test_buffy_mcp_access.py`, `tests/test_agent_collab_room.py`, `tests/test_external_oauth_r27.py`: 84 passed.

## Needs Riyaad

1. Restart Codex, Antigravity, Claude Code and Freebuff, then sign in / consent:
   - Codex: sign in `niblit_mcp` if its stored OAuth credential is for the old issuer.
   - Antigravity: consent to `niblit` on first use (`https://win-vi96ovqi4i6.tail9bfde8.ts.net:8443/mcp`).
   - Claude Code: consent to `niblit` at `http://127.0.0.1:8811/mcp`; decide whether the local Claude gateway 8811 should be added to the runtime config as a managed service and whether the public 443 Claude route is fixed or retired. Port 8806 is Buffy.
   - Freebuff: app manifest needs `niblit_shared_read` and `niblit_memory_map` (and six `niblit_collab_*` tools if collab is wanted).
2. Approve scope changes if collab is wanted for Claude Code and Freebuff: add `niblit.collab` to `claude-svc-01` and `freebuff.agent` in `config/external_principals.json`, add the six collab tools to their profiles, restart their gateways.
3. Operator approval flow for external task proposals: Antigravity/Codex task requests stop at `approval_required`. Approving and running them needs the signed operator flow or UI. Phase 1 already proved approve-and-execute for the local harness.

## Left for Phase 3

- UI harness picker (API exists; UI not changed in Phase 2).
- Playbook page for Buffy, Codex/ChatGPT, Gemini and Gordon CLI with the one workspace, memory and roadmap.
- External approval UX for task proposals and collab scope grants for Claude Code / Freebuff when approved.
- Optional shared-read/collab tool for Freebuff app manifest.
