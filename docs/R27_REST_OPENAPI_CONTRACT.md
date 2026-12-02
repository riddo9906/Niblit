# R27 — REST / OpenAPI Contract

Base: `http://127.0.0.1:8801/v1/external`
OpenAPI: `modules.external_api.external_openapi(app)` returns an OpenAPI **3.1.0**
document restricted to `/v1/external/*`, with a `bearerAuth` security scheme.
Every route requires `Authorization: Bearer <token>`.

The prefix is `/v1/external` rather than `/v1` because Core already serves
`GET /v1/capabilities` as the Desktop capability envelope; the directive allows
route adaptation to the existing API structure.

## Routes

| Method | Path | Purpose |
|---|---|---|
| GET | `/health` | connector readiness, verified principal, tool counts |
| GET | `/capabilities` | tools this principal may execute, with schemas |
| GET | `/workspaces` | permitted workspaces with observed availability |
| GET | `/security/status` | redacted posture (identity, telemetry, services) |
| GET | `/system/status` | governed system status |
| POST | `/invoke` | invoke one tool or capability |
| POST | `/market/analyse` | governed Lean analysis (evidence only) |
| POST | `/memory/search` | governed memory read |
| POST | `/research/search` | governed research cycle (operator approval) |
| GET | `/tasks` | tasks owned by the caller (all tasks for the operator) |
| POST | `/tasks` | create a durable task proposal |
| GET | `/tasks/{task_id}` | task state and steps |
| POST | `/tasks/{task_id}/control` | `authorize`/`approve`/`run`/`resume` (operator) or `pause`/`cancel` (owner) |
| GET | `/calls` | recent external calls and outcome counts |
| GET | `/openapi.json` | OpenAPI 3.1 document for `/v1/external`, with every tool's argument schema |

`POST /invoke` body (closed schema, `extra="forbid"`):

```json
{"tool": "niblit_system_status", "arguments": {}, "workspace_id": "chat"}
```

Exactly one of `tool` / `capability_id` is required. `Idempotency-Key` applies to
mutations.

`GET /openapi.json` returns the OpenAPI 3.1 document restricted to `/v1/external`
(bearer authentication required). `x-niblit-tools` lists every exposed tool with
the `input_schema` Core itself validates against, so a generated client sees the
same argument contract the MCP gateway publishes. `tests/test_external_tool_surface_r27.py`
asserts that the exposure config, Core's captured governed metadata, the gateway
signatures and this document stay identical.

## Errors

RFC 9457 problem details, `Content-Type: application/problem+json`:

```json
{
  "type": "https://niblit.local/problems/role_not_permitted",
  "title": "role not permitted",
  "status": 403,
  "detail": "role 'niblit.external_agent' may not call niblit_inspect_repository",
  "code": "role_not_permitted",
  "request_id": "…",
  "execution_status": "denied",
  "capability_id": "niblit.repository.inspect",
  "tool_name": "niblit_inspect_repository",
  "trace_id": "…",
  "audit_recorded": false,
  "governance": {"executor": "core_tool_runtime.execute_governed_command", "…": "…"}
}
```

`status` is the HTTP status (RFC 9457); the capability outcome is
`execution_status`.

| Condition | Status | `code` |
|---|---|---|
| no/invalid/expired credential, wrong issuer/audience, unknown or disabled principal | 401/403 | `authentication_required`, `malformed_credential`, `credential_expired`, `invalid_signature`, `invalid_issuer`, `invalid_audience`, `unknown_principal`, `principal_disabled` |
| verifier not configured | 503 | `identity_not_configured` |
| role / scope / approval / workspace refusal | 403 / 409 | `role_not_permitted`, `scope_not_granted`, `approval_required`, `workspace_not_permitted` |
| unknown tool | 403 | `unknown_tool` |
| capability missing or unavailable | 503 | `governed_command_not_registered`, `capability_unavailable` |
| schema rejection from Core | 400 | `schema_rejected` |
| idempotency key reused with different content | 409 | `idempotency_conflict` |
| idempotency key still executing from a concurrent request | 409 | `idempotency_in_progress` |
| unknown top-level body field | 422 | FastAPI `extra_forbidden` |
| foreign `Origin` on a mutation | 403 | `origin_refused` |
| body over limit | 413 | `request_too_large` |
| capability timeout | 504 | `capability_timeout` (+ `uncertain_execution`) |
| per-principal rate limit (minute window) | 429 | `rate_limited` (+ `Retry-After`) |
| per-principal daily quota (charged in tool-weight units) | 429 | `quota_exceeded` (+ `Retry-After`, `window`, `limit`, `used`) |

A timeout is reported as a timeout. For a mutation the response sets
`uncertain_execution: true` and says that re-querying state is required; a timeout
is never described as "did not happen".

## Example

```bash
TOKEN=…   # short-lived token minted for a configured principal
curl -sS http://127.0.0.1:8801/v1/external/system/status \
  -H "Authorization: Bearer $TOKEN" | jq '.ok, .result'
```

Response headers include `X-Request-Id`; a client-supplied `X-Request-Id` is
honoured (bounded to 128 chars) and echoed into the audit record.
