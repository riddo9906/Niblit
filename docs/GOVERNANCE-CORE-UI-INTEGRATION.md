# Core Operator UI — Durable Governance Integration

## Scope and activation

This integration is opt-in. It is activated only when the Core process starts with
`NIBLIT_DURABLE_GOVERNANCE_ENABLED=1` (also accepts `true`, `yes`, or `on`).
Unset/false is the default: `get_configured_adapter()` returns `None` without
constructing the adapter or opening the durable SQLite ledger. The already-running
Core process does not load this code until a separately approved restart.

The configured ledger remains on D:
`D:\\NiblitAIOS\\data\\governed-workflows\\governed-ledger.sqlite3`.
No credentials, approval bearer IDs, raw command text, or raw argument values
are copied into the durable audit. The binding stores the command label and a
SHA-256 digest of the full invocation.

## Actual Core UI seam

The existing operator surface is
`POST /api/commands/operator/execute` in `server.py`, delegated to
`modules.operator_commands.execute_operator_command`. Its pre-existing
confirmation check (`confirmed is True`), command classification, and
permission checks all run before the new integration hook. The HTTP route now
also requires the trusted local/Tailscale operator UI origin when a caller
submits `confirmed=true`; a JSON boolean alone is not confirmation. The
origin helper binds Origin hostname to Host hostname (with loopback aliases
normalized), accepts only HTTP(S)/Tauri schemes, and uses the actual ASGI peer
address rather than trusting forwarded headers. This is network-origin
validation, not a substitute for user authentication; do not expose the route
through an untrusted reverse proxy or public ingress.

After these checks, mutating operator commands consult
`modules.governance_core_integration.get_configured_adapter()`. If disabled,
the legacy command path is unchanged. If enabled, Core:

1. refuses an unconfirmed action, the protected position `622748453`, and
   trading-risk commands (no trading dispatch is authorized by this seam);
2. issues a short-lived, digest-bound approval through the existing
   `modules.approval_authority` (still the sole authority);
3. mirrors that already-issued Core approval using the
   `core_operator_ui` channel;
4. consumes Core authority first and the durable mirror second; and
5. allows the original handler to run only after both stores report successful
   consumption.

Any issue, mirror, digest, or consumption failure returns an authorization
refusal before the original handler is invoked. This is intentionally not a
distributed transaction: if Core consumption succeeds but durable consumption
fails, Core authority remains consumed and execution stops (fail-closed).

## MCP isolation

The MCP Gateway OAuth consent form is not a Core mutation approval. MCP
desktop-tool consumers continue to use the Core approval authority directly;
they do not import this module and cannot call the operator-only mirror seam.
The durable operator-command bridge is not a claim that all MCP mutation
families have been migrated to the durable ledger.

## Trading posture

This integration reports paper as the backend default and never dispatches an
order. Trading-risk commands are refused by this seam pending a separately
reviewed demo-dispatch contract. Position `622748453` is explicitly excluded.
Live trading is not enabled by this change.

## Concurrency and storage

The adapter serializes mirror/consume sequences with a re-entrant lock. Python
`threading.RLock` supports re-entry by the owning thread and context-managed
acquisition. SQLite WAL permits readers and a writer to proceed concurrently,
while still serializing writers; the ledger also uses explicit write
transactions and append-only hash-chained audit receipts.

References:
- Python threading: https://docs.python.org/3/library/threading.html
- SQLite WAL: https://www.sqlite.org/wal.html
- MCP authorization (2026-07-28): https://modelcontextprotocol.io/specification/2026-07-28/basic/authorization

## Tests

Run from the Core repository:

```powershell
python -B -m pytest -p no:cacheprovider --basetemp='D:\\NiblitAIOS\\integrations\\freebuff\\test-artifacts\\pytest-governed-gguf' tests\\test_governance_durable_adapter.py tests\\test_governance_core_integration.py tests\\test_operator_commands.py -q
```

The tests use temporary D: SQLite databases. They do not alter the production
durable ledger or require a live Core restart.

## Digest-bound task control (2026-12-03)

The direct Core task-control route is wired through the existing Core
approval authority and the signed Android/Tailscale remote-operator bridge.
The route no longer treats loopback access, a control bearer token, or a
caller-supplied `confirmed=true` field as operator approval.

For authorize, approve, run and resume, the route uses a two-phase protocol:
1. The first request creates a short-lived Android P-256 challenge. The signed
   challenge payload binds `principal_id=core.operator.ui`,
   `tool_name=agent_task.control`, the D: workspace root, action scope, and the
   complete task binding. The task binding includes task ID, action, step index,
   capability, tool name, workspace ID, step state, approval-consumption state,
   and SHA-256 of canonical JSON arguments.
2. Core stores a pending challenge binding to the task ID, current binding
   digest, action/step, expiry, verified operator login and Tailscale node.
   The challenge callback refuses mismatched identity, scope, workspace or
   digest. The bridge verifies the signature against the enrolled P-256 public
   key and resolves the actual peer node through the server-side Tailscale
   LocalAPI WhoIs callback. The task-control bridge does not accept synthetic
   Serve user identities as a substitute for the enrolled device node.
3. The response request must present the matching challenge ID, decision and
   signature. Core reloads the task and recomputes its binding before accepting
   the signed response. Challenges are single-use and expire; pending task
   challenge state is process-local and is invalidated by a Core restart.
4. Only after the signed assertion passes does Core compute the canonical
   approval digest, issue the short-lived Core receipt, verify the digest, and
   consume it through `approval_authority.consume_approval`. If the durable
   adapter is enabled, its mirror must also consume successfully.
5. A redacted task event records the consumed digest before task state changes.
   Raw approval IDs and raw step arguments are not copied into the event.
6. Each mutating or unclassified step requires its own step approval. The task
   engine retains the historical approved flag and separately tracks
   `approval_consumed`; interrupted mutations become uncertain and require a
   fresh approval.

`build_task_remote_operator_bridge` is an explicit host-provisioning seam. It
requires the host to supply the D:-resident enrolled public-key registry, a
real private challenge-delivery callback, an allowed-login set, and a
server-side LocalAPI WhoIs callback that resolves the actual Android peer node.
Core does not silently invent these dependencies. Until the host installs this
bridge in the Core process, sensitive task-control actions fail closed with
HTTP 503; `confirmed=true` alone cannot authorize them. The current source
integration and tests do not claim that a production Android transport, key
enrollment, LocalAPI client or running Core process has been provisioned.

The direct task-control route is not an MCP collaborator capability. External
Gemini and Freebuff principals can propose and inspect tasks but cannot
authorize, approve, run or resume them. Do not expose the route through public
reverse proxy or Funnel. The acceptance test exercises the signed challenge
verifier with a test-only P-256 key and fake in-process delivery callback, then
uses a fake dry-run dispatcher reporting `mutated=false`; it does not perform a
real file write or live command execution. Core service restart is not part of
the source-only integration.
