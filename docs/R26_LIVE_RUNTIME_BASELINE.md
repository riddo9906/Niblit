# R26 Live Runtime Baseline (Gate 0)

Measured on the Niblit Windows desktop, 2026-11-29. Commands and raw responses
are kept in `D:/NiblitAIOS/r26-evidence/`.

## Listening services

| Port | Service | PID | Verified |
|---|---|---|---|
| 8801 | Core (`python -m uvicorn server:app`) | 8996 | `/api/boot` 200 |
| 8791 | Cloud (`main.py`) | 19168 | `/health` ready, inference_ready |
| 8793 | MT5 adapter | 18444 | `/health` ok, DEMO attached |
| 60756 | llama.cpp server (`qwen2.5-coder-3b-instruct-q4_k_m.gguf`) | 3628 | model list via Cloud |
| 5173 | Vite UI (`C:/Users/Riyaad/Documents/GitHub/niblit-ui`) | 7772 | serving |
| 6333 / 6334 | Qdrant container | docker | healthy |
| 8080 | Freqtrade container | docker | DRY_RUN |
| 8769 / 8879 | Client + hybrid portals | docker | healthy |
| **8792** | Lean algorithms | — | **no listener (connection refused)** |

## Core contract probes

- `/api/boot` → 200, `ready:true`, 4 boot messages (1.5 s warm, 4.9 s first
  call after restart).
- `/api/control-plane/routers` → 7/7 mounted (`control` 17, `market` 30,
  `venues` 19, `capabilities` 6, `commands` 6, `desktop` 1, `boot` 1),
  `route_total: 188`, `source: openapi`.
- `/openapi.json` → **188** paths, while `app.routes` holds only 84 base
  routes because operator surfaces are mounted as sub-applications. Inventory
  must therefore be derived from `app.openapi()`.
- `/desktop-commander/status` → 14 tools, workspace root
  `D:\NiblitAIOS\workspace` (currently empty: 0 files, 0 directories),
  write scope `workspace_only`, 1 audit record.
- `/api/memory/framework` → enabled; 312 113 verified records, 2 330
  superseded, worker running. The earlier "did not respond within 4 s" probe
  was a timeout, not an outage: a real read takes ~5.5 s.
- `/api/venues/overview` → MT5 `healthy` DEMO Exness-MT5Trial10 balance
  10 006.40 USD, 0 open positions, `live_execution: DISABLED`; Freqtrade
  `DRY_RUN`; Binance Testnet `NOT_CONFIGURED` (no credentials), market data
  available; emergency stop inactive.

## Discrepancies reconciled

### MT5 health vs live reads — RESOLVED

`/health` reported `terminal_connected:false` / `degraded` while
`/v1/terminal`, `/v1/account` and the venue overview reported a signed-in DEMO
terminal. Cause: `h_health` used the bare `mt5.terminal_info()` call, which
only reflects a session this process already initialized, while every other
handler attaches through `_ensure_connected()`. A probe that arrived before
the first attaching request therefore saw a false negative.

Fix: `/health` now attaches through the same `_ensure_connected()` authority
and returns a structured `error` when the terminal genuinely cannot be
reached. Verified by cold start: the adapter restarted at PID 18444 and the
**first** `/health` call returned `status: ok, terminal_connected: true,
account_classification: DEMO, error: null`.

### Desktop Commander workspace overview — RESOLVED

`/desktop-commander/workspace` returned
`TypeError: tool_overview() takes 0 positional arguments but 1 was given`,
because the registry dispatches every handler as `handler(arguments)` and the
overview handler took none. Fixed in `modules/desktop_commander.py`; the live
route now returns `status: ok` with the verified workspace report.

### Core Chat 502 — RESOLVED

`/chat` returned 502 `tool_loop_error: final planner action did not include an
answer`. The governed planner could choose `action: "final"` with an empty
`final_answer`, which was treated as fatal. The planner is a selector, not the
answerer; an empty answer now means "no tool needed" and Core completes the
answer in a dedicated no-tool turn. See `R26_CAPABILITY_ACCEPTANCE_MATRIX.md`
for the acceptance corpus.

### Ordinary conversation misrouted to the project-file analyst — RESOLVED

"What is the project codename I just told you?" matched the project-file cue on
the bare word *project*, was routed into the forced-tool analyst, and returned
503 `project_file_inference_unavailable`. The cue now requires an inspectable
artefact (file/source/repository/…); "project" alone no longer routes.

### Unevaluated or still-open observations

- Lean algorithms: no listener on 8792. The repository exists only on C.
- Browser workspace "desktop host missing": the desktop host is the packaged
  Tauri app; a plain browser tab cannot provide it.
- Models workspace `NIBLIT_CLOUD_URL` not configured: Core resolves Cloud
  through `NIBLIT_CLOUD_SERVER_URL`; the two names are not interchangeable and
  the UI reads the other one.
- UI Automation window tools exceed their 20 s budget on this host
  (`uia_timeout`). The UIA worker thread itself answers in 0.1 s; the
  enumeration is what is slow.
