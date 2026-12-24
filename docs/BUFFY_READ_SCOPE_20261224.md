# Buffy read scope through the governed MCP gateway (2026-12-24)

## Before

- `buffy.agent` (`client_id` `buffy`) had 48 tools: runtime status, jailed
  desktop reads and governed desktop mutations, Desktop Commander reads, live
  desktop view and collab room tools. It had no market desk read, MCS cognition
  or risk read, research state read, ALE status, task/run lists, shared
  workspace read, repository file read/search or memory map/approval-gated
  memory write.
- The shared MCP gateway on `127.0.0.1:8794` ran the single `chatgpt.user`
  profile. Core refused `buffy.agent` with `role_not_permitted` (principal not
  assigned to the profile), so Buffy could not use 8794 at all.
- An earlier attempt left `modules/core_tool_runtime.py` modified and put
  `modules/read_surfaces.py` in the wrong tree.

## Wanted

- `buffy.agent` gets read scope across Niblit through the governed MCP gateway
  on port 8794: MCS market cognition and risk, market desk, research search and
  state, ALE status, shared workspace list/read, memory search/map, task and run
  lists, repository file read and search, collab join/read.
- Memory writes only through the approval-gated `modules/memory_write.py` path.
- No `niblit.approve` scope, no approval tool and no bare mutation tool beyond
  the governed jailed desktop mutations and governed shared/memory writes.
- Core approval gates and audit stay in force. No port change, no model change
  (`qwen3-4b` stays default).

## Method

- `modules/read_surfaces.py`: read-only MCS market cognition (`POST /mcs/view`),
  MCS risk analysis (`GET /trading/risk/status`) and Core research state
  (`GET /internet/research`). No order, dispatch, approval or mutation path.
- `modules/core_tool_runtime.py`: registers the three read surfaces on the one
  governed loop and declares them read-only in `GOVERNED_COMMAND_METADATA`.
- `config/external_exposure.json`: four new read-only entries
  (`niblit_market_cognition_read`, `niblit_market_risk_analysis_read`,
  `niblit_research_state_read`, `niblit_ale_status_read`). ALE maps to the
  existing evidence-traced governed command `ale_status`.
- `modules/mcp_servers/niblit_gateway_server.py`: publishes those four tools
  with read-only annotations.
- `config/mcp_client_profiles.v1.json`: `buffy.agent` profile grows from 48 to
  61 tools with the read tools and the approval-gated `niblit_memory_remember`.
- Shared gateway: `NIBLIT_MCP_CLIENT_PROFILES=chatgpt.user,buffy.agent` on 8794
  (`config/runtime.r23.json`). `modules/mcp_profile_policy.py` adds
  `profile_for_principal` and `apply_client_profiles`; the gateway resolves the
  caller's own profile from its verified principal and sends that profile id to
  Core. `modules/external_capability_facade.py` now also enforces the assigned
  profile's `tool_allowlist` (the same check live desktop tools already had), so
  the shared discovery surface never widens one principal into another's tools.
- `tests/test_buffy_mcp_access.py`: allowlist updated to 61; new assertions
  prove no `niblit.approve` scope, no approval tool, no ungoverned mutation
  tool, and that Core enforces the per-profile allowlist on the shared gateway.

## Proof

- Focused suites passed (see final report for the exact command): Buffy access,
  external integration, profile workspace settings, repository read, memory
  write, MCP control API and collab room.
- Live on `127.0.0.1:8794` as `buffy.agent` after restarting the managed runtime
  (`scripts/niblit-runtime.ps1 restart all`): `tools/list` returned the 68-tool
  union of the `chatgpt.user` and `buffy.agent` profiles.
- `buffy.agent` live reads returned `ok=true`, `audit_recorded=true`:
  `niblit_market_desk_read` (capability `niblit.market.desk.read`),
  `niblit_market_cognition_read` (`niblit.market.cognition.read`, MCS trace
  `mcs-5ab1ffa1de88`), `niblit_market_risk_analysis_read`
  (`niblit.market.risk.read`), `niblit_research_state_read`
  (`niblit.research.state.read`, research record `research-38988a3361024514`),
  `niblit_ale_status_read` (`niblit.ale.status.read`), `niblit_list_tasks`,
  `niblit_list_runs`, `niblit_read_repository_file` (niblit-core README.md),
  `niblit_search_repository`, `niblit_shared_list`, `niblit_memory_map`,
  `niblit_search_memory`, `niblit_collab_list_rooms`, `niblit_collab_join_room`.
- `external_audit` rows 1065-1079 record those calls for `buffy.agent` as
  allowed/success. Row 1069 `niblit_analyse_market` is allowed/error
  (`execution_failed`, HTTP 500 from the existing evidence-only analysis path);
  not part of the read proof.
- Write gate: `niblit_memory_remember` returned HTTP 409 `approval_required`,
  approval `niblit-apr-oLkOVtflq1ZYeTQUUmnLPRlm2p6pCUonuakPHFW10MU`, action
  digest recorded, target `memory://workspace_note/buffy-live-write-proof`;
  no memory was written. `external_audit` row 1080 records
  allowed/approval_required with that approval id.
- `niblit_create_task` (a `chatgpt.user` mutation tool present in the shared
  discovery union) stayed `denied` / `role_not_permitted` for `buffy.agent`
  (`external_audit` row 1081), proving Core enforces the caller's own profile
  allowlist on the shared gateway.
- Two pending approvals were created by the proof attempts
  (`niblit-apr-uWxUWPYIFvJ-kInWMIZuoJv-9jcosbvMTiDYkti5zWc` and
  `niblit-apr-oLkOVtflq1ZYeTQUUmnLPRlm2p6pCUonuakPHFW10MU`) and were not
  approved.
