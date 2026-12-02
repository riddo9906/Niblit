# ADR R27 — External capability gateway over the existing Core authority

- Status: Accepted and implemented (2026-11-29)
- Supersedes: none
- Related: `docs/architecture/ADR_20261128B_LEAN_ANALYSIS_INTERFACE.md`,
  `docs/R26D_B13_GOVERNED_LEAN_CAPABILITY.md`

## Context

Niblit must be usable by external intelligence systems (ChatGPT, Freebuff, scripts)
without becoming a second platform or giving a model unrestricted machine access.
The repository already owned: a persistent capability registry, one governed tool
loop, a schema validator, a permission manager, a durable task engine, one-time
approvals, telemetry, a workspace registry and a first-party MCP *server*
(`repository_server.py`) plus an outbound MCP *client* bridge.

The gap was inbound governance: a way for an external client to reach Niblit's own
capabilities under Niblit's identity, workspace, approval and audit rules.

## Decision

1. **One facade.** `modules/external_capability_facade.py` is the only place an
   external request is authorised and dispatched. It calls
   `core_tool_runtime.execute_governed_command`, i.e. the same path the Command
   workspace and the LLM tool loop use.
2. **Two adapters, no logic.** `modules/external_api.py` (FastAPI, `/v1/external`)
   and `modules/mcp_servers/niblit_gateway_server.py` (official MCP SDK,
   Streamable HTTP + stdio) are transports. The MCP gateway forwards the caller's
   verified bearer credential to Core's REST boundary so the two transports
   cannot diverge in policy or result shape.
3. **Explicit export policy.** `config/external_exposure.json` is the closed list
   of externally visible capabilities. The facade reconciles it with live Core
   metadata on every call; a drift makes a tool unavailable (`policy_mismatch`)
   instead of silently differing.
4. **Registry gains an export view, not a second registry.**
   `capability_registry` adds an `external_exposure` table plus
   `sync_external_exposure`/`record_audit`, so the Capabilities workspace shows the
   export surface next to the import surface and external calls land in the
   existing audit tables.
5. **Identity is verified, never supplied.** `modules/external_identity.py`
   validates a bearer credential (issuer, audience, signature, expiry, lifetime)
   and returns a `Principal`. Effective scopes are the intersection of the token's
   scopes and the principal's maximum. Tool arguments cannot carry identity.
6. **Approval stays human.** Tools marked `approval: "operator"` require the
   `niblit.approve` scope; task `authorize`/`approve`/`run` are operator-only; task
   steps may only name exposed capabilities.
7. **Managed lifecycle.** The gateway is a descriptor-declared managed service
   (`mcp_gateway`, port 8794, `depends_on: core`) supervised by the existing
   runtime script; it starts fail-closed without a signing key.

## Consequences

Positive:

- External clients inherit every existing governance property for free (schema
  validation, permission actions, availability probes, workspace policy, audit).
- MCP/REST parity is structural, not maintained by discipline.
- No new process owns intelligence; stopping the gateway disconnects clients
  without affecting Core, trading or inference.
- A capability added to the export policy is immediately discoverable with its
  real schema.

Negative / accepted:

- One extra HTTP hop from the gateway to Core (measured 1–10 s per call for
  capability-heavy operations, dominated by the operation itself).
- The first external call on a fresh Core builds the governed loop
  (observed 15–28 s cold); later calls are fast.
- The identity scheme is bearer-based without dynamic client registration or an
  OAuth authorization server, so ChatGPT's OAuth connection is not complete.
- Exposure is code/config reviewed, not dynamically publishable by a non-operator.

## Alternatives rejected

- *A separate MCP service with its own registry/executor*: would create a second
  authority and drift; rejected by the master directive.
- *Exposing Core's `/api/commands/execute` directly*: no credential, no workspace
  scoping, no approval policy at that boundary; it is a cockpit route.
- *Model-supplied actor/role fields*: trivially spoofable; identity must come from
  the credential.
- *A bespoke JSON-RPC implementation*: the official SDK already implements
  transports, session handling and protected-resource auth correctly.
