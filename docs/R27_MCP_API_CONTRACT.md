# R27 — MCP API Contract

Server: `niblit` (id `mcp.niblit.gateway`, version 1.0.0)
Transport: MCP Streamable HTTP at `http://127.0.0.1:8794/mcp` (loopback only);
stdio for a local client.
SDK: official Python SDK `mcp` 2.3.0 (`MCPServer`, v2 API). Protocol negotiated
live: **2025-11-25**.
Health: `GET http://127.0.0.1:8794/healthz` (unauthenticated, no secrets).

## Authentication

Every request needs `Authorization: Bearer <token>`. Two credential sources are
accepted by the same verifier:

1. an **OAuth 2.1 access token** (`niblit_at_…`) issued by this gateway's own
   authorization server after the operator consents — see
   `docs/R27_OAUTH_AUTHORIZATION_SERVER.md`;
2. a **Niblit credential** (JWT or opaque service token) for Freebuff and operator
   tooling.

Without a credential: `401` with
`WWW-Authenticate: Bearer error="invalid_token", error_description="Authentication required", resource_metadata="http://127.0.0.1:8794/.well-known/oauth-protected-resource"`.

OAuth surface served beside `/mcp`:

| Path | Purpose |
|---|---|
| `/.well-known/oauth-authorization-server` | RFC 8414 metadata |
| `/.well-known/oauth-protected-resource` | RFC 9728 resource metadata |
| `POST /register` | dynamic client registration (https or loopback http redirect URIs) |
| `GET /authorize` | authorization request, PKCE S256 required |
| `GET`/`POST /consent` | operator consent (consent code or operator bearer token) |
| `POST /token` | `authorization_code` and `refresh_token` |
| `POST /revoke` | RFC 7009 revocation |

* Token rules, scopes and principals: `docs/R27_EXTERNAL_INTEGRATION_SECURITY_MODEL.md`.
* Tool arguments never carry identity. There is no `actor_id`, `role`, `approved`
  or `permission` parameter on any tool.
* An OAuth token is exchanged inside the gateway for a 120-second Niblit token
  before Core is called; the client's token is never forwarded.

## Limits

Tool calls are counted once, in Core, so the MCP transport cannot exceed a
principal's allowance by going through the gateway instead of REST: the same
per-principal minute window applies per request and the daily quota is charged in
units — each tool's `quota_weight` from `config/external_exposure.json`
(`niblit_search_research` 20, `niblit_analyse_market` 5,
`niblit_inspect_repository` 2, everything else 1) — surfacing as a tool error
(`isError: true`) with `reason_code` `rate_limited` or `quota_exceeded` and
`retry_after_seconds`. The gateway's own authorization endpoints (`/authorize`,
`/token`, `/register`, `/revoke`, `/consent`) never reach Core, so they carry a
separate per-client window (`NIBLIT_MCP_RATE_LIMIT_PER_MINUTE`, default 120) and
answer `429` with `Retry-After`.

## Result semantics

A success returns the governed envelope as structured content:

```json
{
  "ok": true,
  "status": "success",
  "capability_id": "niblit.market.analyse",
  "tool_name": "niblit_analyse_market",
  "version": "1.0.0",
  "authority": "evidence_only",
  "principal_id": "freebuff.engineering_operator",
  "workspace_id": "market",
  "request_id": "…",
  "trace_id": "…",
  "audit_recorded": true,
  "result": { },
  "governance": {
    "schema_validated": true,
    "executor": "core_tool_runtime.execute_governed_command",
    "governed_command": "run_lean_analysis",
    "approval_required": false,
    "dispatch_path": "identical to the LLM tool loop"
  }
}
```

A refusal raises an MCP tool error (`isError: true`) whose message is a JSON object:

```json
{"ok": false, "status": "denied", "reason_code": "role_not_permitted",
 "capability_id": "niblit.repository.inspect", "http_status": 403,
 "request_id": "…", "error": "role 'niblit.external_agent' may not call niblit_inspect_repository"}
```

Error codes are stable: `authentication_required`, `identity_not_configured`,
`role_not_permitted`, `scope_not_granted`, `approval_required`,
`workspace_not_permitted`, `unknown_tool`, `governed_command_not_registered`,
`capability_unavailable`, `schema_rejected`, `core_unreachable`,
`idempotency_conflict`, `idempotency_in_progress`, `task_not_found`, `not_task_owner`.

## Tool catalogue (15)

Read-only:

| Tool | Canonical capability | Notes |
|---|---|---|
| `niblit_system_status` | `niblit.system.status` | governed `status` |
| `niblit_list_capabilities` | `niblit.capabilities.list` | governed `runtime_capabilities` |
| `niblit_list_workspaces` | `niblit.workspaces.list` | workspace registry projection, filtered by principal |
| `niblit_search_memory` | `niblit.memory.search` | governed `memory` |
| `niblit_search_skills` | `niblit.skills.search` | governed `search_skills` |
| `niblit_analyse_market` | `niblit.market.analyse` | governed `run_lean_analysis`; authority `evidence_only` |
| `niblit_inspect_repository` | `niblit.repository.inspect` | governed `mcp_repository_inspect_repository` |
| `niblit_list_repositories` | `niblit.repository.list` | governed `mcp_repository_list_repositories` |
| `niblit_security_status` | `niblit.security.status` | redacted posture projection |
| `niblit_get_task` | `niblit.tasks.get` | task engine; owner or operator |

Policy-gated / state-changing:

| Tool | Canonical capability | Approval |
|---|---|---|
| `niblit_search_research` | `niblit.research.search` | `approval: operator` (mutation; may persist promoted knowledge) |
| `niblit_create_task` | `niblit.tasks.create` | none; plan only, nothing executes |
| `niblit_request_engineering_change` | `niblit.engineering.request` | `approval: operator` |
| `niblit_pause_task` | `niblit.tasks.pause` | owner or operator |
| `niblit_cancel_task` | `niblit.tasks.cancel` | owner or operator |

`niblit_search_research` is described as a mutation because the live Core
capability is classified `side_effect_level: mutation`; the exposure policy is
reconciled against Core and a mismatch makes the tool unavailable rather than
silently differing.

## Not exposed

`shell.exec`, PowerShell/CMD, arbitrary filesystem write/delete, credential or
secret access, arbitrary Python, admin, permission/auth configuration, deployment,
and any broker order placement. `niblit_create_document`, `niblit_request_build`
and a document search tool are absent because no governed authority exists for
them.

## Task lifecycle

`niblit_create_task` creates a durable plan (`RECEIVED → UNDERSTOOD → PLANNED`).
A caller may retrieve, pause or cancel what it owns. `authorize`, `approve`, `run`
and `resume` are operator-only: an external agent cannot approve or run its own
work. Steps must name an exposed capability, so a privileged governed command
cannot be smuggled into a plan.

## Health and identity

`/healthz` reports `status`, `identity_configured`, `issuer`, `audience`, and
`core.reachable` with the Core URL. It never reports a token or key.
