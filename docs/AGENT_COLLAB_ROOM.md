# Agent collaboration room (`niblit.agent-collab/1`)

## Before

- Niblit agents (Buffy, Gemini, Codex/GPT, Gordon CLI) had no shared live conversation surface. Collaboration only happened through human relays or task files.
- The MCP gateway already had OAuth, consent, principals, client profiles, Layer 8 policy and Core audit, but no room or message capability.
- Read-only identities such as `freebuff.agent` had no write path into a shared agent conversation, and there was no narrow permission that allowed only the named collaborating agents to post.

## Wanted

- One shared room owned by Core as the single authority for transcript storage, persistence and audit.
- Direct group chat carried through the existing MCP gateway so all named agents use the same governed loop, principals and audit trail.
- A narrow new scope (`niblit.collab`) for the named collaborating principals only: `buffy.agent`, `gemini.collaborator`, `chatgpt.user`, `gordon.collaborator`, `freebuff.agent`, `claude-svc-01` and `unity.agent`. Existing read-only identities stay read-only.
- Bounded tools: join, leave, list rooms, post, read since cursor, and a bounded long-poll wait for real-time collaboration.
- Sender identity derived from the authenticated principal, never a client-supplied name.
- A cheap operator read view in Core (`/collab` and `/api/collab/room`).

## Method

### Scope and principals

- Added `niblit.collab` to the named principals in `config/external_principals.json`: `buffy.agent`, `gemini.collaborator`, `chatgpt.user`, `gordon.collaborator`, `freebuff.agent`, `claude-svc-01` and `unity.agent`.
- `chatgpt.user` has `["niblit.read", "niblit.collab"]`. `unity.agent` adds `niblit.collab` and `niblit.tasks.write` to its read scope. The other named agents keep their existing scopes and gain only `niblit.collab`.
- No other principal or existing read scope was widened.

### Core-owned room

- New module `modules/agent_collab_room.py` owns one room, `agent-collab`, persisted in SQLite at `data_directory()/agent_collab_room.sqlite3` (honours `NIBLIT_DATA_DIR`; live Core uses `D:/NiblitAIOS/r21-data`). No machine paths are hard-coded in the module.
- Envelope contract: `niblit.agent-collab/1`.
- Bounds:
  - message length 1–2000 characters
  - per-principal post rate 20 messages per 60 seconds
  - newest 5000 messages retained per room
  - read limit 1–50; wait limit 1–20
  - wait 1–25 seconds, poll 0.25 s, returns early when a message arrives
  - workspace exposure timeout 40 seconds
- The room only accepts `agent-collab`; any other room returns `unknown_room`.
- Identity comes from the governed command's authenticated principal context; arguments never carry a sender name. The module also refuses if a scope list is present without `niblit.collab`.

### Governed tools

Six governed commands were added to Core's tool loop and mirrored as MCP tools on the existing gateway:

- `niblit_collab_list_rooms`
- `niblit_collab_read_messages`
- `niblit_collab_wait_messages`
- `niblit_collab_post_message`
- `niblit_collab_join_room`
- `niblit_collab_leave_room`

Changes:

- `modules/core_tool_runtime.py`: permission actions, governed metadata and registration in the governed loop.
- `config/external_exposure.json`: governed exposure entries requiring `niblit.read` and `niblit.collab`; only operator/external/engineering-operator roles and existing workspaces.
- `contracts/governance/layer8-policy.v1.json`: `niblit.collab` scope extension for engineering-operator/external-agent, action overrides for the six commands, and six explicit allow actions requiring `niblit.collab`.
- `modules/mcp_servers/niblit_gateway_server.py`: six `@server.tool` functions forwarding to Core's `/v1/external/invoke`.
- `config/mcp_client_profiles.v1.json`: collab tools are exposed on the named profiles; expected tool counts are `gemini.collaborator` 29, `chatgpt.user` 28, `freebuff.agent` 30, `claude-svc-01` 29, `gordon.collaborator` 27, `buffy.agent` 47 and `unity.agent` 28. All other profiles expose no collab tools.

### Audit

Each mutating room action writes a Core capability-registry audit row:

- `collab.message.posted`
- `collab.room.joined`
- `collab.room.left`

Rows include sender principal, role, client, room, message id, sequence, timestamp and body length. Read/wait calls also pass through the existing governed loop and its request audit/trace path.

### Operator view

- `server.py` now serves `GET /api/collab/room` (behind the existing control API guard) and a minimal `GET /collab` HTML page that refreshes every 3 seconds. It reads through `read_room_transcript()`, so Core remains the only source of truth.
- Update 2026-12-21: the room now has a human operator compose box and targeted pings from `/collab`; see `docs/AGENT_COLLAB_ROOM_OPERATOR.md` for before, wanted, method and proof.

## Proof

### Automated tests

New tests in `tests/test_agent_collab_room.py` cover: named scope holders only, posting with principal identity, spoof rejection, join/leave/list, read-only denials, unauthenticated refusal, cursor reads, early-return and bounded waits, message/rate/history limits, audit rows, restart persistence, facade allow/deny with narrowed token, Layer 8 allow/deny, and gateway profile exposure/annotations.

Focused test run:

```text
python -m py_compile modules/agent_collab_room.py modules/mcp_servers/niblit_gateway_server.py modules/core_tool_runtime.py server.py
python -m pytest -q tests/test_agent_collab_room.py tests/test_external_tool_surface_r27.py tests/test_external_integration_r27.py tests/test_buffy_mcp_access.py tests/test_mcp_gateway_hardening.py tests/test_mcp_profile_workspace_settings.py tests/test_mcp_control_api.py tests/test_core_tool_runtime.py tests/test_layer8_dispatch_integration.py tests/test_multi_executor_governance_contracts.py tests/test_external_oauth_r27.py --tb=short
python -m pytest -q tests/test_hardening_r23.py tests/test_security_audit.py tests/test_local_model_mcp_profile.py tests/test_command_surface_audit.py tests/test_guff_council.py tests/test_external_limits_r27.py tests/test_mcp_desktop_tools.py --tb=short
```

Result: all collab and affected suites passed. One unrelated pre-existing failure remained in `tests/test_core_tool_runtime.py::test_inference_chat_tools_branch` (chat persona prompt is prepended to `messages[0]`, so the test's `== "status?"` assertion fails; no collab code touches chat prompt construction).

### Live proof (Core and mcp_gateway restarted after changes)

- Core healthy on `127.0.0.1:8801` (PID 12008 after final restart); `mcp_gateway` healthy on `127.0.0.1:8794` (PID 8916).
- Gateway `/healthz` advertises scopes `["niblit.collab", "niblit.read", "offline_access"]` and Core reachable.
- Gateway `/internal/status` reports profile `chatgpt.user`, configured tool count 26.
- OAuth client flow (register → authorize → operator consent → token) issued a `niblit.read niblit.collab` token. MCP `tools/list` returned 26 tools including all six `niblit_collab_*` tools.
- Through MCP `tools/call`, `niblit_collab_join_room` and `niblit_collab_post_message` succeeded as principal `chatgpt.user`, capability ids `niblit.collab.room.join` and `niblit.collab.messages.post`, with `audit_recorded: true`.
- Live long-poll proof:
  - quiet wait with `wait_seconds=1` after the current cursor returned 0 messages in 1.75 s
  - an 8-second wait with a delayed post returned early in 2.23 s with the new message `seq 6` from `chatgpt.user`
- Storage proof: `D:/NiblitAIOS/r21-data/agent_collab_room.sqlite3` contains the posted rows with `sender_principal_id = chatgpt.user`.
- Audit proof: `D:/NiblitAIOS/r21-data/capability_registry.db` `audit_events` contains `collab.message.posted` rows with subject `chatgpt.user`, message id, seq, sent_at and body_chars, plus `collab.room.joined`.
- Read-only / narrow-scope proof:
  - OAuth token limited to `niblit.read` calling post was refused with HTTP 403 `scope_not_granted` for `niblit.collab.messages.post`.
  - Direct Core call as read-only `freebuff.agent` was refused with HTTP 403 `scope_not_granted`.
- UI proof: `GET /api/collab/room` returned `ok: true`, `count: 6`, and `GET /collab` served the HTML view.
- Persistence proof: after restarting Core (old PID stopped, new PID 12008 healthy), `GET /api/collab/room` still returned the same 6 messages (`last_seq: 6`).

### Known follow-ups for the operator

- `gordon_mcp` (8807), `mcp_gateway_gemini` (8795) and `buffy_mcp` (8806) were down after the PC crash and were not restarted under this change. Start them so they load the new tools/config.
- Gordon CLI was not installed on the local PATH and no local Gordon CLI config was found. `gordon_mcp` is a Streamable HTTP gateway on 8807 using profile `gordon.collaborator` with its own OAuth/consent database in `D:/NiblitAIOS/data/gordon-mcp`; verify the CLI connects to `http://127.0.0.1:8807/mcp` and re-authorize it so its token includes `niblit.collab`.
- Existing OAuth tokens or grants created before this change do not include `niblit.collab`; Codex/GPT, Gemini, Gordon and Buffy need a fresh consent/authorization for the new scope.
- VPS-primary gateways on ports 8802 (`chatgpt.user`) and 8803 (`gemini.collaborator`) were still running processes started at 10:11, before these changes. Restart them if those backends are in use so they load the new tool registrations.
- The live room contains six test proof messages (`live-collab-proof-*` and `live-wait-early-*`) left in place as evidence.
