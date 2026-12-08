# Task Plan: Niblit Native LLM — build plan (extend, don't rebuild)

Durable roadmap for the approved plan `Niblit Native LLM — revised plan` / build plan v1
(owner: Riyaad, 2026-12-08). Source of record for code: `D:/NiblitAIOS/repositories/Niblit`
on `fix/exness-demo-readiness-20261118`.

## Goal

One chat surface served by a Niblit-owned checkpoint (`niblit-native-v0`) with the same
session, memory, tools and personality on every backend: a single context assembler builds
every prompt, a rule-based/classifier router picks the backend, GGUF experts are callable as a
tool with a one-hop cap, and every turn is reproducible from a saved trace.

## Next Step

Phase 6 is closed. The HTTP gate (`python scripts/native_llm_live_verify.py --json`) is green
9/9 against uvicorn + both real llama-servers, plus the 4096 primary rerun, and it is now the
release gate for the native path. Next: decide Phase 4 compute (rented GPU vs CPU-only) and run
SFT/DPO; the export path is already scripted.

## Current Phase

Phase 4 — Native checkpoint v0 (blocked on training compute; Phases 0–3 and 6 are complete
and gate-verified over HTTP).

## Phases

Each phase is verifiable. Status is `pending`, `in_progress` or `complete`; a phase stays
open while any of its items is unchecked.

### Phase 0: Baseline harness

- [x] Study the existing Niblit stack and map it onto the plan's six layers
- [x] Trace writer (`modules/chat_trace.py`) and replay CLI (`scripts/native_llm_trace_replay.py`)
- [x] 50-turn golden set with expected routes (`config/native_llm/golden_set.v1.jsonl`)
- [x] Replay twice: same route, diffable reply (replay diff test)
- [x] Route agreement on the golden set measured at 50/50 (gate ≥ 0.85)
- **Status:** complete

### Phase 1: Façade and backends

- [x] `POST /chat` and `POST /chat/stream` SSE contract plus `POST /chat/cancel`
- [x] Backend `kind`s (`llama_cpp`, `ollama`, `vllm`, `openai_compatible`, `mock`)
- [x] Registry-level serve-time sha256 verification (tampered GGUF refused)
- [x] Route events on the stream; client contract unchanged by backend swap
- **Status:** complete — all Phase 1 deliverables done, offline-tested, and live-verified
  (two-server swap, 2026-12-08; see *Live verification* below).

### Phase 2: Context assembler and memory

- [x] Versioned persona `config/persona/niblit-persona.v1.md` (immutable per release)
- [x] `modules/context_assembler.py` `assemble()` with per-segment `budget_report`
- [x] `/chat` prompts built only through `modules/chat_prompt.build_chat_prompt()`
- [x] Retrieval split from insertion so memory behaviour is preserved (`retrieve_memory`)
- [x] Persona never truncated; overflow drops verbatim turns first (unit tested)
- [x] 80-turn session still answers about an early turn (unit tested)
- **Status:** complete — all Phase 2 deliverables done, unit-tested, and live-verified
  (`NIBLIT_CONTEXT_TOKENS` = the server's real `n_ctx`, 2026-12-08).

### Phase 3: Router and expert tools

- [x] Rule-based router with schema-constrained output (`modules/chat_router.py`)
- [x] `consult_expert` tool, output capped before re-entering context (`modules/expert_tools.py`)
- [x] One delegation hop per turn, enforced at the offer site; hops recorded in `delegations`
- [x] Expert sees only the self-contained question, never the raw session
- [x] Degradation flag when a backend lacks `json_schema`
- **Status:** complete — all Phase 3 deliverables done, offline-tested, and live-verified
  (one real delegation to coder-3b on 8082, 2026-12-08).

### Phase 4: Native checkpoint v0

- [x] Curation pipeline (`scripts/native_llm_curate.py`): dedupe, PII scrub, session-level splits
- [x] Training driver, GGUF export and delegation KPI scaffolded (`scripts/native_llm_*.py`)
- [ ] Decide training compute (rented GPU hours vs approved CPU-LoRA budget)
- [ ] Run SFT + DPO and export `niblit-native-v0.Q4_K_M.gguf` with checksum
- [ ] Register the checkpoint and A/B it against the Phase 0 baseline
- **Status:** pending — blocked on compute; no CUDA device on this machine, CPU-only torch,
  and no usable ROCm build for gfx803 on Windows. Not started by design.

### Phase 5: Distillation and flywheel

- [ ] Nightly curation job wired to the trace corpus
- [ ] Weekly retrain gate
- [ ] Delegation-rate KPI dashboard; two consecutive releases with falling delegation rate
- **Status:** pending — depends on Phase 4.

### Phase 6: Hardening

- [x] Five-concurrent-session streaming check with a fake transport (5/5 isolated streams;
  `tests/test_chat_stream_hardening.py`) and live over HTTP (5/5, 1.66 s wall, 4.31 GiB peak)
- [x] Context-overflow behaviour verified on the live server: server `n_ctx=2048`, budget 2048,
  7/30 history turns kept, 1523/1536 used; rerun at `--ctx-size 4096` kept 24/30 with
  `prompt_tokens=2539` and 4.36 GiB peak. Default stays 2048 (measured, not adopted)
- [x] Backend killed mid-stream (and one that goes silent) ends in a clean, retryable
  `upstream_interrupted` / `upstream_timeout` error instead of a hung stream — fake transport
  and live over HTTP, against a real killed process and a real silent HTTP server
- [x] Policy and redaction fuzz tests (`tests/test_chat_policy_fuzz.py`, 24 seeds, 146 cases):
  every redaction rule inside nested traces, idempotence, totality/type stability, hostile
  retrieved memory and stored-history injection. The fuzz found one real gap — a stored history
  role could add a `system` segment — now confined in `context_assembler._history_turns`
- [x] Live smoke test of `/chat` on the Vulkan llama.cpp binding (prompt + budget report)
- **Status:** complete — offline hardening done and tested; the HTTP gate passed 9/9 on
  2026-12-08 against uvicorn plus both real llama-servers, plus the 4096 rerun.

## Live verification (complete, 2026-12-08, over HTTP)

One command: `python scripts/native_llm_live_verify.py --json` (exit 0 only when checks 1–9
pass; documented skip when the models or binary are absent). Evidence
`diagnostics/native-llm-live-20261208/results.json`. It starts the real app with uvicorn on
8777 and both roster servers on 8081/8082, plus a second app on 8778 and a silent HTTP server
on 8083 for the stall case. Both models and the runtime binary were hash-checked against
`repositories/niblit-cloud-server/config/` before serving; every process was stopped afterwards
and ports 8081/8082/8083/8777/8778 verified free.

| Check | Result |
|-------|--------|
| 1 Backend swap over HTTP | Pass — activation API moved 8081 → 8082; non-token frame sequence identical, only `route.expert`/per-request ids differ |
| 2 Context budget | Pass — `n_ctx=2048` = budget 2048, 7/30 history turns kept, 1523/1536 used, persona intact |
| 3 `consult_expert` | Pass — coder-3b on 8082, question-only prompt, 128-token cap, second hop refused, native 0.5B wrote the reply |
| 4 Dead backend mid-stream | Pass — real server killed, `upstream_interrupted`, `retry`+`partial`, partial text kept |
| 5 Silent backend | Pass — real silent HTTP server, one delta then silence, `upstream_timeout` with `partial: true` 5.5 s after the last token on a 5.0 s budget |
| 6 Five concurrent sessions | Pass — 5/5, 1.66 s wall, 4.31 GiB peak VRAM |
| 7 Governance trace | Pass — header id = frame ids = turn record; route/model/profile/runtime `b9205-dd7cad719`/budget/persona |
| 8 Client disconnect | Pass — closed after 3 deltas, gateway cancelled upstream, no orphan generation, no leaked connection, trace `cancelled` |
| 9 Incremental streaming | Pass — 512 frames over 10.75 s, max gap 1.099 s; SSE `text/event-stream`, `no-cache`, `x-accel-buffering: no` |

**Checks 1–9 are the release gate** for the native path; no native-LLM change ships without
them green against real servers.

## Key Questions

1. Which training path for Phase 4 — rented GPU hours, or an approved CPU-LoRA budget on a 1.7B base?
2. ~~What `--ctx-size` does the RX 580 Vulkan `llama-server` run?~~ **Answered:** 2048 for the
   0.5B primary (`--ctx-size 2048`) and 4096 for the coder-3b expert; the assembler budget now
   follows the active profile's `ctx_size`. Raising the primary to 4096 was measured (24/30
   history turns kept vs 7/30) but costs a doubled KV cache, so 2048 stays the default.
3. ~~Which GGUF experts are registered for `consult_expert`, and on which ports?~~ **Answered:**
   `qwen2.5-coder-3b` (role `expert`) on 127.0.0.1:8082, registered from
   `config/native_llm/models.yaml`; `qwen2.5-0.5b` is the primary on 8081.

## Decisions Made

| Decision | Rationale |
|----------|-----------|
| Extend the existing modules; do not create `niblit_llm/` | The plan's layers already exist in part; new packages would duplicate the gateway, memory and governance that work |
| Leave `modules/native_llm/` untouched | It is a separate numpy forward-pass experiment, not this stack |
| One prompt builder (`chat_prompt` → `assemble()`) for `/chat` | Template drift between serving and training is silent quality loss |
| Persona mandatory and never truncated; over-budget request refused with 413 | Better an explicit refusal than a prompt that silently lost the persona |
| Rule-based router first, classifier only after labelled traces | Router latency stacks on every turn; traces do not yet justify a model |
| One delegation hop per turn | Prevents the delegation spiral in the risk table |
| Memory retrieval split from insertion (`retrieve_memory`) | Keeps the existing governed loop's retrieval rules and citations intact |

## Errors Encountered

| Error | Attempt | Resolution |
|-------|---------|------------|
| `NameError: Path` in `server.py` governed-path helpers | 1 | Added `from pathlib import Path`; the swallowed exception had been disabling governed tool approvals |
| Stale test signatures after the assembler migration | 1 | Updated `tests/test_niblit_conversation.py`, `tests/test_desktop_model_chat.py` to the 3-tuple/`principal_context` contracts |
| Tests writing traces into the real corpus | 1 | `conftest.py` points `NIBLIT_CHAT_TRACE_DIR` at a temp dir |

## Notes

- Rule 2 applies to any repackage that follows: refresh the build tree from this repo first.
- Nothing in this plan is committed; the branch is dirty with this change set by design.
- Compute gate from the plan: serving, export and quantise run locally on the RX 580 Vulkan
  backend; training is the only part that needs different hardware.
