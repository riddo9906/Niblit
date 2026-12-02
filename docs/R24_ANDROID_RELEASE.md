# R24 — Android Release Record

## Artifact

| Item | Value |
|---|---|
| Path | `D:\NiblitAIOS\releases\r24\niblit-mobile-v0.4.0-r24-debug.apk` |
| Mirror | `D:\NiblitAIOS\releases\android\niblit-mobile-v0.4.0-r24-debug.apk` |
| SHA-256 | `07b8f12a7efbfb5c79822e9d7fb4443cf2fed06c292e8ee6ed760462eaf53052` |
| Size | 856 446 bytes |
| Built | 29 November 2026 |

## Identity

| Property | Value |
|---|---|
| applicationId / namespace | `ai.niblit.mobile` |
| versionName | `0.4.0` |
| versionCode | `5` |
| minSdk / targetSdk / compileSdk | 26 / 35 / 35 |
| launchable activity | `ai.niblit.mobile.MainActivity` |
| label / icon | `Niblit AI` / `ic_niblit_windows` |
| permissions | `android.permission.INTERNET` only |
| `usesCleartextTraffic` | false |
| `allowBackup` | false |

Version was incremented from `0.3.0 (4)` — an existing scheme, not a new invention.

## Signing

```
Verifies
Verified using v2 scheme (APK Signature Scheme v2): true
Signer #1 certificate DN: C=US, O=Android, CN=Android Debug
Signer #1 certificate SHA-256: bbd801c0dd32d154327900b33197371d6edee29beeee5381c36bd05f44cbce58
```

This is a **debug-signed** artifact for personal device testing. It is not a
production-signed release and must not be described as one. No signing keys were
generated, modified or exposed.

## Toolchain

| Component | Version / path |
|---|---|
| Gradle | 8.9 (`D:/NiblitAIOS/toolchains/android/gradle/gradle-8.9`) |
| Android Gradle Plugin | 8.7.3 |
| Kotlin | 2.0.21 |
| JDK | Temurin 17 (`D:/NiblitAIOS/toolchains/android/jdk17`) |
| SDK | `D:/NiblitAIOS/toolchains/android/sdk` (platform 35, build-tools 34/35) |
| Gradle home | `D:/NiblitAIOS/toolchains/android/gradle-home` |

Build command:

```bash
cd D:/NiblitAIOS/repositories/Niblit/android/NiblitMobile
export JAVA_HOME=/d/NiblitAIOS/toolchains/android/jdk17
export ANDROID_HOME=/d/NiblitAIOS/toolchains/android/sdk
export GRADLE_USER_HOME=/d/NiblitAIOS/toolchains/android/gradle-home
/d/NiblitAIOS/toolchains/android/gradle/gradle-8.9/bin/gradle assembleDebug --no-daemon
```

Result: `BUILD SUCCESSFUL in 1m 9s`, 33 tasks.

## New operator surfaces (R24)

Added to the Market Desk page:

1. **Venue status** — loads `/mobile/venues/overview` and shows MT5 status, demo
   classification, balance, equity, open positions, live-execution state, Freqtrade
   dry-run reachability, Binance Testnet data availability, and the BTCUSDm bid/ask with
   quote age and an explicit `STALE — execution blocked` marker when applicable.
2. **Open demo positions** — `/mobile/venues/mt5/positions`, showing symbol, side, volume,
   entry, P/L, SL and TP.
3. **Governed demo trade** — proposes a bounded BTCUSDm intent, displays entry/SL/TP/risk/
   R:R, then a confirmation dialog approves and executes through Core. The result shows
   the broker retcode, order ticket, deal ticket, fill price and position verification.

## Gateway contract

Android never calls Core directly and never holds venue credentials.

| Mobile route | Auth | Forwards to |
|---|---|---|
| `GET /mobile/venues/overview` | session | `/api/venues/overview` (server/adapter fields stripped) |
| `GET /mobile/venues/mt5/market` | session | `/api/venues/mt5/market` (symbol allow-list) |
| `GET /mobile/venues/mt5/positions` | session | `/api/venues/mt5/positions` |
| `GET /mobile/venues/mt5/intents` | session | `/api/venues/mt5/intents` |
| `POST /mobile/venues/mt5/intents` | session + owner role | create intent |
| `POST /mobile/venues/mt5/intents/{id}/approve` | session + owner role | approve |
| `POST /mobile/venues/mt5/intents/{id}/execute` | session + owner role | execute |
| `POST /mobile/venues/mt5/positions/{ticket}/close` | session + owner role | close |
| `POST /mobile/venues/emergency-stop` | session + owner role | emergency stop |

The gateway additionally enforces loopback client origin and a fixed symbol allow-list
(`BTCUSDm`, `ETHUSDm`, `XAUUSDm`, `EURUSDm`).

## Device verification — BLOCKED

```
adb devices
List of devices attached
(empty)
```

No device or emulator was attached, so installation, launch, login, chat, market desk,
approval flow and reconnection were **not** verified on hardware. This is reported as
blocked, not passed.

## Known limitations

- Debug signature only.
- No instrumentation or UI tests were run; the project has no `androidTest` sources.
- Charting is not included; the app shows numeric venue state only.
- Market Desk still uses the R14 session surfaces alongside the new venue surfaces; these
  are not yet unified into one trading panel.
