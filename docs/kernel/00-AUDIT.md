# 00 — Niblit service audit

Measured 2026-12-13, 20:02 local time, on Windows, user Riyaad.
This document records what runs, who starts it, what it owns, who calls it, and
how it is authenticated. It is an audit, not a design. Evidence is a path and a
line, or a live probe taken at that time.

Read this with `01-IPC-CONTRACT.md`, `02-STATE-MACHINE.md`, `03-ROUTING.md` and
`04-PLAN.md` in the same folder.

---

## 0. How this was measured

| Evidence | Command / source |
|---|---|
| Listening sockets and owning PID | `netstat -ano` filtered to the Niblit ports |
| Program and full command line | `Get-CimInstance Win32_Process` by PID |
| Live route list | `GET http://127.0.0.1:8801/openapi.json` |
| Live health of 13 services | `urllib.request` GET to each health route |
| Start commands and env | `config/runtime.r23.json` (revision `r23.8`) |
| Code anchors | `grep -n` over `server.py`, `main.py`, `modules/`, `services/` |

Limits of this measurement:

- The command line does not show the working directory. The working tree for
  each service below comes from `config/runtime.r23.json` unless this document
  says otherwise. Where the config and the process could not be tied together,
  the entry is marked **(unverified)**.
- No service was started, stopped or queried with a write call. All probes are
  GET on health routes and one `GET /openapi.json`.

---

## 1. Inventory

| Port | Service | PID | Program and arguments | Start file (line) | Tree |
|---:|---|---:|---|---|---|
| 8801 | Core | 19180 | `C:\Python314\python.exe -m uvicorn server:app --host 127.0.0.1 --port 8801` | `server.py:79` (app), `server.py:4631` (`run_server`) | `repositories/Niblit` |
| 8791 | Cloud | 1968 | `D:\NiblitAIOS\runtime\cloud\venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8791` | `niblit-cloud-server/app/main.py` | `repositories/niblit-cloud-server` |
| 8792 | Lean analysis | 10116 | `C:\Python314\python.exe -m uvicorn niblit_lean_algos.analysis.api:app --host 127.0.0.1 --port 8792` | `niblit-lean-algos/niblit_lean_algos/analysis/api.py:28` | `repositories/niblit-lean-algos` |
| 8793 | MT5 adapter | 22836 | `Python310\python.exe -B services/mt5_adapter/app.py` | `services/mt5_adapter/app.py` | `repositories/Niblit` |
| 8794 | MCP gateway | 22844 | `C:\Python314\python.exe -m uvicorn modules.mcp_gateway_app:app --host 127.0.0.1 --port 8794` | `modules/mcp_gateway_app.py:21` | `repositories/Niblit` |
| 8795 | Gemini MCP gateway | 13144 | `integrations\niblit-gemini-mcp\.venv\Scripts\python.exe -m uvicorn gemini_edge_app:app --host 127.0.0.1 --port 8795` | `integrations/niblit-gemini-mcp/gemini_edge_app.py` | `integrations/niblit-gemini-mcp` |
| 8796 | Desktop Commander | 22460 | `niblit-desktop-commander\.venv\Scripts\python.exe ndc_serve_8796.py` | `ndc_serve_8796.py:10` | `repositories/niblit-desktop-commander` |
| 8797 | Local Model Edge | 8684 | `C:\Python314\python.exe -m uvicorn local_model_edge_app:app --host 127.0.0.1 --port 8797` | `integrations/local-model-mcp/local_model_edge_app.py` | `integrations/local-model-mcp` |
| 8798 | MCS | 22180 | `C:\Python314\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8798` | `worktrees/mcs-20261209/app/main.py` | `worktrees/mcs-20261209` |
| 8802 | VPS MCP edge (ChatGPT) | 4992 | `-m uvicorn modules.mcp_gateway_app:app --port 8802` | same module as 8794 | `repositories/Niblit` |
| 8803 | VPS MCP edge (Gemini) | 15872 | `-m uvicorn modules.mcp_gateway_app:app --port 8803` | same module as 8794 | `repositories/Niblit` |
| 8804 | VPS MCP edge backup (ChatGPT) | 12380 | `-m uvicorn modules.mcp_gateway_app:app --port 8804` | same module as 8794 | `repositories/Niblit` |
| 8805 | VPS MCP edge backup (Gemini) | 20236 | `-m uvicorn modules.mcp_gateway_app:app --port 8805` | same module as 8794 | `repositories/Niblit` |
| 8100 | Paper trading runtime | 14948 | `C:\Python314\python.exe main.py` | `niblit-lean-algos/main.py` | `repositories/niblit-lean-algos` |
| 8214 | Mobile gateway | 6320 | `C:\Python314\python.exe scripts/mobile-gateway-supervisor.py` | `scripts/mobile-gateway-supervisor.py` | `repositories/Niblit` |
| 8768 | Client Portal | 6320 | same process as 8214 (portal thread) | started by mobile gateway | `repositories/Niblit` |
| 8772 | Memory desk | 9820 | `C:\Python314\python.exe scripts/run-memory-desk.py` | `scripts/run-memory-desk.py` | `repositories/Niblit` |
| 8766 | llama.cpp | 11880 | `llama-server.exe -m D:\models\qwen2.5-coder-3b-instruct-q4_k_m.gguf --port 8766` with `--api-key-file runtime/client-portal/gguf-api-key` | toolchain binary | `toolchains/llama.cpp` |
| 8773 | llama.cpp | 13708 | `... Llama-3.2-1B-Instruct-Q4_K_M.gguf --port 8773` | toolchain binary | `toolchains/llama.cpp` |
| 8774 | llama.cpp | 26188 | `... qwen2.5-0.5b-instruct-q4_k_m.gguf --port 8774` | toolchain binary | `toolchains/llama.cpp` |
| 8775 | llama.cpp | 23264 | `... qwen2.5-0.5b-niblit-behaviour-v1-f16.gguf --port 8775` | toolchain binary | `toolchains/llama.cpp` |
| 5173 | Vite | 21544 | `node ... vite.js` | `niblit-ui/package.json` dev script | `repositories/niblit-ui` |
| 5180 | Vite | 1760 | `node ... vite.js --host 127.0.0.1` | same | `repositories/niblit-ui` |
| 5432 | PostgreSQL | 14100 | `com.docker.backend.exe services` | Docker container | host |
| 6432 | PgBouncer | 14100 | same Docker backend | Docker container | host |
| 6333 | Qdrant REST | 14100 | same Docker backend | Docker container | host |
| 6334 | Qdrant gRPC | 14100 | same Docker backend | Docker container | host |

Every socket above is bound to `127.0.0.1` or `[::1]`. 5173 binds `[::1]` only.

Each row has a detail section in §2: Core 2.1, Cloud 2.2, Lean 2.3, MT5 2.4,
MCP gateways 2.5, Desktop Commander 2.6, Local Model Edge 2.7, MCS 2.8, paper
2.9, mobile/portal 2.10, memory desk 2.11, llama.cpp 2.12, Vite 2.13, host
prerequisites 2.14.

### 1.1 Ownership, callers and auth at a glance

| Service | Owns | Called by (file:line) | Auth (mechanism; file:line) |
|---|---|---|---|
| Core 8801 | authority: identity, policy, tasks, command execution, trading risk, external boundary | `niblit-ui`; 8214 (`mobile_runtime_service.py`); MCP edges (`NIBLIT_CORE_URL`) | loopback + desktop-instance middleware `server.py:2030-2048`; operator origin + nonce `server.py:4686-4748`; bearer for `/v1/external` via `modules/external_identity.py` |
| Cloud 8791 | inference, model registry, llama.cpp supervision | `modules/llm_tool_loop.py:44`, `modules/native_llm_api.py:246`, `modules/native_memory_service.py:101`, `modules/mobile_runtime_service.py:28` | service token file `app/main.py:32-56` |
| Lean 8792 | features and rule signals | `modules/control_api.py:55`, `modules/evaluation_jobs.py:105`, `modules/internet/orchestrator.py:148` | optional bearer `api.py:28`; empty in config, so off |
| MT5 adapter 8793 | the only broker handle | `modules/venue_desk.py:32`; `modules/demo_autotrader.py` via Core sessions | loopback + peer PID/image `services/mt5_adapter/app.py:659-681` |
| MCP gateways 8794, 8795, 8797, 8802-8805 | transport only | remote clients (ChatGPT, Gemini, Freebuff, local model agent) | OAuth/JWT verified by Core (`modules/external_identity.py`); service key for shutdown `mcp_gateway_app.py:30-42` |
| Desktop Commander 8796 | desktop capture and input, own audit | `modules/desktop_commander_api.py` (mounted `server.py:4762`), `server.py:4843` | client tokens with action grants `niblit_desktop_commander/security/tokens.py`; `__main__.py:224-262` |
| MCS 8798 | read-only market views | UI (doc evidence: `docs/reviews/REVIEW_20261210.md:33`, **(unverified)** in code) | none found in the files read **(unverified)** |
| Paper runtime 8100 | paper account and paper API | Core sessions (`config/runtime.r23.json` `lean_trading_runtime`) | loopback; token behaviour **(unverified)** |
| Mobile 8214 / Portal 8768 | Android and portal gateway, portal session store | Android client, browser | portal session **(unverified)** |
| Memory desk 8772 | task admission, local tutor, retrieval | `modules/native_learning_gateway.py:27-33`, `modules/native_evidence_learning.py:29`, `modules/native_runtime_readiness.py:52,84` | loopback; token behaviour **(unverified)** |
| llama.cpp 8766, 8773-8775 | model server per GGUF | Cloud `niblit-cloud-server/app/llama_server_engine.py:42`; 8797 needs 8766 | `--api-key-file runtime/client-portal/gguf-api-key` |
| Vite 5173, 5180 | dev UI | browser, Tauri WebView | none; loopback only |
| Postgres 5432, PgBouncer 6432, Qdrant 6333/6334 | Cloud store, pool, vector projections | Cloud (`required_by: ["cloud"]`) | env or secret file for Postgres **(unverified)**; Qdrant none configured **(unverified)** |

### Live health at 20:02

| Port | Route | Status | Body (trimmed) |
|---:|---|---:|---|
| 8801 | `/health` | 200 | `{"status":"ok","service":"niblit","process_id":19180,"core_bound":true,...}` |
| 8791 | `/health` | 200 | `{"status":"ready","api_ready":true,"inference_ready":true,"default_model":"qwen2.5-coder-3b",...}` |
| 8792 | `/healthz` | 200 | `{"status":"ok","contract":"niblit.lean-analysis/1",...}` |
| 8793 | `/health` | 200 | `{"status":"ok","service":"niblit-mt5-adapter","pid":22836,"terminal_connected":true}` |
| 8794 | `/healthz` | 200 | `{"status":"ok","contract":"niblit.mcp-gateway/1",...}` |
| 8795 | `/healthz` | 200 | same contract |
| 8796 | `/healthz` | 200 | `{"ok":true,"app":"Niblit Desktop Commander","version":"1.1.0"}` |
| 8797 | `/healthz` | 200 | same contract as 8794 |
| 8798 | `/mcs/health` | 200 | `{"status":"ready","capability":"read_only_market_cognition","order_path":false}` |
| 8100 | `/health` | 200 | `{"backend":"paper","healthy":true,"state":"ready"}` |
| 8214 | `/mobile/health` | 200 | `{"status":"ok","service":"niblit-mobile-in-core","core_port":8801}` |
| 8772 | `/api/health` | 200 | `{"service":"niblit-memory-desk",...}` |
| 8768 | `/` | 200 | portal HTML |

---

## 2. Service detail

### 2.1 Core — 8801

**Starts at:** `server.py:79` (`app = FastAPI(...)`); served by
`server.py:4631` `run_server()`, which binds `NIBLIT_BIND_HOST` (default
`127.0.0.1`) and `PORT`.

**Size of the surface:** `server.py` is 5045 lines. It declares 86 `@app.*`
routes. It also mounts 14 routers at `server.py:4769-4793`
(`control_api`, `control_plane`, `market`, `artifacts`, `trading_control`,
`executor`, `model_providers`, `internet`, `memory`, `browser`, `observability`,
`desktop_commander`, `venue_desk`, `external`). The live
`/openapi.json` reports **265 paths**.

**Direct coupling:** 20 `from modules.` occurrences in `server.py`.
16 run at import time (`4752-4792`); 4 run inside functions (`1663`, `4815`,
`4836`, `5038`). This is the coupling the kernel plan must replace with one
loader, not with a rewrite.

**Owns:** identity, permission verdicts, task admission, command execution,
memory admission, trading risk and trade-intent approval, the external
capability boundary (`/v1/external`), MCP endpoint approval, and the operator
surfaces.

**Callers:**
- `niblit-ui` (Tauri + React) over loopback, origin-restricted
  (`server.py:57-77` CORS, `NIBLIT_UI_ORIGINS`).
- Mobile gateway 8214 → Core 8801 (`config/runtime.r23.json`, `mobile_gateway`
  env `NIBLIT_API_PORT=8801`; `8214/mobile/health` reports `core_port: 8801`).
- MCP gateways 8794, 8795, 8797, 8802-8805 → Core `/v1/external`
  (`modules/mcp_gateway_app.py:1-4`; `NIBLIT_CORE_URL` in config).
- Desktop Commander live proxy mounted at `server.py:4843`.

**Auth:**
- Loopback-only bind plus a desktop-instance middleware
  (`server.py:2030-2048`).
- `_require_loopback` for sensitive reads (`server.py:2050-2054`).
- Operator origin + `x-niblit-operator-nonce` on learning decisions
  (`server.py:4686-4748`).
- Bearer verification for `/v1/external` through
  `modules/external_identity.py` (JWT secret file `secrets/external-jwt.secret`).
- No global API key. Any local process can call most of the 265 paths. This is
  the largest auth gap in the system and is recorded as F6.

**Known defect (measured):** `POST /api/memory/search` returns
`503 {"error":"Memory framework is not enabled"}` at `server.py:3193-3204`
because `runtime_memory()` returned `None`, while the memory desk on 8772 was
healthy at the same moment. Two memory front doors disagree.

### 2.2 Cloud — 8791

**Starts at:** `niblit-cloud-server/app/main.py`. The service token is bound
from `NIBLIT_SERVICE_TOKEN_FILE` at `app/main.py:32-56`; a disagreement between
file and env is a startup refusal, not a warning.

**Owns:** model registry, llama.cpp supervision, OpenAI-compatible inference,
advisory reasoning.

**Callers:** Core `modules/llm_tool_loop.py:44`,
`modules/native_llm_api.py:246`, `modules/native_memory_service.py:101`,
`modules/model_providers_api.py:22`, `modules/mobile_runtime_service.py:28`.
Default in three of those files is `8791`; `multi_repo_orchestrator.py:646`
still defaults to `8000` (drift, F4).

**Auth:** service token (shared secret). Health route is open.

### 2.3 Lean analysis — 8792

**Starts at:** `niblit-lean-algos/niblit_lean_algos/analysis/api.py`. Access
control is described at `api.py:10`; token env at `api.py:28`; refusal at
`api.py:49`.

**Owns:** deterministic features and rule signals. Never touches a broker.

**Callers:** `modules/control_api.py:55`, `modules/evaluation_jobs.py:105`,
`modules/internet/orchestrator.py:148`.

**Auth:** optional bearer `NIBLIT_LEAN_SERVICE_TOKEN`. `config/runtime.r23.json`
sets it to `""`. When empty, the service is unauthenticated on loopback
(F6).

### 2.4 MT5 adapter — 8793

**Starts at:** `services/mt5_adapter/app.py`, Python 3.10 (Core runs 3.14,
which has no MetaTrader5 wheel — comment at `config/runtime.r23.json`,
`mt5_adapter.description`).

**Owns:** the only MetaTrader5 handle: account, symbols, ticks, rates,
positions, order send, position close/modify.

**Callers:** `modules/venue_desk.py:32` (`NIBLIT_MT5_ADAPTER_URL` default
`http://127.0.0.1:8793`); `modules/demo_autotrader.py` through Core sessions.

**Auth:** strongest in the system. `_guard()` checks loopback and then
`_is_core_peer()`, which compares the TCP peer PID and process image against
`NIBLIT_MT5_CORE_PID` / `NIBLIT_MT5_CORE_EXECUTABLE`
(`services/mt5_adapter/app.py:659-681`). Health is readable from loopback
without the peer check.

### 2.5 MCP gateways — 8794, 8795, 8797, 8802-8805

**Starts at:** `modules/mcp_gateway_app.py:21` (`app = build_http_app(...)`),
which wraps `modules/mcp_servers/niblit_gateway_server.py`. Same module for all
six local ports. 8795 and 8797 run it from other trees with
`PYTHONPATH` including `repositories/Niblit`.

**Owns:** transport only. Every tool call is authenticated and forwarded to
Core's governed external boundary (`mcp_gateway_app.py:1-4`).

**Callers:** ChatGPT, Gemini, Freebuff, the local model agent — remote clients
over Tailscale or cloudflared.

**Auth:** OAuth/JWT verified by Core (`NIBLIT_EXTERNAL_JWT_SECRET_FILE`);
per-client profile (`chatgpt.user`, `gemini.collaborator`, `localmodel.agent`).
The private shutdown route uses `X-Niblit-Service-Key`
(`mcp_gateway_app.py:30-42`).

### 2.6 Desktop Commander — 8796

**Starts at:** `ndc_serve_8796.py:10`, which calls
`niblit_desktop_commander.__main__.main(["serve","--port","8796"])`.

**Owns:** desktop capture and input actions, its own audit log, client tokens.

**Callers:** Core `modules/desktop_commander_api.py` (mounted at
`server.py:4762`), and Core's live proxy (`server.py:4843`).

**Auth:** client tokens with per-client action grants and a ceiling level 0-4
(`niblit_desktop_commander/__main__.py:224-262`,
`niblit_desktop_commander/security/tokens.py`). Loopback by default; remote
requires `NDC_ALLOW_REMOTE=1` plus a TLS proxy.

### 2.7 Local Model Edge — 8797

**Starts at:** `integrations/local-model-mcp/local_model_edge_app.py`. Uses
`llama.cpp` on 8766 and Core on 8801 (config `local_model_mcp.depends_on`).

**Auth:** same OAuth contract as the other MCP edges, subject `localmodel.agent`.

### 2.8 MCS — 8798

**Starts at:** `worktrees/mcs-20261209/app/main.py` per
`config/runtime.r23.json` (`mcs.directory`). Health route is `/mcs/health`;
`/health` is documented as `503 default_model_unavailable` in the config
description. Only `/mcs/health` was probed here.

**Working tree (unverified):** the process command line has no directory. The
config names the worktree; the process was not inspected for its open files.

### 2.9 Paper trading runtime — 8100

**Starts at:** `niblit-lean-algos/main.py`. Owns the paper account and the
paper API; never places live orders (config `lean_trading_runtime`).

**Auth:** loopback; token behaviour (unverified).

### 2.10 Mobile gateway 8214 and Client Portal 8768

**Starts at:** `scripts/mobile-gateway-supervisor.py` (PID 6320). One process
opens both ports; the config describes 8768 as "a thread inside the mobile
gateway process, not a separate process", and the shared PID confirms it.

**Owns:** the authenticated Android/portal gateway and the portal session store
(`NIBLIT_PORTAL_DB_PATH`).

**Callers:** Android client, browser.

**Auth:** portal session; the detail of the session check (unverified).

### 2.11 Memory desk — 8772

**Starts at:** `scripts/run-memory-desk.py`; the module can also start an
in-process server on 8772 (`modules/native_learning_gateway.py:27-33`).

**Owns:** task admission endpoint, local-tutor calls, retrieval used by the
knowledge and learning layers.

**Callers:** `modules/native_evidence_learning.py:29`,
`modules/native_runtime_readiness.py:52,84`, `modules/portal_learning.py:97`,
`modules/native_learning_gateway.py:27`.

**Auth:** loopback; token behaviour (unverified).

### 2.12 llama.cpp servers — 8766, 8773, 8774, 8775

**Starts at:** `toolchains/llama.cpp/build/bin/Release/llama-server.exe`, one
process per model, each with `--api-key-file runtime/client-portal/gguf-api-key`
(measured command lines, §1).

**Owns:** token generation for one GGUF file. It is a model server, not a
Niblit module. It has no Niblit state, no audit and no approval logic.

**Callers:** Cloud, which names `llama_server` as its inference backend and
supervises the binary (`niblit-cloud-server/app/llama_server_engine.py:42`,
`config/runtime.r23.json` `cloud.env.NIBLIT_LLAMA_SERVER_BIN`). Port 8766 is
also a declared dependency of 8797 (`config/runtime.r23.json`
`local_model_mcp.depends_on`). 8773-8775 are started outside the runtime config
(their ports do not appear in it); they are **(unverified)** as to who starts
them.

**Auth:** the `--api-key-file` value, checked by llama.cpp itself. Core does
not verify it.

### 2.13 Vite dev servers — 5173, 5180

**Starts at:** `niblit-ui` npm dev script (`vite.js`); 5180 is started by
`scripts/Start-Niblit-Stack.ps1` with `--host 127.0.0.1 --port 5180`
(`config/runtime.r23.json` `ui_dev`). 5173 is started by hand and is **not** in
the runtime config.

**Owns:** the React desktop UI in dev mode. It is not a release artifact
(`config/runtime.r23.json` `ui_dev.description`). It calls Core on 8801 and
nothing else.

**Callers:** a browser or the Tauri WebView in dev.

**Auth:** none. Dev server on loopback only.

### 2.14 Host prerequisites

PostgreSQL 5432, PgBouncer 6432 and Qdrant 6333/6334 are one Docker backend
process (PID 14100). They are not Niblit services.

**Owns:** Cloud's relational store, its connection pool, and vector
projections used for retrieval (config `host_prerequisites`,
`dependencies[qdrant].description`).

**Callers:** Cloud only for Postgres and PgBouncer (`required_by: ["cloud"]`);
Qdrant by any module that projects or reads vectors. How much Cloud uses
Postgres per request at runtime is **(unverified)**.

**Auth:** Postgres credentials come from Cloud's environment or secret files
(not read here); Qdrant on loopback has no auth configured in the files read
**(unverified)**.

---

## 3. Cold-start order and blocking points

`config/runtime.r23.json` `startup_order` (lines 7-21):

```
memory_desk, core, cloud, lean, mt5_adapter, desktop_commander,
local_model_mcp, mcs, mcp_gateway, mcp_gateway_gemini,
mobile_gateway, client_portal, lean_trading_runtime, ui_dev
```

`docs/COLD_START_CHECKLIST.md` §2 lists a different order and puts Core first.
Two documents disagree about the start order (F3). The configuration file is
what `scripts/Start-Niblit-Stack.ps1` executes; the checklist is prose.

Blocking points, in the order a start hits them:

1. **Port 8799 is reserved.** `config/runtime.r23.json` `reserved_ports`
   states that `modules/remote_activation_preflight.py` asserts no listener.
   A stray process there fails the start.
2. **Python split.** Core/Lean/MCP on `C:\Python314\python.exe`; MT5 adapter on
   a 3.10 toolchain venv; Cloud on `runtime/cloud/venv`. A missing interpreter
   is a hard stop before any health check.
3. **Memory desk first.** `startup_order` starts 8772 before Core, although
   Core's memory search does not use it at `server.py:3193` (F5).
4. **Cloud readiness up to 300 s** (`cloud.ready_timeout_seconds: 300`) and it
   requires a model manifest (`NIBLIT_MODEL_MANIFEST_REQUIRED=1`) plus
   `NIBLIT_LLAMA_SERVER_BIN`.
5. **Lean 60 s**, **Local Model MCP 90 s**, **MCS 120 s**, **Core 120 s**,
   **paper runtime 120 s**.
6. **Managed repository wait in the EXE path.** `main.py:582-593`
   (`_start_runtime_dependencies`) starts Cloud (and Lean when frozen) through
   `modules/multi_repo_orchestrator.py`; `main.py:645-651` then waits up to
   30 s for any entry in state `starting`, then continues. A slow Cloud burns
   30 s of boot and reports `degraded`, not an error.
7. **MT5 terminal sign-in** is a human step (`docs/COLD_START_CHECKLIST.md`
   §1). The adapter reports `terminal_connected: false` until a human signs in.
8. **Identity key.** Without `secrets/external-jwt.secret`, every external call
   fails with `identity_not_configured`; the gateways fail closed.

---

## 4. Findings

**F1 — One module, seven ports.** `modules/mcp_gateway_app.py` runs as 8794,
8795, 8797, 8802, 8803, 8804, 8805 — seven listeners across three trees. It is
transport. Six of the seven exist to give one remote client its own endpoint.
This is the first consolidation target: the plan keeps one loopback listener
(8794) and treats the VPS pair as deployment topology.

**F2 — The port map is the architecture.** Authority lives in Core, but every
capability it uses is reached through a loopback HTTP call with a different
credential per edge (service token, optional bearer, peer PID, OAuth). There is
no single call contract, so there is no single place to enforce L8.

**F3 — Start order drift.** `config/runtime.r23.json` and
`docs/COLD_START_CHECKLIST.md` §2 disagree on order and on which service is
first. Both are current documents.

**F4 — Default drift.** `modules/multi_repo_orchestrator.py:646` defaults Cloud
to `8000`; `modules/native_llm_api.py:246` and
`modules/mobile_runtime_service.py:28` default to `8791`. `8000` is not in the
running set. One wrong env var points Core at nothing.

**F5 — Two memory front doors.** Core's `/api/memory/search` answers 503 while
8772 is healthy (measured). `modules/external_api.py:462` and
`modules/native_llm_api.py:446` also define `/memory/search` on other routers.
Three implementations of one question.

**F6 — Authentication is per edge, not per call.** MT5 checks peer identity;
Cloud checks a shared token; Lean checks nothing when its token is empty; Core
checks almost nothing on the 265 local paths. Same machine, four answers to
"who is calling".

**F7 — Route count is understated.** The brief said 85 routes; the file has 86
`@app.*` decorators and the live schema has 265 paths. A migration gate must
freeze 265, not 85.

**F8 — The EXE bootstrapper still spawns.** `main.py:582-687` starts Cloud and
Lean as managed repositories, waits, and reports stages. The end state must
have one process load them in-process; today the packaged build spawns them.

**F9 — "One order a day" is not in the code.** A search of `modules/` for a
daily order cap found no implementation. What exists: `max_entries` per
session (`NIBLIT_MAX_SESSION_ENTRIES`, default 10, 3 for `exness_demo`) in
`modules/core_trading_sessions.py:36-51`, and `max_daily_loss_cash` in
`modules/mt5_live_orders.py:32-42`. A one-order-per-day rule must be added
during P4, behind L8, with its own test. Until then the blueprint must not
claim it exists.

**F10 — "One open position" holds only on the live path.**
`modules/mt5_live_orders.py:35` sets `max_open_live_positions: int = 1`;
`modules/core_trading_sessions.py:50` allows 5 demo positions
(`NIBLIT_MAX_OPEN_POSITIONS`, cap 5). Both are guardrails; they must stay
separate and be labelled by path.

**F11 — `kernel/` exists but is not wired.** `kernel/__init__.py` boots an
`IPCBus` and a `SyscallDispatcher`, and `kernel/ipc.py` is in-memory only
(thread queues). Nothing in `server.py` imports it. The blueprint reuses these
names and types; it does not create a second bus.

**F12 — `modules/platform_compat.py` already chooses transport.** It tries
AF_UNIX and falls back to loopback TCP
(`modules/platform_compat.py:50-134`). The IPC contract extends this decision
to named pipes on Windows rather than inventing a third option.

**F13 — Duplicate listeners for one product.**

| Product | Listeners | Evidence |
|---|---|---|
| MCP edge | 8794, 8795, 8797, 8802, 8803, 8804, 8805 | same module, six PIDs (§1) |
| Desktop UI (dev) | 5173, 5180 | two Vite processes; 5173 absent from `config/runtime.r23.json` |
| Mobile portal | 8214, 8768 | one PID 6320, two sockets |
| llama.cpp | 8766, 8773, 8774, 8775 | four processes, one toolchain, four models |
| Docker backend | 5432, 6432, 6333, 6334 | one PID 14100 |

**F14 — No port collision exists today.** No two listening services share the
same `address:port`. The duplication in F13 is the same code on different
numbers, not a bind conflict. The migration must not create one: P5 removes
six MCP listeners, and the remaining listener must keep 8794 exactly.

**F15 — Port count overstates process count.** 31 listening Niblit ports map
to 24 Niblit processes; 8768 and 8214 share one, and four llama.cpp servers
are model runtimes rather than Niblit modules. A migration gate that counts
ports will overstate the work.

---

## 5. Unverified

| Item | Why |
|---|---|
| Working directory of 8798 (and of 8794/8795/8802-8805) | Command line has no directory; not inspected through process handles |
| Cloud's live use of Postgres/Qdrant per request | Only config and code references read |
| Whether the packaged `niblit.exe` currently spawns Cloud and Lean | Read from `main.py`; the frozen build was not run |
| Auth inside 8772 memory desk, 8100 paper runtime, 8768 portal | Routes not read in depth |
| MCS `/health` behaviour (503 claim) | Only `/mcs/health` probed |
| Live value of `NIBLIT_LEAN_SERVICE_TOKEN` | Config says empty; process environment not read |
| Whether any process holds `D:\NiblitAIOS\worktrees\mcs-20261209` open | Requires handle inspection |
