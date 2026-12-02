# R27 — External Integration Architecture

Status: implemented and runtime-verified on the live desktop runtime, 2026-11-29.
Scope: inbound MCP and REST access to Niblit capabilities by ChatGPT, Freebuff and
other authorised clients. Outbound MCP (Niblit calling external servers) is unchanged.

## 1. The rule

**Niblit owns its capabilities. MCP and REST are interfaces to them, not alternative
authorities.** Concretely:

* one capability authority — `modules/capability_registry.py` plus the governed
  `LlmToolLoop` in `modules/core_tool_runtime.py`;
* one execution path — `core_tool_runtime.execute_governed_command`;
* one identity authority — `modules/external_identity.py` decides who is calling;
* one approval authority — the human operator, expressed as the `niblit.approve`
  scope and enforced by the facade and the task engine;
* no second Core, task engine, permission store, event bus or supervisor was added.

## 2. Components

| Component | Role | New? |
|---|---|---|
| `modules/external_identity.py` | Verifies bearer credentials; resolves a `Principal` (role, scopes, workspaces) from `config/external_principals.json` | new |
| `modules/external_capability_facade.py` | Applies exposure policy, role/scope/workspace checks, approval policy, idempotency, audit; dispatches to Core | new |
| `modules/external_api.py` | Versioned REST adapter mounted at `/v1/external` | new |
| `modules/mcp_servers/niblit_gateway_server.py` | MCP (Streamable HTTP + stdio) adapter using the official SDK | new |
| `modules/external_oauth.py` | OAuth 2.1 authorization server for the gateway (SDK provider): metadata, DCR, PKCE, token, refresh, revoke, operator consent | new |
| `modules/mcp_gateway_app.py` | ASGI entry point for the managed runtime | new |
| `config/external_exposure.json` | The complete external tool surface (closed) | new |
| `config/external_principals.json` | Principals, roles and maximum scopes (no secrets) | new |
| `modules/capability_registry.py` | Extended with `external_exposure` (export view), `record_audit`, `sync_external_exposure` | extended |
| `modules/agent_task_engine.py` | Reused unchanged for durable external tasks | reused |
| `modules/telemetry.py` | Reused for spans and W3C propagation | reused |
| `scripts/niblit-runtime.ps1` + `config/runtime.r23.json` | Gateway registered as an optional managed service on 8794 | extended |

## 3. Request flow

```text
Freebuff / ChatGPT / script
        |  MCP (Streamable HTTP, bearer)      |  REST (bearer)
        v                                     v
  niblit_gateway_server (:8794/mcp)     external_api (/v1/external)
        |  forwards the caller's own token    |
        +------------------+------------------+
                           v
              CapabilityFacade (in Core)
   expose? -> role -> scope -> approval -> workspace -> available?
                           v
      core_tool_runtime.execute_governed_command
                           v
   LlmToolLoop.invoke  (schema + permission + dispatch)
                           v
   existing subsystem: Lean client, repository MCP server,
   knowledge DB, task engine, control plane probes
                           v
          capability registry execution_records + audit_events
```

The MCP gateway owns no capability logic and executes nothing itself: every tool
forwards the caller's verified credential to Core's `/v1/external/invoke`. That is
deliberate — MCP and REST therefore cannot drift in policy, because they converge
on the same facade call. It also means the gateway process never needs a
`NiblitCore` instance.

## 4. Capability exposure

`config/external_exposure.json` is the closed export list (15 tools). Each entry
names a canonical `niblit.*` capability id and either a governed command or a
Core-owned read projection. On every call the facade reconciles the declared
policy with live Core metadata:

* governed command missing → `governed_command_not_registered` (unavailable);
* declared `side_effect_level` / `requires_authorization` differ from Core →
  `policy_mismatch` (unavailable, never advertised as executable);
* capability unavailable → `capability_unavailable`.

Discovery (`GET /v1/external/capabilities`) returns only tools whose role, scope
and current executability permit that principal, and includes the real input
schema taken from the governed loop.

## 5. Task steps

External task steps may only name an exposed capability. A client cannot submit
`workspace_write`, `desktop_run_command` or any other governed command that is not
in the export list; that is refused as "not exposed to external clients". This
closes the escalation path where a client smuggles a privileged command into a
task plan.

Task ownership is recorded by the facade (`external_task_owners`), because the
existing task ledger has no owner column and adding one would change another
owner's schema. Owners may read, pause and cancel their own tasks. Authorise,
approve, run and resume are operator-only, so an agent cannot approve its own work.

## 6. Observability

Every call gets `request_id` (client-supplied `X-Request-Id` or generated), a W3C
`trace_id` from `modules/telemetry`, and a record in Core's existing
`execution_records` and `audit_events` tables via the capability registry, plus a
local `external_audit` mirror used for the `/v1/external/calls` projection. No
token, body or secret is written.

Trace propagation into Lean and Cloud is inherited from the existing telemetry
module. A real OTLP collector receipt is **not** proven here; see
`docs/R27_TEST_AND_ACCEPTANCE_MATRIX.md` and the open B15 item.

## 7. What was deliberately not built

* the OAuth authorization server is the gateway itself and is **local**: it
  serves RFC 8414/7591/PKCE/7009 through the SDK, but every issue resolves to one
  configured subject after the operator approves at `/consent`
  (`docs/R27_OAUTH_AUTHORIZATION_SERVER.md`). No user directory, no login page;
* no public exposure, tunnel or reverse proxy;
* no document store, build profile or shell tool — no governed authority exists
  for them, so they are not exposed rather than faked;
* no second MCP "export registry": exposure is a table in the existing registry.
