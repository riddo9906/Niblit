# R29 MCP, Tailscale and Android Authenticator — Implementation Record

## Scope and safety

This is the first implementation slice for the master MCP/Tailscale/Android prompt. Work was performed through Desktop Commander on D:\ only. No live service was restarted, no GUI was launched, no screenshot was taken, no secret was read, and no trading/WoL/desktop action was dispatched. Existing dirty worktrees and untracked files were preserved.

## Existing architecture retained

- modules.external_oauth is the existing MCP OAuth authorization-server provider (SDK provider, dynamic registration, authorization-code + PKCE, refresh rotation, revocation and explicit operator consent). Do not create a second token issuer.
- modules.external_identity remains the single bearer-verification and principal/scope ceiling.
- modules.remote_operator_auth resolves Tailscale identity from LocalAPI WhoIs or an explicitly configured Tailscale Serve proxy, and owns signed Android challenge verification.
- modules.remote_operator_bridge remains opt-in and callback-driven. Its SQLite enrollment registry stores public P-256 keys only.
- modules.core_pending_command_binding.CorePendingCommandRegistry holds Core-owned command payloads and digest bindings; Android response fields cannot replace the stored command.
- The existing UI component niblit-ui/src/components/McpControlPanel.tsx already reports gateway health, configured profiles, principals, approval queues and audit events. It does not yet provide endpoint routing or live connected-client administration.

## Changes made in this pass

1. Hardened modules/remote_operator_auth.py::_same_origin:
   - Requires Origin and Host hostnames to match.
   - Compares effective ports for HTTP/HTTPS.
   - Rejects credentials, paths, query strings and fragments in Origin/Host authorities.
   - Continues to fail closed when the ASGI peer address is unavailable.
2. Hardened modules/core_pending_command_binding.py:
   - Challenge IDs must be non-empty, bounded and free of control/space characters.
   - Binding refuses expired pending commands.
   - Consumption refuses any pending command that has not first been bound to a real challenge ID. An empty Android-supplied challenge can no longer satisfy an unbound record.
3. Hardened the standalone Android ApprovalActivity.kt:
   - Checks required challenge fields and rejects expired challenges before showing approval controls.
   - Uses API 30+ setUserAuthenticationParameters; uses the per-use authentication validity fallback on API 28/29 so the configured minimum SDK remains compatible.
   - Private key remains in Android Keystore; signing still requires BiometricPrompt CryptoObject.
4. Added regression tests for Origin/Host port/authority mismatch and unbound Core pending-command consumption.

## Verification performed

- Core targeted suite: tests/test_remote_operator_auth.py, test_remote_operator_bridge.py, test_tailscale_whois_transport.py, test_core_pending_command_binding.py, test_remote_operator_e2e_flow.py, and test_remote_activation_preflight.py: 29 tests passed in a fresh pytest process using a D:-resident basetemp.
- Live read-only Tailscale LocalAPI test: tailscale ip -4 returned a CGNAT peer address and TailscaleLocalAPIWhoIsClient.query_whois() resolved a complete identity. Only presence flags and SHA-256 prefixes were emitted; raw login, node ID and node name were not printed.
- Android debug build: Gradle 8.9, JDK 17, Android SDK and Gradle cache all under D:\NiblitAIOS\toolchains\android; assembleDebug succeeded (33 tasks; 4 executed, 29 up-to-date). APK: integrations/freebuff/android-approval-authenticator/app/build/outputs/apk/debug/app-debug.apk, 2,386,142 bytes, SHA-256 C39019BB43B5BDA1266B480BC5AB710095EABC86D41E6354EDA980A34BA3029C. APK was not installed.
- Post-build service check: loopback listeners remained on 5173/8791/8792/8794/8795/8797/8801 with the previously pinned PIDs 3580/4256/1816/4404/11184/8056/18468. No restart occurred.

## Important gaps — not represented as complete

- The remote approval bridge is not yet mounted on a live Core HTTP route. The pending-command registry is not yet connected to a live Core-owned operator command queue.
- Android challenge delivery and signed-response submission are not connected to an actual Tailscale-only polling/push transport. The APK remains a signing UI skeleton; no phone key has been enrolled and no production registry database was created.
- Tailscale Serve is not configured/verified as the sole trusted reverse proxy. Direct peer WhoIs works locally, but this does not mean an inbound phone-to-desktop path is reachable.
- The endpoint registry, endpoint health/metadata preflight, atomic active-endpoint update, .agents/mcp.json / .claude/settings.local.json synchronization, and Desktop endpoint/tunnel UI are not implemented yet.
- OAuth auto-approval is deliberately not enabled. A public OAuth client ID or DCR registration is not proof that the requester is the previously connected client/device. Auto-approval must wait for a verifiable client binding (for example, a supported mTLS/client-identity contract) and must remain restricted to read-only scopes.
- Current chatgpt.user principal is limited to niblit.read. The additional niblit.skills.read, niblit.research.read and niblit.diagnostics.read scopes are not silently granted by this pass; their tool/capability scope mappings must be verified first.
- ChatGPT custom MCP connector availability is account-plan/workspace gated. A successful Niblit endpoint health check does not connect this ChatGPT conversation.

## Next implementation sequence

1. Add a Core-owned FastAPI router for challenge creation and signed response submission, using the pending-command registry and LocalAPI WhoIs resolver; keep the route inaccessible except through verified tailnet peers or a statically configured loopback-only Tailscale Serve proxy.
2. Implement Android challenge polling over that private route, validate endpoint/resource fingerprints, and return only the signed decision envelope. Keep enrollment out-of-band and operator-confirmed.
3. Implement a D:-resident endpoint registry with strict URL policy, optimistic revision checks, atomic writes and health/metadata preflight. Wire it to the existing MCP Control Panel; do not rewrite client configs or alter live resource identity until the selected endpoint is verified and explicitly confirmed.
4. Review OAuth CIMD/DCR and client-auth support against the deployed ChatGPT connector contract before considering read-only re-consent automation.
5. Run a spawned-process end-to-end test that uses the real Core approval authority and durable ledger, then perform a separate operator review before any live service activation.

## Reference implementation paths

- Core auth: modules/remote_operator_auth.py
- Core bridge: modules/remote_operator_bridge.py
- Core pending binding: modules/core_pending_command_binding.py
- LocalAPI transport: modules/tailscale_whois_transport.py
- Android signing UI: integrations/freebuff/android-approval-authenticator/app/src/main/java/ai/niblit/authenticator/ApprovalActivity.kt


### Additional integration finding

The current RemoteOperatorApprovalBridge.create_challenge path resolves the request peer and uses that same identity to locate the enrolled Android key. That couples the challenge requester to the target authenticator node. It is not yet a correct desktop-initiated-to-phone approval flow. Before mounting routes, separate the Core-authenticated operator identity from the enrolled target Android node ID, then bind the challenge to that target and let the phone poll its own pending challenge queue over a verified Tailscale peer connection. Do not wire the current send_challenge method directly into a desktop UI route without this separation.
