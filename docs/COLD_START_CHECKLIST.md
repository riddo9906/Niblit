# Niblit cold-start checklist

This page lists what a fresh machine needs before the stack starts.
The start file is `scripts/Start-Niblit-Stack.ps1`.
It reads `config/runtime.r23.json` and follows `startup_order`.

Each prerequisite is marked **checked** (the file proves it) or **operator** (a human must do it).

## 1. Prerequisites

| Prerequisite | Needed by | Who checks it |
|---|---|---|
| Python 3.10 or newer on PATH | Core 8801, Lean 8792, MCP 8794, Desktop Commander 8796 | checked: start file prints the version |
| Python 3.14 at `C:/Python314/python.exe` | MCS 8798, Local Model MCP 8797, mobile gateway 8214 | checked: start file tests the path |
| Python 3.10 at `D:/NiblitAIOS/toolchains/mt5-adapter/Scripts/python.exe` | MT5 adapter 8793 | checked: start file tests the path |
| Python environment at `D:/NiblitAIOS/runtime/cloud/venv` | Cloud 8791 | checked: start file tests the path |
| Node 18 or newer | UI dev server 5180 | checked: start file prints the version |
| PostgreSQL on `127.0.0.1:5432` | Cloud memory and pgvector | checked: `pg_isready`; TCP if the tool is absent |
| PgBouncer on `127.0.0.1:6432` | Cloud connection pool | checked: TCP accept |
| Env files `D:/NiblitAIOS/.env`, `niblit-cloud-server/.env`, `.env.local` | Cloud and Core settings | operator: the file only checks that they exist |
| Secret files in `D:/NiblitAIOS/secrets` | Core, Cloud, MCP | checked: file names only, values never read |
| MT5 terminal binaries | MT5 adapter 8793, observer | checked: executor path exists |
| MT5 terminals signed in | MT5 adapter 8793, Cloud executor | operator: a human must sign in both terminals |
| GGUF model `D:/models/qwen2.5-coder-3b-instruct-q4_k_m.gguf` | llama.cpp 61096, then 8797 | checked: the file exists |
| llama.cpp `/health` on 61096 | Local Model MCP 8797 | checked: start file calls `/health` |
| Cloud model manifest approval | Cloud 8791 | operator: Cloud requires a manifest |

## 2. Start order

The order lives in `config/runtime.r23.json` under `startup_order`.
The file starts each service that is down and calls its health route.
If a service is not ready, the file stops and prints the reason.

| Order | Service | Port | Health route |
|---:|---|---:|---|
| 1 | Core | 8801 | `GET /health` |
| 2 | Cloud (needs PostgreSQL and PgBouncer) | 8791 | `GET /health` |
| 3 | Lean analysis | 8792 | `GET /healthz` |
| 4 | MT5 adapter (observe only) | 8793 | `GET /health` |
| 5 | Desktop Commander | 8796 | `GET /healthz` |
| 6 | Local Model MCP (needs llama.cpp 61096) | 8797 | `GET /healthz` |
| 7 | MCS | 8798 | `GET /mcs/health` |
| 8 | MCP gateway | 8794 | `GET /healthz` |
| 9 | Gemini MCP gateway | 8795 | `GET /healthz` |
| 10 | Mobile gateway | 8214 | `GET /mobile/health` |
| 11 | Client Portal | 8768 | `GET /` |
| 12 | Lean trading runtime (paper only) | 8100 | `GET /health` |
| 13 | UI dev server (only with `-WithUiDevServer`) | 5180 | `GET /` |

## 3. Commands

```powershell
# Start everything except the dev server.
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/Start-Niblit-Stack.ps1

# Include the Vite dev server on 5180. It is a dev server, not a release.
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/Start-Niblit-Stack.ps1 -WithUiDevServer

# Print the prerequisite table only. Start nothing.
powershell -NoProfile -ExecutionPolicy Bypass -File scripts/Start-Niblit-Stack.ps1 -CheckOnly
```

## 4. MCP identity

Core needs a verifier key, or every external call fails with `identity_not_configured`.
The start file gives Core this key by file path:

```
D:/NiblitAIOS/secrets/external-jwt.secret
```

The file sets `NIBLIT_EXTERNAL_JWT_SECRET_FILE` to that path for Core and for the MCP gateways.
The value is never printed, copied to config, or committed.

## 5. Port 8799

No Niblit service uses port 8799.
`config/runtime.r23.json` lists it under `reserved_ports`.
`modules/remote_activation_preflight.py` asserts that no listener exists.
The start file fails if something listens on 8799.

## 6. Trading rules

- 8100 runs paper trading only. The start file refuses a non-paper backend.
- The MT5 adapter is observe only. Do not send orders from this checklist.
- The start file never edits trading code and never restarts 8100 when it is healthy.

## 7. Health route references

- llama.cpp `GET /health` and `--port`: <https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md>
- Vite dev server flags `--host` and `--port`: <https://vite.dev/guide/cli>
- PostgreSQL `pg_isready`: <https://www.postgresql.org/docs/current/app-pg-isready.html>
- PgBouncer `listen_port` configuration: <https://www.pgbouncer.org/config.html>
- Uvicorn `--host` and `--port`: <https://www.uvicorn.org/settings/>
- MCP gateway `GET /healthz`: `docs/R27_MCP_API_CONTRACT.md`, line 8
- MCS `GET /mcs/health`: `niblit-cloud-server/docs/STEP_D_DEMO_RUNBOOK.md`, section 2B
- Client Portal on 8768: `docs/CLIENT_PORTAL.md`

## 8. Packaging findings, 2026-12-09

- `repositories/Niblit/niblit.spec` was last changed on 2026-12-08 08:54.
- `repositories/niblit-cloud-server/niblit-cloud-server.spec` was last changed on 2026-10-25 09:14.
- There is no single lockstep release version. `niblit-ui/package.json` says `0.1.0`, `src-tauri/tauri.conf.json` says `0.1.0`, the MCP gateway reports `1.0.0`, and the config revision is `r23.6`. A release cannot name one version for the whole bundle.
- The Cloud container file `niblit-cloud-server/Dockerfile` exposed `8000`, but the service listens on `8791`. It now exposes and runs `8791`.
- The installer was not rebuilt in this change.
