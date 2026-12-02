# R27 — External Integration Security Model

Status: implemented; denial matrix proven live on 2026-11-29 (see
`D:/NiblitAIOS/r27-evidence/live/`). Limitations are stated at the end and are not
softened.

## 1. Trust boundaries

| Boundary | Authority | Enforced by |
|---|---|---|
| Credential → principal | Niblit (`external_identity`) | signature, issuer, audience, expiry, principal policy |
| Principal → capability | Niblit (`CapabilityFacade`) | role, scope, approval, workspace, executability |
| Capability → effect | Core (`execute_governed_command`) | schema, permission, approval, subsystem availability |
| OS effects of the Freebuff process | the operating system | **not** Niblit. Niblit controls access *through Niblit* only |

The last row matters: authorising Freebuff to call Niblit says nothing about what a
locally privileged Freebuff process may do on the filesystem. Desktop Commander and
OS permissions remain separate controls.

## 2. Credentials

* JWT (default HS256, configurable to RS/ES via `NIBLIT_EXTERNAL_JWT_ALGORITHMS`):
  `iss`, `aud`, `exp`, `sub` are required; `nbf`/`iat` are validated; 30 s leeway;
  lifetime capped by `max_token_lifetime_seconds` (3600).
* Opaque service tokens: `NIBLIT_EXTERNAL_SERVICE_TOKENS` (JSON map) compared with
  `hmac.compare_digest` over SHA-256 digests, with no early exit.
* Signing material comes from `NIBLIT_EXTERNAL_JWT_SECRET` or
  `NIBLIT_EXTERNAL_JWT_SECRET_FILE`; the managed runtime injects it from
  `D:/NiblitAIOS/secrets/external-jwt.secret`, outside every repository. It is
  never logged, echoed in an error or persisted in evidence.
* **Fail closed**: with no verifier configured, `authenticate()` raises
  `identity_not_configured` (HTTP 503), the REST surface refuses every route, and
  the MCP gateway binds but serves no tools (it answers 503 on `/mcp` and reports
  `degraded` on `/healthz`).

## 3. Principals and roles

Policy lives in `config/external_principals.json`. Effective scopes are the
**intersection** of the token's `scope` claim and the principal's declared maximum:
a token cannot widen a principal. A token that carries an empty scope claim has no
authority (it does not silently inherit the maximum).

| Principal | Role | Maximum scopes | Workspaces |
|---|---|---|---|
| `human.operator` | `niblit.operator` | read, tasks.write, approve, engineering, research.write | 9 including control/execution |
| `freebuff.agent` | `niblit.external_agent` | read, tasks.write | chat, command, research, market, planning |
| `freebuff.engineering_operator` | `niblit.engineering_operator` | read, tasks.write, engineering, research.write | chat, command, code, architecture, planning, research |
| `chatgpt.user` | `niblit.external_agent` | read | chat, research, market |

ChatGPT has its own identity and never inherits Freebuff's scopes.

## 4. Decision order

1. bearer credential verified → principal;
2. per-principal rate limit (default 120 requests/minute) and daily quota
   (default 2000 units per UTC day); both come from the principal's `limits`
   block and are enforced on every external route, which is where both
   transports meet. The minute window counts requests; the daily quota counts
   *units*, so a call costs its tool's `quota_weight` from the exposure policy
   (default 1). A research cycle weighs 20, a market analysis 5, a repository
   inspection 2, a status read 1: the quota measures work, not clicks, so an
   expensive capability cannot be hammered inside a nominal call allowance;
3. tool declared in the exposure policy;
4. role permitted;
5. scope present;
6. approval policy: tools marked `approval: "operator"` require the
   `niblit.approve` scope, which only the human operator holds;
7. workspace: the caller may narrow, never widen; the workspace must also be one
   the tool declares;
8. capability registered and available in Core;
9. Core re-validates schema, permission and approval;
10. mutation calls are idempotent per `(principal, Idempotency-Key)`: the key is
    claimed atomically before dispatch, so two concurrent identical requests
    cannot both execute (the loser gets `409 idempotency_in_progress`).

Every refusal is audited with a stable reason code.

## 5. Transport hardening

* MCP gateway binds loopback only and refuses a non-loopback `--host`.
* The SDK's DNS-rebinding protection is enabled with an explicit Host/Origin
  allow-list; unauthenticated `/mcp` returns `401` with
  `WWW-Authenticate: Bearer … resource_metadata="…/.well-known/oauth-protected-resource"`.
* REST mutations refused when `Origin` is present and unknown; request bodies are
  bounded (`NIBLIT_EXTERNAL_MAX_BODY_BYTES`, default 1 MiB) and unknown top-level
  fields are rejected (`extra="forbid"`), so `actor_id`/`approved` in a body is a
  `422`.
* No redirects are followed by the gateway; the stdio credential comes from the
  environment, never argv.

## 6. Prohibited surface

Not exposed: shell/PowerShell/CMD execution, arbitrary filesystem write or delete,
credential retrieval, arbitrary Python, admin endpoints, permission or auth
configuration, deployment, live/funded trading, order placement. There is no
governed authority for a document store or a build profile, so no tool pretends to
provide one.

## 7. Data retention

The connector's stores are pruned on a schedule; nothing grows without bound.
Retention is in days and `0` keeps rows forever:

| Store | Env | Default | What is deleted |
|---|---|---|---|
| external audit (`external_audit`) | `NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS` | 90 | rows older than the window |
| idempotency (`external_idempotency`) | `NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS` | 7 | rows older than the window; after it, a replay with that key is a new call |
| OAuth audit (`oauth_audit`) | `NIBLIT_EXTERNAL_OAUTH_RETENTION_DAYS` | 90 | rows older than the window |
| OAuth tokens | `NIBLIT_EXTERNAL_OAUTH_TOKEN_RETENTION_DAYS` | 7 | tokens that expired or were revoked more than the grace period ago |
| OAuth codes / requests | — | 1 day, fixed | spent codes and finished authorization requests |

Registered OAuth clients are never pruned: they are operator-approved
configuration, and deleting one would silently revoke a connector. Deleting rows
leaves free pages inside the file, so each pass checks both files and `VACUUM`s
one only when at least 64 pages (~256 KiB) are reclaimable — always in the
retention thread, and with a short busy timeout, so a request holding the
database makes the vacuum skip to the next pass rather than wait.
`/v1/external/health` reports `retention.last_vacuum` (before/after bytes,
reclaimed bytes, free pages, reason).

Pruning runs
in a daemon thread (first pass 30 s after startup, then every
`NIBLIT_EXTERNAL_RETENTION_INTERVAL_HOURS`, default 24);
`NIBLIT_EXTERNAL_RETENTION=0` disables the schedule and `prune_now()` still runs
by hand. `/v1/external/health` reports the configured `retention.windows`,
`retention.last_run`, the last counts and any errors — diagnostics, not a claim
that data is gone.

## 8. Denial matrix — proven live

| Attempt | Result |
|---|---|
| no credential | 401 `authentication_required` |
| non-JWT opaque string, no opaque tokens configured | 401 `malformed_credential` |
| wrong audience | 403 `invalid_audience` |
| expired credential | 401 `credential_expired` |
| unknown principal subject | 401 `unknown_principal` |
| ordinary agent → repository inspection | 403 `role_not_permitted` |
| ordinary agent → `control` workspace | 403 `workspace_not_permitted` |
| unknown tool (`niblit_shell_exec`) | 403 `unknown_tool` |
| `actor_id` / `approved` in request body | 422 `extra_forbidden` |
| foreign `Origin` on a mutation | 403 `origin_refused` |
| engineering operator self-approving a consequential tool | 409 `approval_required` |
| engineering operator approving a task | 403 `role_not_permitted` |
| unauthenticated MCP | 401 with RFC 9728 resource metadata |
| unknown route | 404 |
| consent with a wrong code | 403 (live) |
| DCR with a non-loopback `http` redirect | 400 `invalid_redirect_uri` (live) |
| authorization code replay | 400 `invalid_grant` (live) |
| scope outside the subject's ceiling (`niblit.approve`) | `invalid_scope` (unit) |
| foreign `resource` indicator | `invalid_target` (unit) |
| revoked OAuth access token | refused on the next request (live) |

## 9. Known limitations

* **OAuth authorization server is local and single-subject.** Since 2026-11-29 the
  gateway serves RFC 8414/7591/PKCE/7009 endpoints (`docs/R27_OAUTH_AUTHORIZATION_SERVER.md`),
  but every issue resolves to one configured principal (`chatgpt.user`) after the
  operator approves at `/consent`. There is no user directory, login page or
  per-user consent, and the issuer is loopback http unless a deployment sets an
  https origin. ChatGPT is still not connected: no public ingress was created.
* **OAuth access tokens are opaque and revocable; Niblit JWTs are not.** A revoked
  OAuth token is refused immediately, while a Niblit JWT stays usable until it
  expires (bounded to 3600 s). The gateway exchanges an OAuth token for a
  120-second Niblit token when calling Core, so the client's token never reaches
  Core and revocation always wins at the gateway.
* **Consent is a shared operator secret.** Anyone who can read
  `mcp-consent.secret` (or reach `/consent` with it) can authorise a connector as
  `chatgpt.user`. Attempts are rate-limited to five per request and the file lives
  outside every repository, but it is a bearer secret, not a per-user credential.
* **No public ingress.** No tunnel or HTTPS endpoint was created; the gateway is
  loopback-only. `GET /v1/external/metrics` is the only unauthenticated route: it
  answers loopback peers only (socket address, never `X-Forwarded-For`) and
  carries aggregate counters, so exposing Core beyond this machine does not
  expose callers, arguments or results.
* **Rate limits and quotas are in-process** per principal (fixed one-minute and
  one-UTC-day windows). A Core restart resets them, so they bound accidental or
  hostile bursts rather than long-term billing; a distributed counter store would
  be a second authority. Refusals are `429` with `Retry-After` and the codes
  `rate_limited` / `quota_exceeded`. Quota weights are configuration, not a
  second counter: a weighted call is charged before it is dispatched, a call
  whose weight does not fit the remaining quota is refused rather than partially
  run, and a call the facade refuses before dispatch (unknown tool, role not
  permitted) gives its units back, so only work actually accepted is billed. The gateway's authorization endpoints carry their own per-client window
  because they never reach Core.
* **No per-request proof of possession.** A stolen bearer token is usable until it
  expires; there is no DPoP or mTLS.
* **Approval is scope-based** for the facade's `approval: "operator"` tools, and
  step-based inside the task engine. There is no approval ID registry binding a
  one-time approval to a specific payload hash across restarts.
* **Audit is append-only SQLite** in the Core data directory; there is no external
  immutable store or tamper-evident chain.
