# Niblit AIOS Android v0.5.2

Native Android companion for the Windows-hosted Niblit Core, Cloud inference runtime and private mobile gateway. This is a debug APK for personal device testing, not a Play Store release.

## Release identity

- Package: `ai.niblit.mobile`
- Version: `0.5.2` (versionCode `9`)
- Minimum Android: API 26
- Target / compile SDK: 35 / 35
- Build: Java 17, Gradle 8.9, Android SDK Platform 35
- Release artifact: `D:\NiblitAIOS\releases\mobile\NiblitAIOS-Android-v0.5.2-r50-debug.apk`

## Android workspace

- Chat-first agentic workspace with a six-destination bottom bar: Home, Chat, Agents, Market Desk, Doctor and Settings.
- Native GGUF model selection and chat routed through the desktop mobile gateway.
- Active conversation controls, including New chat.
- Agent & Capability Hub for Core, inference, cognition, Lean Algorithms, Market Desk and tool integrations.
- Market Desk for read-only observations, MT5 demo status, governed proposals and explicitly confirmed demo actions; live trading is not enabled by this mobile surface.
- System Doctor for dependency and managed-service identity diagnostics. Safe Cloud identity reconciliation is exposed only when the server reports it is allowed.
- Appearance settings include translucent glass surfaces, a persistent 0–90% transparency slider, ambient colour layers and a pulsing Niblit watermark/logo.

## Connectivity and identity

The Android client connects only to the private HTTPS gateway, normally:

`https://niblit.example-tailnet.ts.net`

The gateway must forward to the loopback mobile service at `127.0.0.1:8214`. The mobile service itself requires loopback requests; do not expose port 8214 directly to the Internet or weaken this check.

- Every authenticated API request uses `Authorization: Bearer <Client Portal session token>`.
- Login obtains the token from the existing Client Portal; signup remains pending administrator approval.
- The token and HTTPS gateway origin are persisted encrypted with an Android Keystore AES-GCM key. Passwords are not persisted.
- The server remains authoritative. The app verifies a remembered token against `/mobile/me` on startup and clears it after HTTP 401 or explicit logout.
- HTTP 403 is shown as an authorization/policy refusal and does not erase a valid session.
- HTTP 503 is shown as a gateway/upstream availability failure and does not erase a valid session.
- Request and response JSON use explicit UTF-8. Error response bodies are decoded as UTF-8 so the actual gateway detail and status can be surfaced.
- The client does not follow redirects for API requests and accepts only an HTTPS gateway origin without a path, query, fragment or embedded credentials.

## Build

The D-drive toolchain is used; build caches and temporary paths remain on D:

```powershell
$env:JAVA_HOME = 'D:\NiblitAIOS\toolchains\android\jdk17'
$env:ANDROID_HOME = 'D:\NiblitAIOS\toolchains\android\sdk'
$env:ANDROID_SDK_ROOT = $env:ANDROID_HOME
$env:GRADLE_USER_HOME = 'D:\NiblitAIOS\toolchains\android\gradle-home'
$env:TEMP = 'D:\NiblitAIOS\temp\niblit-android-052'
$env:TMP = $env:TEMP
.gradlew.bat --offline --no-daemon --console=plain :app:assembleDebug
```

The resulting APK is written to `app\build\outputs\apk\debug\app-debug.apk`. Copy it to a new versioned release filename; never overwrite an existing release artifact.

## Gateway checks and status semantics

- `GET /mobile/health` is an unauthenticated loopback health check.
- `GET /mobile/me` without a bearer token must return HTTP 401; this is expected and confirms the authentication boundary is active.
- HTTP 403 can indicate that a request did not arrive through the private loopback proxy or that the authenticated Client Portal role lacks the requested administrative permission. It must not be bypassed by the app.
- HTTP 503 indicates that the mobile gateway or an upstream dependency such as Core, Cloud inference or Client Portal is unavailable. The Doctor view is the supported diagnostic path.

## Device acceptance still required

The APK build and static artifact checks do not prove physical-device installation, biometric/device compatibility, an authenticated Client Portal session, model inference, or the complete end-to-end Market Desk workflow. Those require a phone-side install and authenticated acceptance run.
