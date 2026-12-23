# R27 — Governed External Integration: final report

Date 2026-11-29. Nothing was committed, staged, pushed, deployed or published.

## 1. Baseline and preservation

| Repository | HEAD | Branch | Dirty/untracked at start | Now |
|---|---|---|---|---|
| Core | `9057d05` | `fix/exness-demo-readiness-20261118` | 121 dirty, 93 untracked | 136 entries (+ new R27 files) |
| Cloud | `5a3f203` | `main` | 25 | 25 |
| UI | `473b382` | `main` | 44 | 44 |
| Lean | `cc56727` | `master` | 17 | 17 |

No reset, clean, stash, checkout, mass replacement or discard. Existing runtime
services were restarted only where required to load new Core code
(`niblit-runtime.ps1 restart core`, three times); no trading, broker, inference,
Qdrant or Cloud process was restarted.

## 2. Architecture decision

One Core-owned facade (`modules/external_capability_facade.py`) dispatching through
`core_tool_runtime.execute_governed_command`, with two thin adapters — MCP
(`niblit_gateway_server.py`) and REST (`external_api.py`). The MCP gateway forwards
the caller's verified token to Core, so the transports share every policy decision.
See `docs/architecture/ADR_R27_EXTERNAL_CAPABILITY_GATEWAY.md`.

## 3. Files changed (Core only; Cloud, UI, Lean untouched)

New: `modules/external_identity.py`, `modules/external_capability_facade.py`,
`modules/external_api.py`, `modules/mcp_gateway_app.py`,
`modules/mcp_servers/niblit_gateway_server.py`, `config/external_principals.json`,
`config/external_exposure.json`, `tests/test_external_integration_r27.py`,
`scripts/r27_live_evidence.py`, nine documents under `docs/`.

Extended: `server.py` (one router mount), `modules/capability_registry.py`
(export view + audit — that module is itself still untracked from R23),
`config/runtime.r23.json` (gateway service + dependency; file also untracked from R23).

Outside repositories: `D:/NiblitAIOS/secrets/external-jwt.secret` (signing key, never
printed), `D:/NiblitAIOS/r27-evidence/` (evidence).

## 4. Reused components

Capability registry, governed tool loop and its schema validator, permission
manager, task engine, workspace registry, telemetry, managed supervisor and runtime
doctor, the official MCP SDK, the existing repository MCP server, and the governed
`run_lean_analysis` capability from B13.

## 5. New components and why

* identity module — there was no inbound principal model; Cloud's service token is
  not an external-user identity and was not reused;
* capability facade — the single place where external authorisation converges;
* two adapters — MCP and REST, no execution logic;
* exposure policy + principals policy — explicit, reviewable, closed;
* registry export view — so the one capability authority also describes exports;
* gateway service descriptor — so the gateway is supervised, not a sidecar.

## 6. Authentication and roles

Bearer JWT (HS256 by default; RS/ES configurable) with exact issuer + audience,
signature, expiry, nbf/iat and a 3600 s lifetime cap, plus opaque service tokens
compared in constant time. Fail-closed `503 identity_not_configured` without a
verifier. Effective scopes = token scopes ∩ principal maximum; an empty scope claim
grants nothing. Principals: `human.operator` (`niblit.operator`, holds
`niblit.approve`), `freebuff.agent` (`niblit.external_agent`),
`freebuff.engineering_operator` (`niblit.engineering_operator`),
`chatgpt.user` (`niblit.external_agent`, read-only). Identity is never taken from
tool arguments; such fields are rejected with 422.

## 7. MCP endpoint

`http://127.0.0.1:8794/mcp`, Streamable HTTP, loopback-only, protocol 2025-11-25,
15 tools, stdio supported for local clients. `/healthz` reports identity readiness
and Core reachability. Unauthenticated requests get 401 with RFC 9728
`resource_metadata`.

## 8. REST endpoint and OpenAPI

`http://127.0.0.1:8801/v1/external/*`; OpenAPI 3.1.0 produced by
`modules.external_api.external_openapi(app)`; errors are RFC 9457 problem details
with stable codes.

## 9. Freebuff connection and actual results

Real authenticated REST and MCP calls were made from the Freebuff execution
environment against the running runtime: status, workspaces, capabilities,
repository list/inspect, memory search, Lean market analysis, task create/replay/
retrieve, approval gate, and a 15-tool MCP session with four successful calls.
Freebuff's own client-side MCP configuration location was not established, so no
client configuration entry is claimed as applied.

## 10. ChatGPT status

Not connected. No public HTTPS endpoint or Secure MCP Tunnel exists in this build,
and no OAuth 2.1 authorization server (DCR/PKCE, RFC 8414/7591) is implemented; the
gateway implements the protected-resource half only. Account eligibility for custom
MCP connectors was not verifiable here. See
`docs/R27_CHATGPT_CONNECTION_GUIDE.md`.

## 11. Capability list

15 tools: `niblit_system_status`, `niblit_list_capabilities`,
`niblit_list_workspaces`, `niblit_search_memory`, `niblit_search_skills`,
`niblit_search_research` (operator approval), `niblit_analyse_market`,
`niblit_inspect_repository`, `niblit_list_repositories`, `niblit_security_status`,
`niblit_get_task`, `niblit_create_task`, `niblit_request_engineering_change`
(operator approval), `niblit_pause_task`, `niblit_cancel_task`. No shell, filesystem
write, credential, admin, deployment or order tool exists.

## 12. Tests

`tests/test_external_integration_r27.py`: 50 passed, exit 0.
Regression (`test_capability_registry_r23`, `test_llm_tool_loop`,
`test_agent_task_engine`, `test_core_telemetry`,
`test_lean_analysis_capability`, `test_mcp_agent_bridge`): 74 passed, exit 0.
No test was modified or skipped.

## 13. Runtime verification

All managed services healthy with matching recorded/listener PIDs: cloud 8791,
lean 8792, lean_trading_runtime 8100 (`mode: paper`), core 8801, mcp_gateway 8794.
Doctor graph orders the gateway after Core. External surface returns 401 without a
credential; a real Lean analysis returned `bars_used: 120`, dataset digest
`499d927f1bb7…`, feature digest `83a00d7652ae…`, five algorithm versions and
`authority: evidence_only`.

## 14. Build artifact

No packaged installer was produced for R27. The deliverable is source plus the
managed service registration; the running gateway is PID 24808 with
`/healthz` reporting `niblit.mcp-gateway/1` v1.0.0.

## 15. Audit and trace evidence

94 `external.invoke` audit rows in `capability_registry.db` with timestamp,
outcome, request id, trace id, workspace, role and reason code; mirror in
`external_integration.sqlite3`; 15 exposure rows. W3C `trace_id` is returned on
every result and stored in audit. Cross-process collector receipt (B15) is not
proven.

## 16. Security limitations

Bearer-only (no DPoP/mTLS), in-process rate limiting, no approval-ID registry bound
to a payload hash across restarts, append-only SQLite audit (no external immutable
store), no OAuth authorization server, loopback-only ingress, and 15–28 s cold start
on the first call after a Core restart.

## 17. Known failures and unresolved work

* ChatGPT connection (above). * Freebuff client MCP configuration (above).
* MCP Inspector GUI not used; protocol verified with the official SDK client.
* B15 collector receipt not verified.
* Pre-existing unrelated failures: `tests/test_control_api.py`
  probe/health assumptions and `tests/test_command_runtime.py` (asserts 47 governed
  commands; live runtime has 132).
* No document store or build-profile tool, because no governed authority exists.

## 18. Rollback

Stop `mcp_gateway`; remove its descriptor block and the router mount if the REST
surface must also go; delete `external_integration.sqlite3` if desired (holds only
idempotency keys, ownership bindings, audit mirror); rotate
`external-jwt.secret` to invalidate all issued tokens. No data migration either way.
Detail: `docs/R27_RUNTIME_OPERATIONS.md`.

## 19. Next milestone

An OAuth 2.1 authorization server through the SDK's
`OAuthAuthorizationServerProvider`, a public HTTPS/Secure MCP Tunnel origin, and a
ChatGPT-specific principal test — then the actual ChatGPT connector workflow, plus
OTLP collector confirmation for B15.

---

## Amendment 2026-11-29 — OAuth 2.1 authorization server

Approved follow-up: implement the authorization server through the official SDK's
provider so ChatGPT's custom connector flow can complete, keeping existing bearer
validation for the resource-server side.

**Implemented**

* `modules/external_oauth.py` — `NiblitOAuthProvider`
  (`OAuthAuthorizationServerProvider`): client registry, pending consents,
  hashed codes, hashed access/refresh tokens with family revocation, operator
  approval/denial, scope clamping to the subject principal's ceiling, resource
  (RFC 8707) validation, and a `load_access_token` that first checks its own store
  and then falls back to `external_identity.authenticate` — the resource-server
  side still has exactly one verifier.
* `modules/external_identity.py` — `max_scopes()` and `principal_for()` so the AS
  applies the same principal policy as every other credential.
* `modules/mcp_servers/niblit_gateway_server.py` — the gateway now builds an
  `auth_server_provider` (SDK serves RFC 8414/7591/PKCE/7009), serves an operator
  `/consent` page, exchanges an OAuth access token for a 120-second Niblit token
  when calling Core, reports an `oauth` block on `/healthz`, and keeps a
  Niblit-credential-only verifier when OAuth is disabled.
* `scripts/r27_oauth_flow.py` — live end-to-end driver.
  `tests/test_external_oauth_r27.py` — 15 tests.
* `config/runtime.r23.json` — the gateway also receives `NIBLIT_EXTERNAL_CONSENT_CODE`
  from `D:/NiblitAIOS/secrets/mcp-consent.secret`.
* `docs/R27_OAUTH_AUTHORIZATION_SERVER.md`; the ChatGPT, security-model, MCP
  contract, architecture and runtime docs are amended above.

**Verified live** (`D:/NiblitAIOS/r27-evidence/oauth/oauth-flow-20261129-144014.json`,
`result: ok`): DCR 201 (public client), non-loopback http redirect 400, `/authorize`
302 → `/consent` with no code, wrong consent code 403, approval 302 → callback with
code and original state, `/token` 200 (`Bearer`, 3600 s, `niblit.read`, refresh),
code replay 400, `/mcp` with the OAuth token → 15 tools and a successful
`niblit_system_status`, refresh 200 with rotation and the old access token refused,
`/revoke` 200 and the revoked token refused.

**Tests**: `test_external_oauth_r27.py` + `test_external_integration_r27.py` → 65
passed (15 new, 50 unchanged); regression subset → 74 passed; the full live evidence
script still reports 11 denials, 9 successes, 15 MCP tools with Niblit JWTs.

**Still not done**: ChatGPT itself is not connected (no public HTTPS/tunnel and
plan eligibility unverified); the AS is local and single-subject (`chatgpt.user`);
the issuer is loopback http unless a deployment sets an https origin; no
introspection/9068 profile; no per-IP throttling on `/authorize` /`/register`.

**SDK compatibility workaround**: the SDK's `RevocationRequest` treats
`client_secret` as required, so the gateway's ASGI wrapper supplies an empty value
for `POST /revoke` when absent (RFC 7009 requires public-client revocation). No
other endpoint is touched, and confidential clients' secrets are still verified.

**Rollback for this amendment**: stop `mcp_gateway`, or set
`NIBLIT_EXTERNAL_OAUTH=off`, or delete `external_oauth.sqlite3` (clients, consents,
token digests) — `/mcp` keeps working with Niblit credentials. Nothing was
committed, staged, pushed or deployed.

---

## Amendment 2026-11-29 — predictable external latency (startup warm-up)

Follow-up: the first external call after a Core restart cost 15–28 s because the
governed tool loop was built on demand. Fixed and re-measured.

**What changed**

* `server.py` — `start_external_warmup()` in a daemon thread builds Core, the
  governed tool loop and the reconciled view, then prints one
  `[warmup] external surface ready in …ms` line (root logging is WARNING in this
  runtime, so stdout is the operator-visible channel). It is skipped under pytest
  and with `NIBLIT_EXTERNAL_WARMUP=0`; a failure is logged, never raised. Since
  2026-12-21 it is opt-in only (`NIBLIT_EXTERNAL_WARMUP=1`); see the update below.
* `modules/external_capability_facade.py` — `warmup()` / `warmup_state()`;
  the live governed view is memoised for `NIBLIT_EXTERNAL_RECONCILE_TTL` seconds
  (default 10) with stale-while-revalidate: past the TTL a read answers from the
  cache immediately and a single-flight background thread rebuilds it. `invalidate()`
  drops it explicitly.
* `modules/external_api.py` — `/v1/external/health` reports `warmup.state`,
  `stages` and `total_ms`.
* `scripts/r27_measure_latency.py` — cold/warm measurement (waits for the warm-up,
  then times four discovery reads and one capability call, three rounds).
* Tests: 5 new (TTL parsing, cache hit + invalidate, stale-while-revalidate,
  warm-up stages, warm-up failure recorded not raised).

**Measured (same machine, same endpoints, `r27-evidence/latency/`)**

| Read after a Core restart | Before (`latency-baseline-cold-…`) | After (`latency-warmup-verified-…`) |
|---|---|---|
| first external call (`/v1/external/health`) | 19,726.6 ms | 514.7 ms |
| first `/v1/external/capabilities` | 27,180.0 ms | 277.4 ms |
| warm round of 5 calls | 22,291.1 ms | 344.1 ms |
| `/health` warm | 5,514.8 ms | 9.6 ms |
| `/capabilities` warm | 2,380.3 ms | 8.8 ms |
| `list_repositories` warm | 10,364.8 ms | 120.6 ms |

Warm-up stages on that restart: core 2,920 ms, governed loop 11,536 ms, reconciled
4,881 ms, 15 tools, total 19,338 ms — all before the first external request.

**Not removed** (measured, documented, out of scope of this change): the first
*execution* of a capability that starts a subsystem is still slow — `system_status`
17.4 s and `list_repositories` 6.9 s on their first call in a process, ~200 ms and
~120 ms afterwards. That is the capability's own cold start; hiding it would mean
executing capabilities at startup, which this build deliberately does not do.

**Tests**: `test_external_integration_r27.py` + `test_external_oauth_r27.py` → 70
passed. The live OAuth flow re-ran `result: ok` (15 tools) after the change, and
the managed runtime is healthy with matching PIDs. Nothing was committed, staged,
pushed or deployed.

**Rollback**: set `NIBLIT_EXTERNAL_WARMUP=0` and `NIBLIT_EXTERNAL_RECONCILE_TTL=0`
and restart Core — on-demand behaviour returns.

**Update 2026-12-21 (piece 4)**: startup warm-up is now off by default. Live
supervised Core logs measured 74,979.1 ms and 81,461.3 ms of warm-up work at
boot (governed loop 70–76 s). The heavy build now runs on demand on the first
external request; set `NIBLIT_EXTERNAL_WARMUP=1` only if boot pre-warm is wanted.

**Update 2026-12-23 (cold-start first-call fix)**: startup warm-up is on by
default again (`NIBLIT_EXTERNAL_WARMUP=0` opts out), single-flighted by
`CapabilityFacade`, and `/v1/external/invoke` waits for it before starting the
per-tool execution timeout (`NIBLIT_EXTERNAL_WARMUP_WAIT_SECONDS`, default 150 s;
expiry returns 503 `capability_warming_up`, not 504 `capability_timeout`).
Live proof: after Core PID 26208 restarted, the first Codex
`niblit_shared_edit` chat call began while warm-up was `running` and returned
HTTP 200 in 106.7 s with pending approval
`niblit-apr-7EhTNUtJGhaSU3OrpPMc-U0bNjLm-6mdTY97SFInx9o`; execution audit was
38 ms `allowed`/`approval_required`, `ROADMAP.md` SHA-256 stayed unchanged, and
the approval was denied with HTTP 200 (`executed=false`). Warm-up ready at
117,802.5 ms (core 21,683.3 ms, governed loop 84,010.8 ms, reconciled
12,108.4 ms, 65 tools).

## Amendment 2026-11-29 — review and simplification pass

A read-through of the facade, gateway and authorization server with fresh eyes.
Nothing was committed, staged, pushed or deployed. Single authority is unchanged:
one facade, one governed command path, one identity authority, one capability
registry.

**One bug found and fixed.** `build_http_app` returned an opaque ASGI wrapper, so
`modules/mcp_gateway_app` (the managed process entrypoint) could not add its
private `/internal/desktop/shutdown` route — the gateway failed to start with
`'_RevokeCompatASGI' object has no attribute 'routes'`. The RFC 7009 body fix is
now a pure ASGI *middleware* (`_RevokeCompatMiddleware`) registered on the
Starlette app, so callers get a real app with `routes`/`state` and the public-client
revocation behaviour is unchanged. Verified live: gateway healthy, shutdown route
answers `403` without the service key, OAuth flow `result: ok`.

**Simplified**

* `invoke` no longer re-implements role and scope policy: it asks
  `_authorization_reason` (the same helper the catalog and task planner use) and
  maps the two possible reasons to text. One policy copy instead of two.
* The approval gate is one helper (`_requires_approval`) used by both dispatch and
  task planning, and a single `deny()` now records and returns every refusal,
  including `approval_required` (it no longer hand-rolls a second audit insert).
* Two workspace refusals with the same code became one check.
* Deleted dead code: `_is_read_only_command`, `ENGINEERING_ROLE`,
  `_Store.revoke_family`, `_constant_time_equal`.
* One `AccessToken` construction (`external_oauth.access_token_for`) now serves the
  OAuth provider's Niblit-credential fallback and the OAuth-disabled gateway
  verifier; the gateway no longer builds SDK auth objects itself.
* Consent code comparison moved behind `external_oauth.consent_code_matches`
  (constant time, one implementation), failed attempts are cleared on success,
  and `_Store` is a plain class rather than a dataclass patched in
  `__post_init__`.

**Deliberately kept**: the exposure/registry reconciliation, the
stale-while-revalidate cache, the idempotency table, the distinct denial codes and
their documented statuses (`409 approval_required` included), the per-tool schemas
and the OAuth token exchange at the gateway boundary. They carry behaviour the
contracts and tests assert, not duplication.

**Checks after the pass**: 70 R27 tests passed, 74 regression tests passed
(capability registry, tool loop, task engine, telemetry, Lean capability, MCP
bridge). Live: Core and gateway restarted and healthy, warm-up ready (15 tools),
`niblit_system_status` succeeded over REST, `role_not_permitted` /
`workspace_not_permitted` / `approval_required` returned their documented codes,
and two OAuth evidence runs (`oauth-flow-20261129-150942.json`,
`…-151230.json`) returned `result: ok`.
