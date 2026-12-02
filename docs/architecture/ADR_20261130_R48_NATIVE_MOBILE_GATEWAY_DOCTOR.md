# ADR R48: Native mobile gateway, runtime doctor, and managed Cloud identity

- **Date:** 2026-11-30
- **Status:** Implemented for the private Windows desktop runtime
- **Scope:** Niblit Core, native GGUF Cloud, Windows runtime supervisor, Android client

## Context

The native Cloud inference service runs on loopback port 8791 and delegates GGUF inference to the existing Windows llama.cpp Vulkan build. Core runs on loopback port 8801. The Android/Client Portal gateway is exposed to the tailnet through the existing Tailscale Serve HTTPS endpoint and must not expose Core, llama-server, MT5, or broker ports directly.

The previous supervisor descriptor described Cloud using a legacy launcher and its recorded PID did not match the current native Cloud listener. The previous mobile inference bridge also targeted retired llama-server ports rather than the managed Cloud API.

## Decisions

1. **Cloud is a managed native service.** The supervisor descriptor now launches `app.main:app` through `D:/NiblitAIOS/runtime/cloud/venv/Scripts/python.exe`, with the native Vulkan deployment profile, exact llama-server executable, runtime manifest, GGUF directory, immutable model-manifest directory, and fail-closed manifest requirement.
2. **Process identity is evidence-based.** The supervisor records PID, listener port, executable path, process creation time, and SHA-256 of the command line. Identity reconciliation verifies the declared interpreter, Uvicorn module/entrypoint, listener PID, health endpoint, and process fingerprint before publishing state records. It does not restart the service.
3. **Stopping is fail-closed.** The supervisor refuses to terminate a listener when the recorded PID or process identity cannot be verified. A stale PID record is never used to adopt or kill an unrelated listener.
4. **The doctor has a structured contract.** `niblit-runtime.ps1 doctor all -JsonOutput` emits `niblit.runtime-doctor/1`, covering dependency health and managed process identities. `modules/runtime_doctor.py` adds Cloud model-registry and Core runtime observations and exposes the report through the authenticated mobile gateway.
5. **Repairs are allow-listed.** The mobile doctor can request only `reconcile-cloud-identity`. The action validates the live process and health, updates the supervisor PID/identity records, and explicitly does not restart Cloud or unload models. Arbitrary shell commands, PIDs, paths, and service names are never accepted from the client.
6. **The mobile gateway is supervisor-managed.** `mobile_gateway` is a required managed dependency after Core. Its Python entrypoint calls the existing `start_mobile_gateway` lifecycle, preserving the existing Client Portal database and starting the Portal and Android API on private loopback ports 8768 and 8214.
7. **Mobile inference uses the Cloud API.** The gateway calls only fixed loopback Cloud endpoints, allows only the supported native model IDs, refuses models that are not already loaded, and returns the immutable model manifest ID with the assistant response. It no longer assumes retired model ports 8966/8967.
8. **Mobile trading remains Core-governed.** Read operations are proxied to Core. Mutating operations obtain the Core operator nonce locally and send it with the expected loopback Origin. The mobile app does not receive the nonce. Administrator authorization remains required for demo controls.
9. **Android presentation is native and dependency-light.** The 0.5.0 client uses Android views and animation APIs for six navigation destinations, ambient gradients, a persistent glass/opaque setting, boot animation, and a logo whose pulse speed reflects work and whose colour reflects success/failure. The provider menu shows Niblit Native as active; OpenAI, Gemini, and Claude remain disabled until their real desktop adapters are configured and exposed through the governed router.

## Security and operational boundaries

- The mobile API and Client Portal bind to `127.0.0.1`; Tailscale Serve is the private tailnet ingress.
- Core, Cloud, llama-server, MT5 adapter, and broker endpoints are not published directly to the internet.
- Portal authentication remains backed by the existing Client Portal database; no replacement account database was created.
- Android cloud-backup and device-transfer rules exclude all app data; older Android versions use matching full-backup exclusions.
- Mobile doctor reads are authenticated; repair actions require an administrator role.
- Mobile inference cannot select arbitrary providers, arbitrary URLs, or unloaded models.
- No live trading path was enabled. This R48 work did not submit any trade.
- The existing Freqtrade dry-run state was not started or modified.

## Acceptance evidence

- Runtime descriptor revision `r23.5` validates.
- Cloud PID 18460 and mobile gateway PID 9980 both match their listener and supervisor identity records.
- Full supervisor doctor reports `ready` with all five required managed dependencies healthy. Optional `mcp_gateway` and `ui_dev` remain unavailable and are reported as optional.
- Mobile system, model catalogue, doctor, and real Cloud chat integration tests return HTTP 200. The chat response includes the 0.5B model's immutable manifest ID.
- Mobile Market Desk read-only session, venue overview, MT5 positions, market-data, intents, and observations routes return HTTP 200. No trade was submitted during this acceptance run.
- Android Gradle debug build and lint complete successfully; APK signature verification passes.

## Known limitations

- OpenAI/Gemini/Claude tiles are presentation-only and intentionally disabled until the corresponding provider adapters are configured and routed by desktop Cloud.
- An iOS IPA was not built; this environment has the Windows Android toolchain, not macOS/Xcode. The iOS/One UI visual language is applied to the Android client.
- No physical Android device was attached through ADB during this build. The APK is available through the private Tailscale download route for device installation and on-device testing.
- Android lint reports non-blocking internationalisation and existing unused-resource warnings; no lint errors block the build.
