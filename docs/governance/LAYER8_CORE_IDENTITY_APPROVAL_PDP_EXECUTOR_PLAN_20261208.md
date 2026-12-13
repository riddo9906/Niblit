# Layer 8 — Core Identity → Approval → PDP → Executor
## Source-grounded research and implementation plan — 2026-12-08

## Scope

Implement the next Layer 8 priority without creating a second executor or
approval store. Core remains the sole authority. The work is incremental:
connect the authenticated identity and existing Core approval authority to the
new PDP, then make the canonical L6 dispatcher the only path to a side effect.

This plan is based on the current source in the Core repository at
`D:\NiblitAIOS\repositories\Niblit`, branch
`fix/exness-demo-readiness-20261118`, HEAD
`c4b34bda379d5fa1543e0122c0f5c1a6f4c42286`. The worktree is already heavily
modified and contains unrelated GUFF, native inference, mobile, workspace,
trading and runtime changes. All are protected and must remain intact.

## 1. What exists in source

### 1.1 Core approval authority

`modules/approval_authority.py` owns a SQLite `operator_approvals` table.
Its canonical digest binds:

- principal ID;
- tool name;
- canonical workspace root;
- canonical JSON action arguments.

The bearer approval ID is stored as a SHA-256 hash. TTL is bounded, the
consume transaction uses `BEGIN IMMEDIATE`, and consumption is single-use.
Approval lifecycle events are written through Core's capability registry.

**Gap confirmed:** `issue_approval()` creates a `pending` record, but
`consume_approval()` currently accepts that record without a separate human
approval transition. The stored record has no `approved_by`, `channel` or
`approved_at`. A caller that can issue and immediately consume an approval
can therefore satisfy the digest gate without a separately recorded human
decision.

### 1.2 Existing approval user experience

`server.py` registers tool approvals through
`modules/agent_tool_approval.py`. That module stores the original tool call,
arguments, workspace and expiry in a process-local dictionary.

`POST /api/agent/tools/approve-once` checks a trusted local/Tailscale
same-origin request, removes the pending dictionary entry once, and replays
the stored arguments under `permission_grant_once()`.

**Gap confirmed:** this UI path does not create or consume a Core
`approval_authority` record. Its one-time permission grant is context-local,
but the approval evidence is not durable or digest-bound in the canonical
Core approval database. The endpoint does not record a stable human approver
identity or approval channel.

### 1.3 Policy decision point

`modules/policy_decision_point.py` loads the versioned Layer 8 and desktop
tool policy contracts. It requires a trace ID and injected principal resolver,
ignores caller-supplied role/scope claims, intersects trusted scopes with
policy scopes, enforces workspace/path and command limits, and emits an audit
receipt. Approval-required policy rules call an injected approval consumer.

**Gap confirmed:** no production composition currently injects the trusted
Core principal resolver and Core approval consumer into the canonical
dispatcher. The PDP is a tested component, not yet the runtime veto.

### 1.4 Execution boundaries

`modules/llm_tool_loop.py` validates a tool call and invokes
`self._tool_map[name](**args)` directly. Its current authorization check is
`PermissionManager.check()`.

`modules/core_tool_runtime.py::execute_governed_command()` provides the
Command surface path and binds `workspace_id` and `actor_id` in a ContextVar.
The actor value is passed by the caller; the legacy server request model also
contains an `actor_id` field. It must not be treated as authenticated merely
because it reached Core.

The external capability facade is a stronger identity boundary:
`external_api.authenticate_request()` verifies a bearer credential through
`external_identity.authenticate()`, and the facade receives a verified
`Principal` with principal ID, role, client ID, scopes and workspaces.
However, the task facade's `_governed_invoke()` currently substitutes a
synthetic `task.niblit.operator` actor instead of carrying the initiating
verified principal into the executor.

### 1.5 Workspace and operator context

`modules/workspace_tools.py::workspace_context()` resolves a designated
workspace through `workspace_selection.resolve_workspace_selection()` and
binds its canonical `root_path` in a ContextVar.

`modules/agent_tool_approval.py::operator_origin_allowed()` checks a
same-origin host pair and a loopback/Tailscale peer. It is currently used by
the one-time agent tool approval endpoint. This is a transport/origin check,
not by itself a cryptographic user identity; the resulting approver label
must be explicitly defined as the local operator identity and recorded with
the channel.

## 2. Required end-state contracts

1. **Identity is a Core-resolved object.** The executor receives a principal
   object produced by a verified credential or a narrowly defined trusted
   local-operator boundary. Request-body actor IDs, model arguments, tool
   arguments and agent role claims are non-authoritative.
2. **One Core approval state machine.** A mutation approval moves through
   pending → approved or denied → consumed/expired. Human approval records
   `approved_by`, `channel`, `approved_at`, expiry and the exact canonical
   action digest. A model/agent cannot call the human-approval transition.
3. **PDP before dispatch.** The PDP evaluates the canonical tool name,
   arguments, resource, principal, workspace and trace before the executor
   invokes the registered capability. Missing identity, policy, approval or
   audit admission fails closed.
4. **One executor.** Chat, Command, agent tasks, MCP and REST all enter the
   same Core dispatch boundary. Transport adapters may authenticate and
   present approval UI; they do not execute a tool themselves.
5. **Exact replay.** After approval, Core replays the stored canonical
   arguments, not arguments supplied again by the browser or model. The
   approval is consumed once immediately before the same call is dispatched.
6. **Honest migration.** Legacy permission flags remain a compatibility
   mechanism only during migration. They cannot independently override a
   PDP denial or create a human approval record.

## 3. Implementation sequence

### Step A — Core identity context

- Add an immutable Core execution-principal context with principal ID, role,
  verified scopes, permitted workspaces, registered/approved workspace roots,
  execution enablement and authentication source.
- External REST/MCP dispatch binds the verified `Principal` object, not
  `actor_id` copied from a request.
- Local UI chat and approval routes bind a local operator principal only after
  the existing same-origin loopback/Tailscale origin check succeeds.
- The command API ignores body-supplied actor identity for policy decisions.
- Agent-task execution preserves the originating authenticated principal
  through each step; it never fabricates an operator principal.

### Step B — Canonical approval lifecycle

- Migrate the Core approval table additively with `approved_by`, `channel`,
  `approved_at` and an explicit approved/denied state.
- Add a Core-only approval transition that requires a trusted human-approval
  context and records the actor/channel before an approval can be consumed.
- Make consumption reject pending, denied, expired, replayed or mismatched
  records; return approver/channel evidence only after successful consumption.
- Preserve existing bearer-ID hashing, digest binding, TTL limits, transaction
  locking and redacted audit events.
- Migrate the agent approval queue to store a Core-issued approval reference
  and canonical action binding. The process-local map may hold UI correlation
  metadata temporarily, but it is not the authority.
- The approval endpoint marks the exact Core record approved, then invokes the
  same canonical dispatcher with the stored action. It does not directly
  invoke `loop.invoke()` under a separate permission grant.

### Step C — PDP composition and canonical dispatcher

- Build one Core-owned PDP instance with trusted principal resolver,
  Core approval consumer and mandatory Core audit sink.
- Add an explicit, reviewable mapping from registered capability metadata to
  Layer 8 action classes. Unknown or unclassified capabilities are denied.
- Evaluate after schema validation and availability checks, but before any
  side effect. The PDP decision and policy digest are attached to the
  execution receipt.
- Put the enforcement hook at the shared L6 dispatch boundary used by both
  `LlmToolLoop.chat()` and `LlmToolLoop.invoke()`; do not bolt on a second
  command executor.
- Preserve read-only behavior where the verified principal has the required
  read scope. Missing identity must not be silently replaced with an operator.

### Step D — Remove the parallel agent approval path

- Replace `_AGENT_TOOL_APPROVALS` as authority with Core approval records.
- Keep the original call payload in Core/task-owned storage or bind its digest
  and retrieve the canonical payload by approval reference.
- Approve/deny is auditable; denial is terminal and visible.
- Expiry and restart leave no executable pending permission grant.
- Approval replay tests prove that changing one argument, target, workspace,
  principal or tool invalidates the approval.

### Step E — Acceptance

- Principal spoofing: body actor, tool args, external collaborator and agent
  claims cannot become operator identity.
- Approval: pending cannot execute; denied/expired cannot execute; wrong
  approver/channel cannot approve; altered action cannot consume; replay fails.
- Dispatcher: chat, direct invoke, task and MCP routes all hit the same PDP.
- Bypass: direct calls to the old permission manager or in-memory queue cannot
  authorize a mutation outside the PDP.
- Audit: every decision and side effect carries one trace ID and a redacted
  policy/approval receipt; audit admission failure blocks execution.
- Run the targeted Layer 8, approval, tool-loop, task-control, external facade,
  MCP desktop and command-surface regression suites.
- Do not restart any running service as part of source-level implementation.

## 4. Scope boundaries and safety

- D: drive only for edits, tests, temporary files and artifacts.
- Preserve every pre-existing dirty/untracked file. No reset, clean, stash,
  checkout-discard, staging, commit or push.
- Do not read, print or modify secrets, tokens, .env files, broker credentials
  or production approval records.
- No service restarts, system-wide changes, firewall/tunnel changes or live
  trading.
- Do not claim global enforcement until the full route matrix passes and the
  running Core process is verified against the new source revision.
- If a legacy path cannot be given a trustworthy principal, it must remain
  read-only or fail closed for mutation until its identity boundary is fixed.

## 5. First implementation increment

Start with Step B's additive Core approval lifecycle and its tests, then connect
the existing local agent approval endpoint to that lifecycle. In parallel,
build the principal-context composition for authenticated external callers.
Only after those contracts are verified should the PDP be wired into the
shared L6 dispatcher. This avoids activating a global veto with fabricated
identity or a false-positive approval consumer.
