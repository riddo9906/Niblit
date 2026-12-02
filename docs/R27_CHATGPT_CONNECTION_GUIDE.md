# R27 — ChatGPT Custom MCP Connection Guide

## Status: authorization server complete; still not connected (no public ingress)

**Amendment 2026-11-29.** The OAuth 2.1 authorization server that this guide listed
as missing is implemented (see `docs/R27_OAUTH_AUTHORIZATION_SERVER.md`) and its
whole flow is verified live: dynamic client registration, `/authorize` → operator
consent, PKCE code exchange, token use on `/mcp`, refresh rotation and revocation.

ChatGPT itself is still **not** connected, for the two remaining reasons:

1. **Reachability.** ChatGPT connects only to an HTTPS endpoint or a Secure MCP
   Tunnel. This gateway binds to `127.0.0.1:8794` on a desktop machine with no
   public ingress. No tunnel was created and Core's port `8801` was not exposed.
2. **Account eligibility.** Whether the signed-in ChatGPT plan permits custom MCP
   connectors was not verifiable from this environment.

Nothing below should be read as a completed ChatGPT connection.

## What already exists and is verified

* Streamable HTTP MCP server, authenticated, at `/mcp`, protocol 2025-11-25.
* `401` on unauthenticated requests with
  `WWW-Authenticate: Bearer … resource_metadata="http://127.0.0.1:8794/.well-known/oauth-protected-resource"`.
* RFC 9728 protected-resource metadata endpoint served by the SDK.
* RFC 8414 authorization-server metadata, RFC 7591 registration, PKCE S256,
  `/token`, `/revoke` and the operator `/consent` page — all served by the gateway.
* 15 governed tools with real JSON input schemas, verified through the official SDK
  client (initialize, tools/list, tools/call), including with an OAuth-issued token.
* Fail-closed start: with no signing key the gateway serves no tools; with no
  consent code it issues no authorization code.

## What a compliant deployment needs

1. **A reachable HTTPS origin** for the gateway, or a Secure MCP Tunnel, with
   `NIBLIT_EXTERNAL_ISSUER` and `NIBLIT_EXTERNAL_RESOURCE_URL` set to that https
   origin (RFC 8414 requires https for a public issuer; the local default is
   loopback http). If a tunnel is used, keep the origin private and terminate TLS
   at the tunnel.
2. **The operator consent code** in `D:/NiblitAIOS/secrets/mcp-consent.secret`
   (injected as `NIBLIT_EXTERNAL_CONSENT_CODE`). Without it `/consent` refuses with
   503 and no connector can be authorised. The operator approves each connection
   once, in the browser, on the Niblit machine.
3. **A ChatGPT-specific principal** (`chatgpt.user`, already declared, `niblit.read`
   only). Never reuse Freebuff's token or privileges.
4. **Registration and redirect policy** already enforced: https or loopback http
   redirects, ≤ 8 URIs, no wildcards; access tokens 3600 s, refresh 30 days with
   rotation.

## The connection flow as it now runs

```text
ChatGPT -> GET /.well-known/oauth-protected-resource        (authorization_servers)
        -> GET /.well-known/oauth-authorization-server     (endpoints, scopes)
        -> POST /register                                  (201, public client)
        -> GET /authorize?…&code_challenge=…               (302 to /consent)
        -> browser: operator enters the consent code        (302 back to ChatGPT callback)
        -> POST /token (code + code_verifier)              (access + refresh)
        -> POST /mcp   Authorization: Bearer niblit_at_…    (tools work)
        -> POST /token (refresh_token)                      (rotated pair)
        -> POST /revoke                                     (token refused immediately)
```

## Minimal deployment shape

```text
ChatGPT
  -> HTTPS (tunnel or reverse proxy with TLS)
  -> 127.0.0.1:8794/mcp   (niblit gateway, bearer required)
  -> 127.0.0.1:8801/v1/external/invoke (Core facade + governance)
```

Ngrok-style public tunnels and an unauthenticated reverse proxy are **not**
acceptable substitutes.

## Suggested ChatGPT app description

> Niblit governed capabilities. Read system status, workspaces and repository
> state; run evidence-only market analysis; search memory and skills. Market
> analysis never places, sizes or approves an order. State-changing requests create
> durable tasks that wait for the human operator's approval.

## Tool refresh and revocation

* Tool list changes come from `config/external_exposure.json`; the gateway exposes
  what Core reports as executable, so a capability that becomes unavailable is
  refused rather than advertised.
* To disconnect ChatGPT: stop the `mcp_gateway` managed service, or disable the
  `chatgpt.user` principal in `config/external_principals.json` (fails closed on
  the next request), or rotate the signing key in
  `D:/NiblitAIOS/secrets/external-jwt.secret` and restart Core and the gateway.

## Troubleshooting

| Symptom | Cause |
|---|---|
| `401` with `resource_metadata` | credential missing/expired for this audience |
| `503 consent_not_configured` on `/consent` | no operator consent code is configured |
| `403` on `/consent` | wrong consent code, or more than five failures for that request |
| `400 invalid_grant` on `/token` | code expired/reused, or the PKCE verifier does not match |
| `400 invalid_target` on `/authorize` | the `resource` is not this gateway |
| `503 identity_not_configured` | signing key not loaded; check the service log |
| `403 invalid_audience` | token minted for another resource |
| `403 role_not_permitted` | principal lacks the tool's role (expected for ChatGPT on engineering tools) |
| `409 approval_required` | tool is operator-gated; ChatGPT must not self-approve |
