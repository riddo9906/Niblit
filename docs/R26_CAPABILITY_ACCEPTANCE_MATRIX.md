# R26 Capability Acceptance Matrix

Classification vocabulary: Designed · Implemented · Unit-tested ·
Contract-tested · Integration-tested · Runtime-verified · Packaged-verified ·
Blocked · Partial · Not implemented.

"Runtime-verified" means exercised against the live owning subsystem on this
machine, not against a mock.

| # | Capability | Owning subsystem | State | Evidence / limitation |
|---|---|---|---|---|
| 1 | Natural conversation (no tool) | Core `/chat` → Cloud → GGUF | Runtime-verified | "Reply with exactly one word: ready" → 200, reply `ready`, 19.0 s |
| 2 | Managed local GGUF inference | Cloud + llama.cpp 60756 | Runtime-verified | `niblit_model.executed_model = qwen2.5-coder-3b` |
| 3 | Explicit model selection + identity | Core → Cloud | Runtime-verified | requested `llama3.2-1b`, executed `llama3.2-1b`, `fallback:false`, 17.2 s |
| 4 | Multi-turn continuity / recall | Core chat + memory | Runtime-verified | said "codename HALCYON-7", next turn answered `HALCYON-7`, 10.4 s |
| 5 | Tool-assisted conversation | governed `LlmToolLoop` | Runtime-verified | planner chose `mcp_repository_inspect_repository`; real branch/HEAD/dirty returned; receipts appended; 117.2 s |
| 6 | Truthful failure behaviour | Core | Runtime-verified | unavailable inference returns 503 with a specific code, never a fabricated answer |
| 7 | Planner edge case (no answer text) | `modules/llm_tool_loop.py` | Unit-tested | 2 new regression tests; the old code raised the 502 |
| 8 | Governed capability registry | `core_tool_runtime` | Runtime-verified | 130 tools, 9 skills, 1 healthy MCP server (R25); unchanged |
| 9 | Desktop Commander read tools | `/desktop-commander/*` | Runtime-verified | 14 tools listed; status/workspace/audit respond |
| 10 | Desktop Commander workspace overview | `modules/desktop_commander.py` | Runtime-verified | was `TypeError`; now `status: ok` live + 1 regression test |
| 11 | Desktop Commander writes | workspace-only policy | Unit-tested | existing 21-test boundary suite passes; live workspace root is **empty**, so no live write was attempted |
| 12 | Window enumeration | `tool_list_windows` (Win32) | Runtime-verified | 21 real windows in **17.4 ms** (was >20 s); strict budget test + no-UIA structural test |
| 12a | Window subtree inspection | `desktop.inspect_window` (UIA) | Runtime-verified | by handle: 1 node / 61 ms; unknown title: `matched:false` / 110 ms |
| 13 | Memory retrieval / provenance | memory framework + Qdrant | Runtime-verified | 312 113 verified records; ~5.5 s per retrieval; citations returned |
| 14 | Memory admission | memory framework | Partial | read path verified; no admission was performed live |
| 15 | MT5 venue observation | `services/mt5_adapter` | Runtime-verified | DEMO Exness-MT5Trial10, balance 10 006.40 USD, 0 positions, live execution DISABLED |
| 16 | MT5 health truthfulness | `h_health` | Runtime-verified | cold start → `ok`, `terminal_connected:true`, 28 tests pass |
| 17 | Freqtrade integration | container 8080 | Runtime-verified | `DRY_RUN`, reachable, explicitly not Testnet execution |
| 18 | Binance Testnet execution | venue desk | **Blocked** | `NOT_CONFIGURED`; no API keys |
| 19 | Lean algorithms | `niblit-lean-algos` (C only) | Runtime-verified (2026-11-29, supersedes **Blocked**) | Historical entry said "nothing listening on 8792"; Lean is now managed by descriptor `r23.3`, doctor reports ready with `niblit.lean-analysis/1`, and a real Core→Lean request returned 5 algorithm versions + digests. See `docs/R26D_RUNTIME_OWNERSHIP.md`. |
| 19a | Governed Lean capability | `modules/lean_analysis_capability.py` on the existing loop | Runtime-verified | `run_lean_analysis` v1.0.0: schema, workspace boundary, `analysis:run` permission, audit. Live: 200 real bars → 5 signals, 32.9 ms, trace `8247013f…`, audit recorded. Refusals live: workspace denied, invalid OHLC, unknown key. 28 tests. Residual: no per-request auth at the loopback command boundary (Stage 6). |
| 20 | Control-plane inventory | `modules/control_api.py` | Runtime-verified | 7/7 mounted, 188 advertised paths, `source: openapi` |
| 21 | Browser workspace | Core `/browser/*` + Tauri host | Partial | session/inspection routes exist; desktop host only in the packaged app |
| 22 | Durable multi-step agent tasks | `modules/agent_task_engine.py` + `/api/tasks` + governed loop | Runtime-verified | live 4-step task: 2 steps run, approval gate hit, **Core restarted**, resumed, `COMPLETED` + `verify.passed`; 9/9 unit tests |
| 22a | Task pause / resume / cancel | task engine control actions | Unit-tested | pause checkpoint resumed by a fresh engine without repeating steps; cancel stops remaining steps |
| 23 | Attachments / extraction | `modules/chat_attachments.py` | Not verified this milestone | route present; not exercised |
| 24 | Desktop packaging | Tauri `niblit-ui` | **Blocked** | packaged `niblit-ui.exe` predates R25/R26; no current installer |
| 25 | Android APK | `builds/build-20261122-r15-dev1/android` | Package-verified (R25) | v0.4.1 / code 6, SHA-256 `b2a2eee0…e444`; gateway TLS+auth NOT verified |
| 26 | Unified trace identity | event bus + `request_id` | Partial | `request_id` carried through Core and tool events; no cross-service trace propagation proven |

## Chat acceptance corpus (measured)

Raw output: `D:/NiblitAIOS/r26-evidence/R26_chat_acceptance_after.json`.

| Case | HTTP | Seconds | Requested → executed | Result |
|---|---|---|---|---|
| A1 no-tool | 200 | 19.0 | coder-3b → coder-3b | `ready` |
| A2 model identity | 200 | 17.2 | llama3.2-1b → llama3.2-1b | correct answer, no fallback |
| A3 multi-turn setup | 200 | 14.4 | coder-3b (memory-save intent) | `Saved.` |
| A4 multi-turn recall | 200 | 10.4 | coder-3b → coder-3b | `HALCYON-7` |
| A5 tool-assisted | 200 | 117.2 | coder-3b → coder-3b | real branch + receipts |

Before the fixes, A4 returned **503** `project_file_inference_unavailable` and
the governed path could return **502** `final planner action did not include an
answer`.

Latency is the dominant remaining chat defect: 10–19 s for a no-tool reply and
117 s for a single tool turn. Memory retrieval (~5.5 s) plus planner and
argument inference account for it. Not acceptable for a conversational product
and is registered as R26-B01.

## Tests executed

| Command | Result |
|---|---|
| `pytest tests/test_llm_tool_loop.py` | 20 passed |
| `pytest tests/test_desktop_commander_r22.py tests/test_control_api.py` | 38 passed, 1 skipped |
| `pytest tests/test_mt5_bridge.py tests/test_mt5_orders.py tests/test_mt5_readonly_reconciliation.py` | 32 passed |

All runs used `PYTHONPATH=.` and a fresh `--basetemp` under
`D:/NiblitAIOS/r26-evidence/`.
