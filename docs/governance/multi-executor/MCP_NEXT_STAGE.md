# Niblit MCP multi-agent control plane — implementation record

**Status date:** 2026-12-01  
**Protocol baseline:** MCP 2025-11-25, Python MCP SDK 2.3.0  
**Execution authority:** `niblit-core` only

## Architecture

```text
Gemini / GPT / Freebuff / local GGUF / external MCP client
              |
       MCP client profile
   (tool discovery + transport)
              |
  stdio or Streamable HTTP gateway
              |
  OAuth principal + client_profile_id
              |
  niblit-core external API / facade
   | identity, role, scope, workspace
   | command-profile intersection
   | traceparent/tracestate + audit
   | capability registry + approval gate
              |
  Core tool runtime / workspace registry
              |
  desktop tools / task engine / BountyForge tools
```

The gateway is a protocol and discovery adapter. The UI is a presentation and operator-control layer. Neither owns capabilities, role decisions, workspace authorization, approvals or execution. The Core facade re-checks the verified principal on every call. When a profile ID is supplied, Core verifies that the authenticated principal belongs to that profile's `expected_principal_ids`; a profile name alone never authenticates a caller.

## Client profile catalogue

Profiles are selected per MCP server process with `NIBLIT_MCP_CLIENT_PROFILE`. A separate process/transport configuration is required for simultaneous profile-specific sessions. The process also supports `NIBLIT_MCP_SESSION_WORKSPACE`; otherwise it forwards the client profile default workspace. When neither is set, Core resolves the persisted default. Explicit tool `workspace_id` takes precedence.

| Profile | Principal | Configured tools | Desktop tools | State |
|---|---|---:|---|---|
| `gemini.collaborator` | `gemini.collaborator` | 18 | No | Enabled |
| `chatgpt.user` | `chatgpt.user` | 20 | No | Enabled |
| `freebuff.agent` | `freebuff.agent` | 20 | No | Enabled |
| `freebuff.engineering_operator` | `freebuff.engineering_operator` | 27 | Yes | Enabled |
| `niblit.gguf.local` | `niblit.gguf.local` | 20 | No | Disabled pending principal registration |
| `external.readonly` | none | 18 | No | Disabled |
| `buffy.agent` | `buffy.agent` | 41 | Yes (reads plus approval-gated jailed desktop mutations) | Enabled |

Counts are profile contract counts. They are not evidence of a live `tools/list` response, negotiated capabilities, a connected session, or an agent currently running. The MCP GUI displays the gateway's configured process profile separately from live health; live tool count remains unverified until an authenticated `tools/list` probe is made. The HTTP gateway is stateless and does not keep an operator-visible session registry. Stdio clients are outside the HTTP health projection.

The Gemini 18-tool profile preserves its prior edge surface. The 20-tool GPT and Freebuff standard profiles include two read-only BountyForge diagnostic tools. The 27-tool Freebuff engineering profile additionally includes four desktop tools and three BountyForge mutation/workflow tools. Core role/scope checks still apply: a configured tool is not necessarily authorized for every principal.

The 41-tool `buffy.agent` profile is the beta-testing surface, served by the dedicated `buffy_mcp` gateway on loopback port `8806` (`config/runtime.r23.json`, `NIBLIT_MCP_CLIENT_PROFILE=buffy.agent`). It contains runtime/read discovery tools, BountyForge diagnostics, the MT5 DEMO account snapshot, the two jailed MCP desktop reads, three read-only jailed desktop helpers (`desktop_search_content`, `desktop_read_multiple_files`, `desktop_file_metadata`), eight governed jailed desktop mutations (`desktop_write_file`, `desktop_edit_file`, `desktop_create_directory`, `desktop_delete_file`, `desktop_restore_backup`, `desktop_apply_changes`, `desktop_move_file`, `desktop_copy_file` — each needs a Core one-time human operator approval bound to principal/tool/workspace/target path and content or edit digests, with a diff preview shown on the Tauri `/approvals` page), and backups under `D:/NiblitAIOS/runtime-state/buffy-backups` before overwrites, edits and deletes, the 10 read-only Desktop Commander gateway tools (`desktop_commander_*` mapped to existing governed commands `desktop_get_overview`, `desktop_list_files`, `desktop_read_file`, `desktop_file_metadata`, `desktop_search_files`, `desktop_inspect_repository`, `desktop_list_processes`, `desktop_verify_output`, `desktop_list_windows`, `desktop_inspect_window`) and three bounded live desktop view reads (`niblit_live_desktop_state`, `niblit_live_desktop_frame`, `niblit_live_desktop_overlay`). The live reads call Core's existing `ndc_live_proxy` GET endpoints (`/api/ndc/live/state`, `/frame`, `/overlay`) using the existing loopback + approved UI origin path; they never create a lease, call `/control`, inject input or terminate a session, and every call is audited in Core's capability registry and external audit mirror. `desktop_run_bounded_command`, Desktop Commander write/edit/create_directory/run_command, task mutations and all approval scopes are excluded; Buffy still holds no `niblit.approve` scope. Buffy's bearer token lives in `D:/NiblitAIOS/secrets/buffy.token` (refresh with `python scripts/issue-buffy-token.py`).

## MCP resources and prompts

Registered read-only resources:
- `niblit://governance/client-profiles`
- `niblit://governance/workspace-policy`
- `niblit://governance/memory-ownership`

Registered prompts:
- `governed_multi_agent_handoff`
- `bountyforge_evidence_to_package`

The Python MCP SDK owns MCP initialization, capability negotiation, `tools/list`, `tools/call`, `resources/list/read`, `prompts/list/get`, JSON-RPC framing and transport lifecycle. These resources and prompts provide context; they do not grant execution rights.

## Designated workspace and desktop policy

Persisted settings: `config/workspace_selection.v1.json`  
Schema: `contracts/governance/workspace-selection.v1.schema.json`  
Implementation: `modules/workspace_selection.py`

The only desktop repository roots are:
- `niblit-core` → `repositories/Niblit`
- `niblit-cloud` → `repositories/niblit-cloud-server`
- `niblit-lean` → `repositories/niblit-lean-algos`
- `niblit-gemini` → `integrations/niblit-gemini-mcp`

BountyForge is intentionally not inside the desktop repository jail; it uses its own governed tool integration. Workspace IDs are validated against the Core workspace registry. The persisted `workspace_roots` map binds a workspace to exactly one of the four root IDs. An explicit `root_id` must agree with that workspace mapping; it cannot bypass it.

Selection order: explicit tool/step workspace → process/session default → client-profile default → persisted workspace/default root → governed fallback. The stateless HTTP gateway has no durable per-user session store; its session default is process-scoped, not a cross-session memory.

The desktop tools accept absolute paths for compatibility and relative paths within the selected workspace. Core rebinds desktop arguments to the workspace it authorized, verifies the workspace against the principal, and checks the path against the persisted root mapping and the four-root jail. The Core facade intersects `allowed_command_profiles_by_role` with `allowed_command_profiles_by_workspace` before `desktop_run_bounded_command` can dispatch.

Settings bound read lines/bytes, directory entries, command arguments, command timeout and output size. Limits are applied in the desktop handlers, not merely shown in the UI. Existing-file overwrite/append is refused unless Core can verify a clean tracked target with Git; dirty, untracked, ignored or unverifiable existing targets are refused. New files can be created under approval. The command surface remains the eleven server-side profiles; arbitrary executable names are not accepted. No reset/clean/stash/checkout/stage/commit workflow is included in the profiles. Arbitrary `python_script` execution remains approval-gated and high risk.

## MCP GUI

The UI entry is **Control plane → MCP**, implemented by:
- `niblit-ui/src/components/McpControlPanel.tsx`
- `niblit-ui/src/services/mcpControlApi.ts`
- `niblit-ui/src/pages/ControlPlanePage.tsx`

It displays:
- Gateway health and the configured profile, separate from live tool/session evidence.
- Client profiles and the resource/prompt catalogue.
- Principal role/scope/workspace assignments.
- Workspace/root selection, per-workspace command profile policy and execution bounds.
- Task-step approval queue (task-engine approval flags only).
- Redacted Core external audit events with trace IDs and refusal reason codes.

The GUI never displays OAuth tokens, signing keys, approval IDs or tool arguments. It does not start/stop MCP clients or restart/reload Core. Client connect/disconnect is owned by each MCP client application; the GUI can test the local gateway's health and inspect configured state.

Operator APIs:
- `GET /control/mcp/status`
- `GET /control/mcp/profiles`
- `GET /control/mcp/principals`
- `GET /control/mcp/audit`
- `GET /control/mcp/task-approvals`
- `GET /control/workspace-selection`
- `PUT /control/workspace-selection`

Workspace updates require the local operator guard, explicit confirmation, a current SHA-256 compare-and-swap value and an audit receipt. The gateway's `/internal/status` projection is loopback-only and contains no credentials.

## Approval boundaries — do not overstate current guarantees

Desktop write and bounded command execution require both Core operator approval authority and the handler's one-time `approval_id`. The Core approval record binds principal, tool, workspace root and canonical action digest, plus TTL and single-use lifecycle. A metadata-only desktop approval queue exists at `/control/mcp/desktop-approvals`; it does not expose approval IDs. The GUI does not display or approve desktop approval IDs, and non-operator agents cannot self-approve. Agent-executed desktop mutations remain disabled unless the operator enables them.

Task-step approvals are a separate engine flag. The GUI can approve a step or cancel its task, but that approval is not cryptographically bound to a digest of the stored arguments. The normalized step adapter described in the governance contract is not yet integrated into task persistence/execution. Native `capability` + `arguments` tasks remain the active shape.

## BountyForge workflow

The MCP prompt and skill describe: `bfg doctor` → native BFG scan/inspect where available → package/verification gate → review artifacts → gated `submit`. The current Core MCP surface exposes doctor and ledger diagnostics, package and submit, plus the separate approval-gated `bountyforge_workspace_clean` operation. Cleanup is not part of the submission sequence. It does not expose a dedicated scan/inspect MCP tool. The prompt must report that gap rather than claim a scan ran. Submission remains blocked without the operator approval path; no submit was run in this upgrade.

## Skill packs

Three new first-party `SKILL.md` packs are discovered by `modules.agent_skill_registry`: multi-agent MCP routing, designated-workspace desktop engineering, and memory/RAG provenance. The registry loads Markdown guidance on demand; skill text never grants capabilities or authorization.

## Memory and RAG ownership

Core's versioned memory records and ownership rules remain canonical. Cloud's `PGVectorStore` is a derivative retrieval index, 384 dimensions, using `intfloat/multilingual-e5-small`; vector hits require provenance and are not promoted into canonical facts. The memory resource is descriptive and read-only. No memory records, embeddings or database rows were changed.

## Official documentation and engineering traceability

- MCP lifecycle, tools, resources, prompts and transports: https://modelcontextprotocol.io/specification/2025-11-25
- MCP tools: https://modelcontextprotocol.io/specification/2025-11-25/server/tools
- MCP resources: https://modelcontextprotocol.io/specification/2025-11-25/server/resources
- MCP prompts: https://modelcontextprotocol.io/specification/2025-11-25/server/prompts
- MCP transports: https://modelcontextprotocol.io/specification/2025-11-25/basic/transports
- MCP authorization: https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization
- OAuth 2.0: https://www.rfc-editor.org/rfc/rfc6749
- PKCE: https://www.rfc-editor.org/rfc/rfc7636
- W3C Trace Context: https://www.w3.org/TR/trace-context/
- React state and effects: https://react.dev/learn
- OWASP CSRF guidance: https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html
- Python subprocess: https://docs.python.org/3/library/subprocess.html
- Python asyncio: https://docs.python.org/3/library/asyncio.html
- pytest: https://docs.pytest.org/
- Node test runner: https://nodejs.org/api/test.html
- PostgreSQL: https://www.postgresql.org/docs/
- pgvector: https://github.com/pgvector/pgvector

Applied methods: hexagonal separation of transport/UI/domain policy; Core-owned capability and workspace authorization; explicit JSON contracts; fail-closed defaults; compare-and-swap settings updates; bounded subprocess execution with `shell=False`; W3C trace propagation; redacted audit projections; isolated pytest temp directories; isolated UI build outputs.

## Activation status

Source changes and isolated tests only. No Core/Cloud/Lean service restart, MCP session reload, OAuth scope expansion, broker action or live trade was performed. The new Core schemas and gateway arguments require a coordinated, operator-approved rollout before live MCP clients can use the workspace-parameter additions.
