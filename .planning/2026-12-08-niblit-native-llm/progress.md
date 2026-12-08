# Progress Log

Chronological record for the Native LLM build plan.

## Session: 2026-12-08

### Phase 0: Baseline harness

- **Status:** complete
- Actions taken:
  - Mapped the existing Niblit stack against the plan's six layers before writing code.
  - Added the turn trace writer and the replay CLI; captured the 50-turn golden set.
  - Measured golden-set route agreement at 50/50 (gate is ≥ 0.85).
  - Added replay-diff, redaction and session-split tests.
- Files created/modified:
  - `modules/chat_trace.py`, `scripts/native_llm_trace_replay.py`
  - `config/native_llm/golden_set.v1.jsonl`
  - `tests/test_chat_trace.py`

### Phase 1: Façade and backends

- **Status:** complete — all Phase 1 deliverables done, offline-tested, and live-verified on
  2026-12-08 (two llama.cpp Vulkan servers, swap proved — see *Live verification*).
- Actions taken:
  - Wired the trace into the streamed route and confirmed `POST /chat/cancel` by `request_id`.
  - Added backend `kind`s plus serve-time sha256 verification to the gateway.
  - Added structured-output / tools passthrough and route frames on the stream.
- Files created/modified:
  - `modules/native_inference_gateway.py`, `modules/chat_stream.py`, `server.py`
  - `tests/test_native_backend_kinds.py`, `tests/test_chat_stream_route_trace.py`

### Phase 2: Context assembler and memory

- **Status:** complete — all Phase 2 deliverables done, unit-tested, and live-verified on
  2026-12-08 (`NIBLIT_CONTEXT_TOKENS` set from the server's real `--ctx-size` — see
  *Live verification*).
- Actions taken:
  - Added the versioned persona and the single assembler with a per-segment budget report.
  - Routed every `/chat` prompt through `chat_prompt.build_chat_prompt()`.
  - Split retrieval from insertion so the governed loop kept its citations and notices.
  - Refused over-budget prompts with 413 instead of truncating the persona.
  - Fixed a pre-existing missing `from pathlib import Path` in `server.py`.
- Files created/modified:
  - `modules/context_assembler.py`, `modules/chat_prompt.py`, `modules/chat_stream.py`,
    `modules/memory_laboratory/context.py`, `modules/llm_tool_loop.py`, `server.py`
  - `config/persona/niblit-persona.v1.md`
  - `tests/test_chat_prompt.py`, `tests/test_context_assembler.py`
  - `conftest.py`, `tests/test_niblit_conversation.py`, `tests/test_desktop_model_chat.py`

### Phase 3: Router and expert tools

- **Status:** complete — all Phase 3 deliverables done, offline-tested, and live-verified on
  2026-12-08 (one real delegation to the coder-3b expert on 8082 — see *Live verification*).
- Actions taken:
  - Added the rule-based router with a validated schema and one-hop budget.
  - Added `consult_expert` with capped output, offered only for the active binding and
    withdrawn once the hop is spent; hops are written to `delegations` in the trace.
- Files created/modified:
  - `modules/chat_router.py`, `modules/expert_tools.py`, `modules/core_tool_runtime.py`,
    `modules/llm_tool_loop.py`
  - `tests/test_chat_router.py`, `tests/test_expert_tools.py`,
    `tests/test_llm_tool_loop_delegation.py`

### Live verification (Phase 6, 2026-12-08)

- **Status:** complete — 7/7 checks passed in-process against real llama.cpp Vulkan servers.
  Superseded by the HTTP gate below, which reruns 1–7 through uvicorn and adds checks 8–9.
- Harness: `scripts/native_llm_live_verify.py`. Evidence: `diagnostics/native-llm-live-20261208/`
  (`results.json`, both `llama-server-*.log` files, `traces/`). Runtime and both models were
  hash-checked against `repositories/niblit-cloud-server/config/{llama-runtime.windows.json,
  model-artifact-identities.json}` before anything was served:
  - `llama-server.exe` `fc0e4cb4…` = manifest, build `9205 (dd7cad719)`, Vulkan backend.
  - `qwen2.5-0.5b-instruct-q4_k_m.gguf` `74a4da8c…`, 491,400,032 B = manifest.
  - `qwen2.5-coder-3b-instruct-q4_k_m.gguf` `724fb256…`, 2,104,932,800 B = manifest.
- Servers: primary `qwen2.5-0.5b` on 127.0.0.1:8081 `--ctx-size 2048 --jinja`, ready in 1.58 s;
  expert `qwen2.5-coder-3b` on 127.0.0.1:8082 `--ctx-size 4096 --jinja`, ready in 2.66 s. Both
  registered through the Core registry from `config/native_llm/models.yaml` (role + sha256 +
  per-profile endpoint); no serving path reads the YAML directly.
- Results, one check at a time:
  1. **Backend swap — pass.** Same request streamed before/after activating the expert as the
     registry primary; frame sequence identical (`status, route, status, token…, usage, done`),
     no error frames, and the only differing frame field was `route.expert`
     (`qwen2.5-0.5b` → `qwen2.5-coder-3b`). Endpoint followed the registry
     (8081 → 8082). 2114 vs 2065 chars, 11.46 s vs 19.99 s.
  2. **`NIBLIT_CONTEXT_TOKENS` vs `--ctx-size` — pass.** Server `/props` reported `n_ctx=2048`;
     the env budget equalled it (2048), assembler budget 1536 after the 512-token reserve, used
     1523. 30 history turns in → 7 included, **23 dropped**; 8/8 memory items kept; persona v1
     (1480 chars, 370 tokens) byte-identical in `messages[0]`. The server reported
     `prompt_tokens=1234`, `completion_tokens=64` for the assembled prompt.
  3. **`consult_expert` — pass.** Exactly one hop to `qwen2.5-coder-3b` on 8082; its recorded
     request was `[{role: user, content: <question>}]` — the session was not sent; 128-token cap
     honoured (521 chars, not truncated at 2400); a second hop raised
     `delegation_limit: at most one expert hop per turn`; the final reply came from
     `qwen2.5-0.5b`.
  4. **Dead backend — pass.** `taskkill` on the primary mid-stream ended the turn in 0.39 s with
     `upstream_interrupted`, `retry: true`, `partial: true`, 90 partial chars kept, `done.error`
     true, terminal `[DONE]`; the buffered path was never called.
  5. **Stall — pass.** Real silent-after-one-delta socket: `upstream_timeout` at 2.02 s with
     `idle_timeout=2.0`, `retry: true`, `partial: true`.
  6. **Five concurrent sessions — pass.** 5/5 answered by `qwen2.5-0.5b`, distinct correlation
     ids, wall clock 3.24 s total (per-session 1.44–3.24 s); peak dedicated VRAM from the Windows
     GPU perf counter **4,795,617,280 B (4.47 GiB)**.
  7. **Governance — pass.** One `trace_id` for the turn, route `expert`, model
     `qwen2.5-0.5b` + profile `qwen2.5-0.5b:v2:…` + runtime `b9205-dd7cad719`, budget
     `max_context_tokens=2048`, one delegation record, outcome `ok`; `consult_expert` exists only
     as the governed loop's delegation capability (registered, delegation-marked, per-turn hop
     budget), and no other tool ran.
- Both servers were stopped afterwards; `ports_free_after` = `{8081: true, 8082: true}` and no
  `llama-server` process remained.
- One production bug was found and fixed by check 5: cleanup called the sync `close()` on an
  httpx async response, whose `RuntimeError` masked `upstream_timeout` and fell through to the
  buffered path. `chat_stream` now suppresses cleanup errors and can no longer fall back once any
  delta has been sent; regression test `test_cleanup_failure_cannot_mask_the_idle_timeout`.
- Code changes the live checks required (all in the Core tree):
  - `modules/native_llm_registry.py` — `role` (`primary`/`expert`) on a model record and
    `set_active_profile()` so an inactive expert can still carry its own validated profile.
  - `modules/native_inference_gateway.py` — bindings carry their profile's `endpoint`;
    `expert_binding()` serves a verified `role: expert` model from its own port while another
    model is active (a non-expert still gets `model_not_active`); refusal detail is on the
    exception, not only the audit row.
  - `modules/native_model_roster.py` + `config/native_llm/models.yaml` — the declarative roster
    that hash-verifies and registers both models (the gateway still reads only the registry).
  - `scripts/native_llm_live_verify.py` — the harness above.
  - `tests/test_native_inference_gateway.py` — expert endpoint routing and the non-expert refusal.

### Live verification over HTTP (Phase 6 close-out, 2026-12-08)

- **Status:** complete — 9/9 plus the 4096 rerun, exit 0.
- Everything above ran by importing the modules. The close-out reran checks 1–7 through the real
  app (`python -m uvicorn server:app` on 127.0.0.1:8777) with both roster `llama-server`s on
  8081/8082, and added two checks the in-process pass could not make:
  - **8 Client disconnect — pass.** SSE stream closed after 3 deltas; the gateway cancelled the
    upstream, every `llama-server` slot returned to idle (no orphan generation), no connection to
    8081 remained, and the turn trace ended `cancelled`, not `ok`.
  - **9 Incremental streaming — pass.** 512 token frames arrived over 10.75 s (max gap
    1.099 s, 383 distinct arrival instants) instead of one flush at the end; the response
    carried `text/event-stream`, `no-cache` and `x-accel-buffering: no`.
  - **Trace propagation — pass.** `x-niblit-trace-id` from the request header is the same id on
    the frames and in the turn record, with route, model, profile, runtime `b9205-dd7cad719`,
    budget report and persona v1.
- Backend swap now goes through `POST /api/v1/inference/activate` (200), not a registry edit.
- Context rerun at `--ctx-size 4096`: **24/30** history turns kept (vs 7/30 at 2048), 3223/3584
  budget used, server `prompt_tokens=2539`, peak dedicated VRAM 4.36 GiB on a single turn. The
  2048 default is unchanged: the KV cache doubles for that gain.
- Gate: `python scripts/native_llm_live_verify.py --json` — exit 0 only when checks 1–9 pass,
  exit 1 naming failures, exit 0 with `"status": "skipped"` when models/binary are absent.
- Two more fixes came out of it: the gateway's `done` event now carries `runtime_version` and
  `kind`; and `context_token_budget()` follows the active profile's `ctx_size` instead of
  defaulting to 8192, so the assembler never builds a prompt larger than the serving window.
- Harness-side bugs found while making it a gate (not production): per-request `__at`/`trace_id`
  were counted as backend differences; the idle assertion measured prompt assembly as well as
  silence; and the evidence directory accumulated traces across runs, so a trace id matched
  twice. Fixed by comparing non-token frame kinds, measuring last-token→error gap, and clearing
  `traces/` at run start.
- Every process was stopped afterwards; ports 8081/8082/8083/8777/8778 verified free.

### Phase 4: Native checkpoint v0

- **Status:** pending — blocked on training compute
- Actions taken:
  - Scaffolded curation, the training driver, GGUF export and the delegation KPI.
  - Confirmed `convert_hf_to_gguf.py` resolves; `llama-quantize` found in the WinGet
    llama.cpp package rather than the local build tree.
  - Recorded that `trl`/`peft`/`datasets`/`accelerate` are absent and CUDA is unavailable.
- Files created/modified:
  - `scripts/native_llm_curate.py`, `scripts/native_llm_train.py`,
    `scripts/native_llm_export_gguf.py`, `scripts/native_llm_delegation_kpi.py`

### Phase 5: Distillation and flywheel

- **Status:** pending — depends on Phase 4
- Actions taken: none yet.

### Phase 6: Hardening

- **Status:** complete — offline items done, the HTTP gate passed 9/9 on 2026-12-08 and the
  4096 context rerun is recorded (see *Live verification over HTTP* above).
- Actions taken:
  - Added `UpstreamInterrupted` to `modules/chat_stream.py` plus a bounded per-read idle
    timeout (`idle_timeout`, default 30 s). Every exit path now closes the stream iterator
    and the upstream response, so a dead backend's work stops instead of writing into a void.
  - A backend killed after the first delta now ends the turn with `error.code =
    "upstream_interrupted"`, `retry: true`, `partial: true`, a `done` frame carrying `error`
    and `retry`, the usual `usage` frame and the terminal `[DONE]`. It deliberately does not
    fall through to the buffered path, so partial text is never spliced onto a different
    answer, and `sync_runner` is not called.
  - A backend that goes silent without closing (`upstream_timeout`) ends the turn after
    `idle_timeout` instead of holding the stream open indefinitely.
  - Added `tests/test_chat_stream_hardening.py` with a fake transport for each failure and a
    five-session concurrent check that asserts no frame crosses sessions.
  - Added `tests/test_chat_policy_fuzz.py`: 24 seeded cases per invariant, 146 tests total.
    Covers every redaction rule (`sk-` keys, bearer tokens, `api_key`/`token`/`password`/
    `secret` assignments, emails, phone numbers) inside nested trace payloads, redaction
    idempotence, totality and type stability on mixed/adversarial values (control characters,
    RTL overrides, CJK, emoji, 20k-char strings), hostile retrieved memory that tries to become
    a policy segment, stored-history role injection, and single-line redacted SFT export.
  - The fuzz found one real gap: `_history_turns` passed any caller-supplied role through, so a
    stored transcript could add a `system` segment after the persona. `modules/context_assembler.py`
    now allowlists `user`/`assistant`/`tool` and downgrades anything else to `user`, keeping the
    text as data rather than dropping it.
  - The live stall check found a second gap: cleanup ran a sync `close()` on an httpx async
    upstream, and the resulting `RuntimeError` replaced `upstream_timeout` with
    `stream_unavailable`, after which the buffered answer was spliced onto the partial text.
    Cleanup errors are now suppressed, and any exception after a delta ends the turn with the
    retryable partial `upstream_interrupted` error instead of falling back.
- Files created/modified:
  - `modules/chat_stream.py`, `modules/context_assembler.py`
  - `tests/test_chat_stream_hardening.py`, `tests/test_chat_policy_fuzz.py`
  - `modules/native_llm_registry.py`, `modules/native_inference_gateway.py`,
    `modules/native_model_roster.py`, `config/native_llm/models.yaml`,
    `scripts/native_llm_live_verify.py`, `tests/test_native_inference_gateway.py`

### Parallel task: niblit-ui Phase 6 release verification (separate repo)

- **Status:** complete for the verifiable steps
- Actions taken:
  - Ran the in-process Tauri test harness: `cargo test --offline --locked --features
    custom-protocol` with `CARGO_TARGET_DIR=…\phase6-tauri-target` → 10 passed, exit 0,
    including the four live-mirror parity tests against the `D:\` skill directories
    (24/24/24/27 = 99 SKILL.md). No server and no GUI were started.
  - `npm run build` failed on three TS6133 unused-binding errors in
    `src/components/LiveDesktopPanel.tsx`; removed the dead `lastChannelEvent` /
    `setViewportPan` destructures and the unused `dragPanRef`, then the build passed.
  - `cargo clean -p niblit-ui --release` then `cargo build --release --offline --locked
    --features custom-protocol` → exit 0 (1m01s).
  - `npm run release:stage` staged the exe and rewrote `RELEASE-MANIFEST.json`
    (size 12,233,728; sha256 `62cd3acb…`), `dist_entry_count` 45.
  - Decoded the embedded asset keys from the binary: 45/45 dist files present,
    42 `/assets/*` keys → `EMBEDDED_DIST_OK`. The exe was never launched.
- Files created/modified:
  - `repositories/niblit-ui/src/components/LiveDesktopPanel.tsx`
  - `integrations/freebuff/build-artifacts/repackaged-release/niblit-ui.exe` and
    `RELEASE-MANIFEST.json`

### Parallel task: niblit-ui release re-verification (2026-12-08, second pass)

- **Status:** complete for every offline step
- Actions taken:
  - Re-ran the in-process parity suite from `src-tauri` (the crate root; the repo root has no
    `Cargo.toml`, so the first invocation failed with `could not find Cargo.toml`):
    `CARGO_TARGET_DIR=…\phase6-tauri-target cargo test --offline --locked --features
    custom-protocol` → `10 passed; 0 failed`, exit 0, including
    `reports_measured_parity_for_the_live_skill_mirrors`,
    `blocking_measurement_reads_the_live_mirrors_without_a_runtime`,
    `reports_the_live_mismatch_between_the_skill_mirrors` and
    `repeat_measurements_report_the_same_parity`.
  - `npm run build` → `✓ built in 1.82s`, exit 0, 45 dist files regenerated.
  - `cargo clean -p niblit-ui --release` (95 files, 383.7 MiB removed) then
    `cargo build --release --offline --locked --features custom-protocol` → `Finished release
    profile [optimized] target(s) in 1m 04s`, exit 0.
  - `npm run release:stage` staged the exe and rewrote `RELEASE-MANIFEST.json`: size
    12,233,728; sha256 `c6ccce3c125b751f753d454cddd3fce09f195231f451c82a0d27071c0265c7df` (a new
    binary, not the previous `62cd3acb…`); `dist_entry_count` 45.
  - `verify_embedded_dist.py` → `dist_files=45 keys_present=45 keys_missing=0`, `EMBEDDED_DIST_OK`.
    A byte-for-byte search is not possible (Tauri stores payloads compressed and brotli alone does
    not reproduce them), so the freshness proof is key-set based: the new exe carries all 45
    current, content-hashed keys while the 2026-12-06 `niblit-ui.exe.running-*.bak` carries only
    9 of 45. Recorded in the new `verify_embedded_dist_content.py` (exit 0,
    `EMBEDDED_DIST_FRESH_OK`).
- Files created/modified:
  - `integrations/freebuff/build-artifacts/repackaged-release/niblit-ui.exe`,
    `RELEASE-MANIFEST.json`
  - `integrations/freebuff/build-artifacts/verify_embedded_dist_content.py`
  - `repositories/Niblit/modules/external_capability_facade.py` (one trailing space removed at
    line 471 so `git diff --check` exits 0)
  - `repositories/Niblit/config/runtime.r23.json` (UTF-8 BOM stripped; JSON body untouched, still
    `revision` r23.5)

### Planning-file consistency pass (2026-12-08)

- **Status:** complete
- Actions taken:
  - Audited `findings.md` and `progress.md` for the mismatch `task_plan.md` had already fixed:
    a phase reported `complete` while a live item was still open.
  - Removed the three inline status caveats in `progress.md` (`complete (live two-server swap not
    yet exercised)`, `complete (live --ctx-size tuning pending)`, `complete (live delegation not
    yet exercised)`). Phases 1–3 now read `complete` for their code, state that the live check is
    blocked, and point at *Blocked: live verification*.
  - Added a *Blocked: live verification (Phases 1–3)* section to `progress.md` matching
    `task_plan.md` (same three items, same needs, same fold-into-Phase-6 rule) so the two files
    cannot drift again.
  - `findings.md` had no phase-status statement, so added *Phase status and live verification*:
    the discovery-time layer words (`partial`/`mostly done`/`done`) are explicitly not verification
    claims, and Phases 0–3 are complete for code and offline tests only. Linked both to the
    2026-12-08 port check (nothing on 8081) that caused the block.
  - Corrected the whitespace row in *Test Results*: it claimed `git diff --check` exited 0, but the
    real result is exit 2 from pre-existing trailing whitespace at
    `modules/external_capability_facade.py:471`. This change set is untracked, so `git diff` does
    not cover it and an `awk` scan was used instead.
  - Updated the reboot-check "where am I / where am I going" rows to carry the blocked live items.
- Files created/modified:
  - `.planning/2026-12-08-niblit-native-llm/findings.md`
  - `.planning/2026-12-08-niblit-native-llm/progress.md`

## Test Results

| Test | Input | Expected | Actual | Status |
|------|-------|----------|--------|--------|
| Golden-set route agreement | `python scripts/native_llm_trace_replay.py golden` | ≥ 0.85 | 50/50 = 1.0 | pass |
| Curation smoke | six synthetic traces | 4 kept, 1 failed dropped, 1 duplicate dropped, 2/2 session split, emails redacted | as expected | pass |
| Export preflight | `native_llm_export_gguf.py` check | convert script + quantiser resolve | convert resolves; quantiser at WinGet package | partial |
| Targeted suite (10 files) | `pytest` with `--basetemp=D:/NiblitAIOS/tmp/...` | all green | 88 passed | pass |
| Backend killed mid-stream | `tests/test_chat_stream_hardening.py` | clean retryable error, no hang | `upstream_interrupted`, `retry`/`partial` true, 0.002 s, trace `failed` | pass |
| Backend silent mid-stream | same file, `idle_timeout=0.05` | bounded `upstream_timeout` | `upstream_timeout` streamed back inside the 5 s test bound | pass |
| Five concurrent streams | same file | 5/5 complete, no frame crossover | 5/5, 3 frames each, correct text, 0.056 s | pass |
| Chat-stream suite (new + existing 3 files) | `pytest tests/test_chat_stream*.py` | no behaviour change | 14 passed | pass |
| Policy/redaction fuzz | `pytest tests/test_chat_policy_fuzz.py` | no secret survives, no injection becomes a policy segment | 146 passed in 0.90 s | pass |
| Chat suite after history-role confinement | assembler, prompt, trace, stream, router, expert, tool-loop, conversation, desktop chat | no behaviour change | 85 passed in 22.39 s | pass |
| Wider sweep (27 server-importing files + assembler/memory/trace) | `pytest` | only pre-existing failures | 443 passed, 7 failed | pass with known failures |
| Tauri parity suite (re-run) | `cargo test --offline --locked --features custom-protocol`, `CARGO_TARGET_DIR=…\phase6-tauri-target` | all green | 10 passed, exit 0 | pass |
| Frontend build | `npm run build` | dist regenerated | `✓ built in 1.82s`, exit 0 | pass |
| Release build | `cargo clean -p niblit-ui --release` + `cargo build --release --offline --locked --features custom-protocol` | exit 0 | clean removed 95 files/383.7 MiB; build `Finished release profile [optimized] target(s) in 1m 04s` | pass |
| Embedded dist keys | `verify_embedded_dist.py` | all current keys inside the exe | 45/45 present, manifest 45, `EMBEDDED_DIST_OK` | pass |
| Embedded dist freshness | `verify_embedded_dist_content.py` | new exe ≠ stale exe | new 45/45 vs 2026-12-06 bak 9/45, manifest hash matches, `EMBEDDED_DIST_FRESH_OK` | pass |
| Full `tests/` suite | `pytest tests/` (basetemp redirected) | no new failures | 3711 passed, 6 skipped, 19 failed, 11 errors in 18m37s; the 11 errors were a UTF-8 BOM in `config/runtime.r23.json` and now pass (12 passed) | partial — see note |
| Whitespace check | `git diff --check` (both repos) | exit 0 | exit 0 | pass |
| Whitespace check (earlier) | `git diff --check` | no new whitespace errors | exit 2, caused only by pre-existing trailing whitespace at `modules/external_capability_facade.py:471`; an `awk` scan of this change set found none. This change set is untracked, so `git diff` does not cover it | pass with known pre-existing hit |

The full `tests/` run leaves 19 failures that are **not** from the native-LLM change set:

- 14 in `tests/test_governed_learning.py` and `tests/test_public_source_learning.py`, all
  `authorization_required / Layer 8 policy denied this capability: trace_id_required`.
  `modules/policy_decision_point.py` (untracked, written 13:04) now requires a `trace_id` in the
  decision context, and the learning callers invoke `run_learning` without one. That is in-flight
  Layer 8 governance work, not part of this plan; changing either side is a design decision for
  its owner.
- 1 in `tests/test_ndc_live_proxy_security.py` — `423 Active single-holder control lease required`
  from the untracked `modules/ndc_live_proxy.py` (12:36). Same situation.
- 1 in `tests/test_bountyforge_tools.py` (`approval_not_approved` where the test expects
  `approval_digest_mismatch`) and 1 in `tests/test_command_runtime.py`
  (`authorization_required` where the test expects `success`).
- 3 in `tests/test_research_completion.py` (`WinError 5` on `niblit_memory.json`).

The 11 collection errors were environmental and are fixed: `config/runtime.r23.json` had been
rewritten with a UTF-8 BOM, so `json.loads(read_text(encoding="utf-8"))` raised in
`tests/test_runtime_supervisor_contract.py`. Stripping the BOM (content untouched, `revision`
still r23.5) takes that file to `12 passed`.

Known pre-existing failures in the earlier wider sweep (unrelated to this change set, fail in
isolation too): `tests/test_command_runtime.py::test_mutation_blocked_then_executes_after_grant`,
three `tests/test_learning_approval.py` monkeypatch errors, three
`tests/test_research_completion.py` `WinError 5` on `niblit_memory.json`. Repo-wide pytest also
errors collecting root `test_governed_cognitive_enhancements.py` (`ImportError: BrainTrainer`),
so only `tests/` or explicit files are collected.

## Error Log

| Timestamp | Error | Attempt | Resolution |
|-----------|-------|---------|------------|
| 2026-12-08 | `NameError: Path` silently disabling governed approval registration | 1 | Added the missing `from pathlib import Path` |
| 2026-12-08 | Stale 2-tuple memory stubs in two test files | 1 | Updated stubs to the 3-tuple + `principal_context` contract |
| 2026-12-08 | `NIBLIT_CHAT_TRACE_DIR` pointing at the real corpus in tests | 1 | Defaulted it to a temp dir in `conftest.py` |
| 2026-12-08 | Planning-files helper scripts are not installed on this host | 1 | Copied the shipped templates' structure by hand; native validation unavailable |

## 5-Question Reboot Check

| Question | Answer |
|----------|--------|
| Where am I? | Phase 4 (blocked on training compute), Phases 0–3 complete and live-verified, Phase 6 complete (offline + live 7/7) |
| Where am I going? | Unblock the live checks on a running server → compute decision → SFT/DPO → `niblit-native-v0`; then the rest of Phases 5–6 |
| What's the goal? | One Niblit chat surface served by a Niblit-owned checkpoint, same memory/tools/persona on every backend |
| What have I learned? | See findings.md — existing layers already covered most of the stack; only trace/replay, one assembler, schema router, expert tool and training were genuinely new |
| What have I done? | Phases 0–3 implemented and unit-tested; P4 scaffolded and blocked on compute |
