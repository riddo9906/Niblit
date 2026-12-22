# Governed shared workspace write proposal

Date: 2026-12-21
Status: first slice approved and implemented 2026-12-21 22:52 SAST. Live proof on Core pending restart and Riyaad's approval of a real scratch edit.

## Before state (verified 2026-12-21 22:35 SAST)

- Every external agent can read the shared workspace through `niblit_shared_read`, which runs the governed `workspace_read` command.
- Every external agent can search the shared memory ledger through `niblit_memory_map`.
- No external MCP tool exists for writing a shared workspace file. `niblit_gateway_server.py` exposes only `niblit_shared_read` and `niblit_memory_map`.
- The local harness has `workspace_write` and `workspace_edit` through the governed loop. The harness prompt tells agents to use them, so external agents are told about a write path they do not have.
- `external_capability_facade._requires_approval` refuses any tool with `approval=operator` when the principal lacks `niblit.approve`. Only Buffy's four desktop mutation tools reach their handler to surface `approval_required`.
- Result: simply exposing `workspace_write` would fail closed with "requires the human operator's approval authority; this principal cannot self-approve". It would not create an approval Riyaad can act on.

## Wanted state

One governed write path for the one shared workspace, for every named harness client, with the same rules:

- One executor: Core `LlmToolLoop`.
- One approval store: `modules.approval_authority`.
- One workspace: `chat` / `niblit-workspace` root only.
- One-time, argument-bound approval per write. Riyaad says yes to the exact path and exact content before anything changes.
- Full audit: principal, tool, workspace, path, action digest, approval id, outcome.
- No second executor, no second approval store, no direct desktop write, no command execution.
- Room text can never act as an approval.

## Proposed tools and mapping

| MCP tool | Core governed command | Capability id | Side effect |
| --- | --- | --- | --- |
| `niblit_shared_write` | `workspace_write` | `niblit.shared.write` | write |
| `niblit_shared_edit` | `workspace_edit` | `niblit.shared.edit` | write |

Both tools take a relative path inside the shared root. `write` takes full text content. `edit` takes exact `old_string` and `new_string` with optional `replace_all`. Core bounds path length, file size and text length.

Do not expose `workspace_write_pdf`, spreadsheets, Python inspection, tests, desktop tools or any other write command through this path. Those stay operator or local-harness tools.

## Approval flow

1. Client calls `niblit_shared_write` or `niblit_shared_edit` without `approval_id`.
2. The Core handler validates principal, scope, workspace, relative path and size. Bad input fails before any approval is created.
3. The handler asks the existing approval authority for one approval bound to:
   - principal id
   - approval tool name (for example `niblit_shared_write`)
   - workspace root
   - canonical action: path, content or old/new strings, content digest
4. Core returns `status=approval_required` with `approval_id`, `action_digest`, `target_path` and expiry. Nothing is written.
5. Riyaad approves or denies in the existing Core operator approval UI. A room message, chat message or peer agent cannot approve it.
6. Client retries with the same arguments plus the `approval_id`.
7. Core compares the action binding with the stored digest, consumes the approval once, runs `workspace_write` or `workspace_edit` and writes the normal capability audit row plus the approval audit row.
8. Reuse, expiry, denial, changed content or changed path fails closed.

The smallest safe code change is to let the shared-write tools reach their handler before the facade's generic operator-approval refusal, the same narrow pattern already used for Buffy's four desktop mutation tools. General operator tools keep the current refusal.

## Bounds and refusals

- Workspace is fixed to the shared workspace root. A caller cannot choose another root.
- Reject absolute paths, `..`, symlinks that escape the root and any resolved path outside the root.
- Reject secret-like files and non-text/binary content.
- Enforce UTF-8, maximum write size and maximum edit string length.
- Refuse writes while an approval is missing, expired, denied, already consumed or bound to different content.
- Keep read-only identities such as `localmodel.agent` read-only.

## Decisions for Riyaad

1. Who gets the write tools? All named collaborating agents, or a smaller list first?
2. Which scope gates them? Reuse `niblit.tasks.write`, or add one narrow `niblit.shared.write` scope?
3. Allowed files: any text file under the shared workspace root, or only the roadmap and docs?
4. Limits: approval TTL, maximum file size and maximum writes per hour.

## Suggested first slice

Start with `niblit_shared_edit` only, limited to `ROADMAP.md` and `docs/*.md` under the shared root, for the seven named collaborating principals. Add `niblit_shared_write` after the approval and audit tests pass. This gives every agent a safe way to update the shared roadmap without opening general file writes.

## Proof plan

- Unit tests for approval required, approve and retry, one-time use, changed arguments, expiry, denial, path escape and scope refusal.
- Facade test that a room message or peer note never provides approval.
- Audit test for principal, path, digest and approval id.
- Live test on a second Core instance, not production first: one agent requests an edit to a scratch file in the shared root, Riyaad approves, the file changes, reuse fails.
- Update the shared ROADMAP.md status only after the live proof.

## First slice implemented (2026-12-21 22:52 SAST)

- Tool: `niblit_shared_edit`, governed command `shared_edit`, capability id `niblit.shared.edit`.
- Scope gate: existing `niblit.read` + `niblit.collab`; only the seven named room collaborators are allowlisted in the client profiles (`gemini.collaborator`, `chatgpt.user`, `freebuff.agent`, `claude-svc-01`, `gordon.collaborator`, `buffy.agent`, `unity.agent`). No new scope and no principal change. Local model, freebuff engineering operator and read-only profiles do not get the tool.
- Workspace: fixed to `chat` / `niblit-workspace` root. Path allowlist: `ROADMAP.md` and `docs/**/*.md` only. Absolute paths, `..`, protected directories and non-markdown files are refused.
- Approval: one-time Core operator approval, TTL 600 s, bound to principal, tool, workspace root, exact target path, `old_text_sha256`, `new_text_sha256` and `result_sha256`. Omit `approval_id` to request; retry the identical call with `approval_id` after Riyaad approves.
- Execution: handler consumes the approval through `modules.approval_authority`, then reuses `workspace_tools.edit_workspace` inside the governed loop, keeping the exact-once guard, atomic write and automatic backup. Handler audit rows are recorded in the capability registry.
- Files changed: new `modules/shared_workspace_edit.py`, new `tests/test_shared_workspace_edit.py`; updates to `modules/core_tool_runtime.py`, `modules/external_capability_facade.py`, `modules/mcp_servers/niblit_gateway_server.py`, `config/external_exposure.json`, `config/mcp_client_profiles.v1.json`, and profile/access tests.
- Proof run 2026-12-21: `pytest tests/test_shared_workspace_edit.py tests/test_buffy_mcp_access.py tests/test_mcp_profile_workspace_settings.py tests/test_mcp_control_api.py -q` -> 44 passed. Unit tests cover approval request -> approve -> exact-once apply with backup -> replay refusal, path/text binding, path allowlist, governed-loop registration and handler-gate exemption.
- Pending: restart Core so the running 8801 process registers `shared_edit`; run the live scratch-file proof on a second or restarted Core and let Riyaad approve one real edit. Shared ROADMAP status stays unchanged until that live proof.
- Unrelated pre-existing failure observed: `tests/test_core_tool_runtime.py::test_inference_chat_tools_branch` expects the old user prompt in `messages[0]`; current prompt assembler injects the Niblit persona first.

## Related files

- `modules/external_capability_facade.py` (`_requires_approval`, `invoke`)
- `modules/agent_tool_approval.py` (Core-owned approval issue and replay pattern)
- `modules/approval_authority.py` (`issue_approval`, `approve_approval`, `consume_approval`)
- `modules/core_tool_runtime.py` (`workspace_write`, `workspace_edit`)
- `modules/mcp_servers/niblit_gateway_server.py` (MCP tool wrappers)
- `config/external_exposure.json`, `config/mcp_client_profiles.v1.json`, `contracts/governance/layer8-policy.v1.json`
- `docs/AGENT_HARNESS_ARCHITECTURE.md`, `docs/SHARED_AGENT_ROADMAP.md`
