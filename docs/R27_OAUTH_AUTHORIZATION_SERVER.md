# R27 — OAuth 2.1 Authorization Server (MCP gateway)

Implemented 2026-11-29 in `modules/external_oauth.py` through the official MCP SDK's
`OAuthAuthorizationServerProvider`. The SDK's own handlers serve the endpoints, so
the protocol (metadata, DCR, PKCE, code and refresh grants, revocation) is the
SDK's implementation, not a hand-written one. The gateway is simultaneously the
authorization server and the resource server for its own `/mcp` endpoint.

Live evidence: `D:/NiblitAIOS/r27-evidence/oauth/oauth-flow-20261129-144014.json`
(`result: ok`).

## Endpoints

| Endpoint | Purpose |
|---|---|
| `GET /.well-known/oauth-authorization-server` | RFC 8414 metadata |
| `GET /.well-known/oauth-protected-resource` | RFC 9728 resource metadata |
| `POST /register` | RFC 7591 dynamic client registration |
| `GET /authorize` | Authorization request (PKCE S256 required) |
| `GET`/`POST /consent` | Niblit operator consent (this deployment's only interactive step) |
| `POST /token` | `authorization_code` and `refresh_token` grants |
| `POST /revoke` | RFC 7009 revocation |

Issuer and resource identifier: `NIBLIT_EXTERNAL_ISSUER` /
`NIBLIT_EXTERNAL_RESOURCE_URL` (defaults `http://127.0.0.1:8794`).

Metadata as served:

```
issuer: http://127.0.0.1:8794
authorization_endpoint / token_endpoint / registration_endpoint / revocation_endpoint
scopes_supported: ["niblit.read"]        # the subject principal's maximum
response_types_supported: ["code"]
grant_types_supported: ["authorization_code","refresh_token"]
code_challenge_methods_supported: ["S256"]
token_endpoint_auth_methods_supported: ["client_secret_post","client_secret_basic"]
```

## Consent: the only way to get a code

`/authorize` **never** issues a code. It validates the client, redirect URI, scope
and resource, stores a pending request (10-minute TTL, single use) and redirects
the browser to `"/consent?request_id=…"`.

`/consent` renders a self-contained page (no scripts, no external assets, CSP
`default-src 'none'`, `X-Frame-Options: DENY`, `Cache-Control: no-store`) showing
the client name, the exact scopes and the redirect host. Approval requires the
**operator consent code** — read from `NIBLIT_EXTERNAL_CONSENT_CODE` or the file in
`NIBLIT_EXTERNAL_CONSENT_CODE_FILE` (the managed runtime injects it from
`D:/NiblitAIOS/secrets/mcp-consent.secret`). The comparison is constant time over
SHA-256 digests, and five failures lock that request (HTTP 429). Alternatively a
`POST /consent` carrying an operator bearer token with `niblit.approve` is
accepted, so an operator can approve from an API client instead of a browser.

Without a configured consent secret every consent request fails closed with
`503 consent_not_configured`; no code can be issued.

On approval the code (5-minute TTL, 256-bit entropy, stored hashed) is returned to
the client's registered redirect URI with the original `state`.

## Tokens

* Access tokens: opaque `niblit_at_…`, 3600 s (bounded by
  `max_token_lifetime_seconds`), stored as SHA-256 digests only.
* Refresh tokens: opaque `niblit_rt_…`, 30 days, rotated on every use; the whole
  token family is revoked when any member is revoked or rotated.
* Granted scopes = requested ∩ client registration ∩ the subject principal's
  maximum (`chatgpt.user` → `niblit.read`). A request for a scope outside the
  ceiling is `invalid_scope`; a foreign `resource` is `invalid_target`.
* The issued token is opaque and revocable; it is **not** a Niblit JWT.

## Resource-server side (unchanged authority)

`provider.load_access_token` is the single verifier the bearer middleware uses. It
returns an `AccessToken` for:

1. a live, unrevoked access token from this server's store, or
2. any credential `modules.external_identity.authenticate` accepts (Niblit JWT or
   opaque service token) — the exact function and denial semantics used before
   OAuth existed.

A token revoked at `/revoke` is refused on the next request (verified live: the
refresh rotation invalidates the old access token, and revocation invalidates the
new one).

The gateway does **not** forward the OAuth access token to Core. For an OAuth
principal it mints a 120-second Niblit token carrying exactly the access token's
scopes and forwards that, so Core keeps verifying Niblit credentials only and the
client's revocable token never leaves the gateway.

## Client registration rules

* 1–8 redirect URIs; `https` anywhere, `http` only on `127.0.0.1`, `localhost`,
  `::1`; no fragment, userinfo or wildcard.
* `client_name` ≤ 120 characters.
* The SDK rejects `private_key_jwt`, requires `authorization_code` and `code`, and
  mints a client secret unless the client asks for `token_endpoint_auth_method:
  "none"` (public client, the MCP/ChatGPT case).

## SDK compatibility note

The SDK's `RevocationRequest` declares `client_secret` as a required field (no
default), so a public client that correctly omits it is rejected with
`invalid_request` before reaching the provider. RFC 7009 requires revocation to
work for public clients, so the gateway wraps the ASGI app and supplies an empty
`client_secret` field for `POST /revoke` only when the field is absent. A
confidential client's secret is never altered and is still verified by the SDK.
This affects no other endpoint.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `NIBLIT_EXTERNAL_OAUTH` | on | `off` disables the AS and falls back to Niblit-credential-only verification |
| `NIBLIT_EXTERNAL_OAUTH_SUBJECT` | `chatgpt.user` | principal the issued tokens represent |
| `NIBLIT_EXTERNAL_CONSENT_CODE` | — | operator consent code (inline) |
| `NIBLIT_EXTERNAL_CONSENT_CODE_FILE` | sibling of the JWT secret | consent code file |
| `NIBLIT_EXTERNAL_OAUTH_ACCESS_TTL` | 3600 | access-token lifetime (capped at the identity maximum) |
| `NIBLIT_EXTERNAL_OAUTH_REFRESH_TTL` | 2592000 | refresh-token lifetime |

State: `D:/NiblitAIOS/r21-data/external_oauth.sqlite3` (clients, pending requests,
codes, token digests, audit). Counts are reported on `/healthz` under `oauth`.

## Remaining limits

* This is an authorization server for one local subject. There is no user
  directory, no login page and no per-user consent; the operator approves and the
  tokens act as `chatgpt.user`.
* Issuer is `http://127.0.0.1:8794`. RFC 8414 requires `https` for a public
  issuer; the SDK allows loopback http for local use. A tunnel/reverse proxy
  deployment must set an `https` issuer and resource URL, or clients that enforce
  https metadata will refuse it.
* No token introspection endpoint (RFC 7662) and no JWT access-token profile (RFC
  9068); tokens are opaque and validated in-process.
* Rate limiting on `/authorize`, `/token` and `/register` is the SDK's body-size
  limit plus the consent-attempt lock; there is no per-IP throttle.
* No client-secret rotation endpoint.

## Verified live

| Step | Result |
|---|---|
| DCR with loopback redirect | 201, public client (`client_secret: null`) |
| DCR with non-loopback `http` redirect | 400 `invalid_redirect_uri` |
| `/authorize` | 302 → `/consent`, no code leaked |
| consent page | 200, names the client, contains no secret |
| consent with wrong code | 403 |
| consent with operator code | 302 → callback with `code` and original `state` |
| `/token` code exchange | 200, `Bearer`, `expires_in 3600`, `scope niblit.read`, refresh issued |
| code replay | 400 `invalid_grant` |
| `/mcp` with the OAuth access token | 202 stream, 15 tools, `niblit_system_status` succeeded |
| refresh | 200, rotated pair, old access token refused |
| `/revoke` | 200, revoked token refused on `/mcp` |
| JWTs (Freebuff/operator tooling) | still accepted through the same loader |
