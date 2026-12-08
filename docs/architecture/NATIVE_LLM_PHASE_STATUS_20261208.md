# Native LLM build — phase status (2026-12-08)

Status of the approved plan (`Niblit Native LLM — revised plan`) against the tree
that actually exists. Source of record: `repositories/Niblit` on
`fix/exness-demo-readiness-20261118`. Nothing here repackaged an artefact; Rule 2
(pick the newest copy before building) has not been exercised yet.

## What was implemented in this change set

| Plan item | Where | State |
| --- | --- | --- |
| Trace writer + replay | `modules/chat_trace.py`, `scripts/native_llm_trace_replay.py` | Done |
| Trace wired into the streamed chat route | `modules/chat_stream.py`, `server.py` (`/chat/stream`) | Done |
| `/chat/cancel` by `request_id` | `server.py` | Done |
| Versioned persona + one assembler with budget report | `modules/context_assembler.py`, `config/persona/niblit-persona.v1.md` | Done |
| `/chat` prompt building through that assembler only | `modules/chat_prompt.py` (`niblit.chat-prompt/1`) | Done |
| Rule-based router, schema, one-hop budget | `modules/chat_router.py` | Done |
| `consult_expert` tool with capped output | `modules/expert_tools.py` | Done |
| `consult_expert` offered on the live loop, one-hop cap at the offer site, `delegations` in the trace | `modules/llm_tool_loop.py`, `modules/expert_tools.py`, `modules/core_tool_runtime.py`, `server.py`, `modules/chat_stream.py` | Done |
| Backend `kind`s + serve-time sha256 | `modules/native_inference_gateway.py` | Done |
| Model roles (`primary`/`expert`) and per-profile endpoints | `modules/native_llm_registry.py`, `modules/native_inference_gateway.py` | Done |
| Declarative roster (role, sha256, ctx, port, health path) verified into the registry | `config/native_llm/models.yaml`, `modules/native_model_roster.py` | Done |
| Structured-output / tools passthrough | `modules/native_inference_gateway.py` (`chat(response_format=..., tools=...)`) | Done |
| Golden set (50 turns) | `config/native_llm/golden_set.v1.jsonl` | Done |
| Curation, training driver, GGUF export, KPI | `scripts/native_llm_curate.py`, `native_llm_train.py`, `native_llm_export_gguf.py`, `native_llm_delegation_kpi.py` | Scaffolded; no training run |

## Verified measurements

- **Golden-set route agreement:** 50/50 turns (1.0), gate is ≥ 0.85 —
  `python scripts/native_llm_trace_replay.py golden`.
- **Curation:** six synthetic traces → 4 kept, 1 failed dropped, 1 duplicate
  dropped, split 2/2 by session; emails in the answers were replaced with
  `[redacted-email]` in both splits.
- **Export preflight:** `convert_hf_to_gguf.py` resolves; `llama-quantize` is
  found at the WinGet llama.cpp package, not the local build tree (the local
  build still needs `--target llama-quantize`).
- **Training preflight:** `trl`, `peft`, `datasets`, `accelerate` are missing;
  `torch.cuda.is_available()` is false. The driver reports this and refuses to
  run without `--execute` and an explicit `--allow-cpu`.

## Live verification (2026-12-08, over HTTP)

Harness: `scripts/native_llm_live_verify.py`. One command,
`python scripts/native_llm_live_verify.py --json`: exit 0 when every check passes, exit 1 on
any failure, and a documented skip (`"status": "skipped"`, exit 0) when the GGUF files or the
llama.cpp binary are absent, so a GPU-less CI box does not fail the build. Evidence:
`diagnostics/native-llm-live-20261208/` (`results.json`, both server logs, per-turn trace); held locally and deliberately not committed, because it embeds the assembled prompt, persona text and server logs and this repository is public.

The gate does not call modules in-process. It starts the real app with
`python -m uvicorn server:app` on 127.0.0.1:8777 and both roster servers,
`qwen2.5-0.5b` on 8081 (`--ctx-size 2048`) and `qwen2.5-coder-3b` on 8082 (`--ctx-size 4096`),
both `--jinja` on llama.cpp 9205 Vulkan, then drives `/chat/stream` and
`/api/v1/inference/chat` with an HTTP client. A second real app on 8778 plus a real HTTP server
that streams one delta and then goes silent on 8083 provide the stall case. All three runtime
and model hashes were checked against
`repositories/niblit-cloud-server/config/{llama-runtime.windows.json,model-artifact-identities.json}`
before serving.

| Check | Result |
| --- | --- |
| 1 Backend swap over HTTP | Pass — `POST /api/v1/inference/activate` (200) moved the active endpoint 8081 → 8082; the non-token frame sequence is identical (`status, route, status, usage, done, done_marker`), and only `route.expert` plus per-request ids differ |
| 2 Context budget | Pass — server `n_ctx=2048`, assembler budget 2048, 7/30 history turns kept, 23 dropped, 1523/1536 used, persona v1 intact |
| 3 `consult_expert` | Pass — one hop to coder-3b, question-only prompt, 128-token cap, second hop refused, native 0.5B wrote the reply |
| 4 Dead backend mid-stream | Pass — server killed mid-stream; `upstream_interrupted` with `retry`/`partial`, partial text kept |
| 5 Silent backend | Pass — real upstream sent one delta then went silent; `upstream_timeout` with `partial: true`, error 5.5 s after the last token on a 5.0 s idle budget |
| 6 Five concurrent sessions | Pass — 5/5 distinct turns answered, 1.66 s wall, 4.31 GiB peak dedicated VRAM |
| 7 Governance trace | Pass — the `x-niblit-trace-id` request header, the frame ids and the turn record are one id; record carries route, model, profile, runtime `b9205-dd7cad719`, budget report and persona v1 |
| 8 Client disconnect | Pass — SSE closed after 3 deltas; the gateway cancelled the upstream, llama-server showed no orphan generation (all slots idle), no leaked connection remained, and the turn trace ends `cancelled`, not `ok` |
| 9 Incremental streaming | Pass — 512 token frames spread over 10.75 s (max gap 1.099 s, 383 distinct arrival instants), not one flush at the end; response headers `text/event-stream`, `no-cache`, `x-accel-buffering: no` |

**Checks 1–9 are the release gate for the native path.** No native-LLM change ships without
them green against real servers. `python scripts/native_llm_live_verify.py --json` is the
command; a documented skip is the only acceptable non-green result.

### Context size: 2048 vs 4096

| Primary `--ctx-size` | History kept | Dropped | Budget used | Server `prompt_tokens` | Peak dedicated VRAM |
| --- | --- | --- | --- | --- | --- |
| 2048 (default) | 7/30 | 23 | 1523/1536 | 1234 | 4.31 GiB (5 concurrent sessions) |
| 4096 (rerun) | 24/30 | 6 | 3223/3584 | 2539 | 4.36 GiB (single turn) |

Raising the primary to 4096 recovers 17 of the 23 dropped history turns for this 30-turn
session, at the cost of doubling the KV-cache reservation while the 3B expert must still fit
beside it on the 8 GiB card. The default stays **2048**: the larger window was measured, not
adopted.

Two live bugs were found and fixed:

- Cleanup called a sync `close()` on an httpx async response, whose `RuntimeError` masked
  `upstream_timeout` and fell through to the buffered path. `modules/chat_stream.py` now
  suppresses cleanup errors and cannot fall back once any delta was sent; regression test
  `test_cleanup_failure_cannot_mask_the_idle_timeout`.
- The assembler defaulted to an 8192-token window instead of the serving context. A
  `NIBLIT_CONTEXT_TOKENS` budget larger than the server's `--ctx-size` builds prompts the
  runtime must truncate. `context_token_budget()` now falls back to the active profile's
  `ctx_size`, so the budget follows the profile that is actually serving.

## Tests added

- `tests/test_chat_trace.py` — writer/roundtrip, secret redaction, replay diff,
  session split, SFT export.
- `tests/test_context_assembler.py` — ordering, persona never truncated, budget
  exhaustion, 80-turn history dropping, deterministic output.
- `tests/test_chat_router.py` — rules per route, schema/response_format,
  validation failures, one-hop budget.
- `tests/test_expert_tools.py` — caps, one hop, refusal handling, tool-call args.
- `tests/test_llm_tool_loop_delegation.py` — the tool is offered to the planner,
  a hop is recorded in `delegations` and the tool trace, a second hop is not
  offered in the same turn, a refused expert is recorded and still spends the
  hop, and no expert means the tool is not registered.
- `tests/test_native_backend_kinds.py` — mock kind (no HTTP), checksum refusal
  and caching, missing file, unknown kind, Ollama health route, structured
  payload passthrough.
- `tests/test_chat_stream_route_trace.py` — route frame ordering, usage frame,
  trace record, decider/writer failure isolation.
- `tests/test_chat_prompt.py` — persona/guidance/memory/history ordering, the
  existing retrieval rules and citations preserved, the not-found notice kept as
  trusted system text, skipped retrieval never calling the gateway, the governed
  loop using a prebuilt prompt verbatim without a second augmentation, `/chat`
  writing one trace whose `budget_report` and prompt match what the model saw,
  and an over-budget prompt returning 413 instead of being truncated.

Run: `python -m pytest -q tests/test_chat_trace.py tests/test_context_assembler.py
tests/test_chat_router.py tests/test_expert_tools.py tests/test_llm_tool_loop_delegation.py
tests/test_native_backend_kinds.py tests/test_chat_stream_route_trace.py
--basetemp=D:/NiblitAIOS/tmp/t-plan`.

## Not done, and why

- **P4 training (SFT/DPO) and the `niblit-native-v0` checkpoint:** blocked on
  compute. This machine *can* serve: llama.cpp 9205 (`dd7cad719`, ggml-vulkan)
  answers on the Radeon RX 580 (8 GiB) over Vulkan, and that path is verified
  live (see `diagnostics/native-llm-live-20261208/results.json`). It cannot
  *train*: `torch` is CPU-only with no CUDA device, and there is no usable ROCm
  build for gfx803 (Polaris) on Windows. Renting a GPU remains the recommended
  path. The driver and curate/export steps exist so the run is a command, not
  new code.
- **`consult_expert` live delegation:** exercised on 2026-12-08 against
  `qwen2.5-coder-3b` on 127.0.0.1:8082. The expert received only the
  self-contained question, the answer was capped at 128 tokens (521 chars), a
  second hop was refused, and the final reply came from the native
  `qwen2.5-0.5b`. See *Live verification* below.
- **UI:** the chat UI lives outside this repo copy; no client change was made.

## Follow-ups, in order

1. ~~Verify the assembled prompt and the budget report against a real llama.cpp
   (`ggml` Vulkan) answer on the RX 580, and check the budget against the server's actual
   `--ctx-size`.~~ Done 2026-12-08 over HTTP; see *Live verification*.
2. Decide compute (rented GPU vs CPU-only 1.7B) and run P4; export is already
   scripted.
3. Run the replay CLI against real traces from the live loop before claiming the
   routing and delegation numbers generalize.
