# R28 — Governed Security Audit Tools

## Architecture

`modules/security_audit.py` implements deterministic, read-only scanners. `modules/mcp_servers/security_audit_server.py` exposes them over the official MCP Python SDK using stdio. The operator-maintained `config/security_audit_targets.json` maps stable repository ids to canonical roots; tool callers cannot supply absolute paths.

`config/mcp_servers/niblit.security_audit.json` declares the first-party MCP server and tool policy. At governed-loop construction, `CapabilityRegistry.publish_all()` discovers the manifest, starts the stdio server, validates tool schemas and publishes the MCP tools into the existing `LlmToolLoop`. The same Core command execution, workspace policy and audit path applies.

The Gemini-facing `niblit_gateway_server.py` exposes three read-only wrappers. `config/external_exposure.json` maps each wrapper to the corresponding published governed command. The external facade still verifies principal role, `niblit.read` scope, workspace access, live capability availability, schema and audit before dispatch. These additions do not grant approval, shell, arbitrary file-write or execution authority.

## Registered targets

- `niblit-core` — Niblit Core source tree.
- `niblit-cloud` — Niblit Cloud source tree.
- `bountyforge` — BountyForge 0.2.0 Windows installation.

Only target ids are accepted. Optional `sub_path` is relative to the selected target; absolute paths, parent traversal and symlink escapes are rejected.

## MCP tools

| Gemini-facing tool | Purpose |
|---|---|
| `niblit_security_audit_list_targets` | List approved target ids |
| `niblit_security_audit_saml_static_scan` | SAML 2.0 static security heuristics |
| `niblit_security_audit_repo_health_scan` | Dependency/lockfile, CI, test and config inventory |

All three declare `risk_class: low` or `none`, `side_effect_level: read_only`, `requires_authorization: false`, and the `repository.read` permission in the first-party MCP manifest. External exposure is limited to the `niblit.read` scope and permitted collaborator roles/workspaces. Results include `read_only: true` and `side_effect_level: NONE`.

## Example MCP call

```json
{
  "repository_id": "niblit-core",
  "sub_path": "modules/mcp_servers",
  "max_files": 1200,
  "max_findings": 60
}
```

Call `niblit_security_audit_saml_static_scan` with the arguments above. For a broad repository hygiene inventory, call `niblit_security_audit_repo_health_scan` with `{"repository_id":"niblit-cloud"}`.

## Security guarantees and limits

- No target execution, network access, login attempt or target write.
- Environment files, credentials, private keys, certificates and sensitive directories are excluded from content reads.
- Output contains relative paths and line numbers, not source-line snippets.
- File count, per-file size and aggregate byte limits bound inspection.
- Static indicators do not prove exploitability or absence of vulnerabilities. Manually verify control flow, parser defaults, signature-library behavior, IdP metadata, audience/recipient, replay cache and deployment settings.
- This MCP server is a first-party capability import. The external gateway wrappers are governed exports. No new authorization or operator-approval privilege is granted.

## Protocol model

The scanners are MCP **tools** (model-controlled actions with JSON-schema-validated inputs). The security-audit playbook is a Niblit **skill** (instruction context only). No MCP resource or prompt is introduced by this change. If future versions publish audit policy or immutable reports as resources, they should use stable RFC 3986 URIs and appropriate per-result caching metadata rather than masquerading as tools.


## MCP 2026-07-28 conformance evidence

The installed MCP Python SDK is 2.3.0. An automated stdio integration test uses the SDK v2 `Client` in automatic mode and asserts protocol `2026-07-28`, successful discovery, tool invocation, generated output schemas and structured JSON results. The SDK supplies the required per-request protocol/client metadata for this protocol era.

The test also asserts the SDK's safe cache defaults on `tools/list`: `ttlMs: 0` and `cacheScope: private`. No public caching is configured because the exposed capability list is authorization- and principal-dependent. The tools return typed `dict[str, Any]` values, allowing the SDK to publish an output schema, validate structured results and provide both model-readable content and application-readable `structuredContent`.

No MCP resources or prompts are introduced. A future resource for a stable audit policy or immutable report must use a stable URI and private cache scope unless the content is proven identical for every principal. The skills remain instruction packs, not MCP prompt declarations.


## SAML verification mapping

The SAML rules are mapped to OWASP ASVS 5.0.0 V6.8.1 (IdP namespace plus user identifier), V6.8.2 (signature integrity validation) and V6.8.3 (unique, one-time assertion processing). The OWASP SAML Security Cheat Sheet further recommends signing the Assertion or entire Response, exact Destination/ACS and Audience validation, Recipient and InResponseTo checks, NotBefore/NotOnOrAfter enforcement, replay detection and RelayState allowlisting. The scanners look for source-level indicators only; reviewers must verify actual runtime behavior and trusted IdP configuration.


## Detection → governed proposal → reviewable artifact

1. Gemini (or another authorized collaborator) calls `niblit_security_audit_saml_static_scan` or `niblit_security_audit_repo_health_scan`. The response is structured JSON containing stable rule ids, severity, relative locations, confidence and remediation. No source snippets or secret values are returned.
2. The operator reviews the evidence and confirms whether the finding is real. Static heuristics never authorize an implementation change.
3. If work is warranted, a separately authorized engineering principal (not the read-only `gemini.collaborator`) submits a `niblit_request_engineering_change` proposal through the existing governed facade. The proposal is audited; it does not grant approval or bypass the human operator.
4. The implementation is performed in the correct repository with tests. BountyForge's existing submission workflow can then generate `patch.diff`, `manifest.json` and `PR_DESCRIPTION.md` as review artifacts. Its existing contract defaults `approvedForPush: false`; no scanner applies, commits, pushes or submits a patch.
5. Store scan JSON and review artifacts in an approved workspace outside the scanned repository, preserving the zero-write property of the scanner itself.

No step changes credentials, IdP metadata, certificates, secrets or trading configuration.


All three first-party MCP tools publish `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true` and `openWorldHint: false` annotations. Input bounds are generated from typed Pydantic parameters; output schemas are generated from typed dictionary returns. The external Gemini gateway wrappers carry the corresponding read-only annotations and are still dispatched through Core's governed command runtime.

## Gateway and OAuth hardening (R28 follow-up)

- The gateway issuer defaults to `http://127.0.0.1:8794`; the resource audience defaults to `niblit-mcp-gateway`. JWT verification requires `iss`, `aud`, `sub`, `iat` and `exp`, uses zero expiry leeway, and enforces a hard one-hour maximum lifetime. Issuer, audience, signature, future-issued, expired and over-lifetime credentials fail closed.
- OAuth access tokens are bounded by the same one-hour Core maximum; refresh tokens have a 90-day hard maximum and are rejected once expired. MCP resource validation is enabled against the configured resource-server URL. Authorization requests are resource-bound and consent remains operator-controlled.
- `gemini.collaborator` is an `niblit.external_agent` with exactly `niblit.read`; task creation, engineering, research-write and approval scopes are not granted. OAuth subject selection must resolve to this principal when provisioning Gemini.
- MCP Streamable HTTP validates and forwards W3C `traceparent` and bounded `tracestate` to Core. The REST adapter extracts the same context before the governed facade span. Known-tool denials, approval refusals, unavailable outcomes, idempotency conflicts/replays and execution errors are mirrored to Core audit storage; error responses expose exception class, not exception text.
- Legacy opaque service tokens configured in `NIBLIT_EXTERNAL_SERVICE_TOKENS` remain static environment-managed credentials with no intrinsic expiry claim. They must be rotated/revoked operationally; they are not equivalent to bounded JWT or OAuth credentials. Do not place them in source or reports.

Task proposal steps use a strict nested schema shared by MCP and REST: `capability` plus `arguments`; workspace is selected and enforced by Core, not supplied inside a step.
