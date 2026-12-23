# Changelog

All notable changes to **Niblit — AIOS** are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

---

## [Unreleased]

### Added
- **Piece 3 fixes** — mandatory durable `core.chat.turn` audit on `/chat` with fail-closed 503, transaction-bound approval lifecycle audit, guarded audited task-admission quarantine recovery helper/CLI with harness tests, MT5 known-account test fixture, and workspace-list receipt reconciliation with regression tests.
- **R23 architecture hardening** — shared loopback guard (`modules/loopback_guard.py`), loopback-only authenticated sandbox release endpoint, Gordon single-principal MCP gateway configuration on loopback port 8807, operator-only `cyber rebaseline`, live hardening checklist (`scripts/live-hardening-checklist.py`, `docs/runtime/LIVE_HARDENING_CHECKLIST.md`), and focused regression tests in `tests/test_hardening_r23.py`.
- `pyproject.toml` — PEP 621 packaging config consolidating build, tool settings (ruff, black, mypy, pytest, coverage), and metadata.
- `.pre-commit-config.yaml` — pre-commit hooks for black, ruff, and file hygiene.
- `Makefile` — common dev tasks (`make test`, `make lint`, `make format`, `make run`, …).
- `CONTRIBUTING.md` — contributor guide covering environment setup, testing, code style, and PR process.
- `CHANGELOG.md` — this file, following the Keep a Changelog format.
- `py.typed` marker file for PEP 561 compliance.
- Unit tests for `niblit_memory` (`test_niblit_memory.py`) — 37 tests covering `FusedMemory`, `FusedMemoryPrimary`, `LocalDB`, and the ingestion helpers.
- Unit tests for `niblit_router` (`test_niblit_router.py`) — 32 tests covering `ChatDetector.classify()`, `NiblitRouter.process()`, and helper functions.
- Unit tests for `niblit_brain` (`test_niblit_brain.py`) — 31 tests covering `NiblitBrain`, `BrainTrainer`, `process_query()`, and `handle()`.

### Fixed
- **First external call waits for cold-start warm-up** — external-surface warm-up runs by default again (`NIBLIT_EXTERNAL_WARMUP=0` opts out). `CapabilityFacade` single-flights the build and `/v1/external/invoke` waits for it before starting the per-tool execution timeout, so the first Codex `niblit_shared_edit` after a Core restart returns its pending approval instead of `capability_timeout`. `NIBLIT_EXTERNAL_WARMUP_WAIT_SECONDS` bounds the wait (default 150 s); a timeout returns HTTP 503 `capability_warming_up`, not `capability_timeout`. `NiblitCore` stays lazily imported on first `get_core()` use, so server import stays 7.1–9.4 s and heavy vector/trading modules are not loaded at import.
- **MT5 test expectation matches guard** — unknown `trade_mode` is rejected as no active account; production live guard unchanged.
- **Cyber membrane and port gate fail closed** — missing or raising membrane/InputGuard/OutputGuard returns 503/400 instead of silently allowing chat; `NIBLIT_PORT_GATE=off` remains the only rollback switch.
- **Local clients are never contained** — loopback and trusted local clients are not added to sandbox/adaptive-firewall holds; sandbox TTL lowered to 120 s; `/health`, the release path and chat containment checks stay reachable while held.
- **Chat tool and memory data treated as untrusted** — observations and memory records are delimited and scanned with InputGuard; absolute paths and `..` are rejected; workspace arguments are bound to the request or server allowlist; paraphrase prompt-injection patterns and lower prompt_injection/ssti thresholds added.
- **Native checksum verification fails closed** — `NIBLIT_NATIVE_VERIFY_CHECKSUM=0` bypass removed for non-mock profiles; missing/invalid 64-hex `model_hash` returns 409; cache key includes file inode.
- **TrackerSensor ignores stdlib profilers** — stdlib `profile`, `cProfile`, `trace` and `coverage` are ignored unless tracing is active or the module is outside the stdlib.
- **Audit actors use the real principal** — desktop Commander, capability registry and chat tool audits record the authenticated principal instead of generic `agent`/`chat`.
- **Honest status and boot signals** — fixed `NiblitBrain`/`hf_query` import mismatch; optional HF logs are quiet without a token; embeddings load with `local_files_only=True`; Cloud probe timeout is 6 s; UI Cloud card reads Core service state and shows degraded rather than unreachable; boot probe timeouts are warnings, not Degraded errors.
- **Loopback-only safety edges** — shared loopback guard applied to Core 8801, Desktop Commander 8796, MCS 8798, mobile gateway 8214 and memory desk 8772, returning 403 `loopback_required` for non-loopback clients.
- **`LocalDB` deadlock** — changed `threading.Lock()` to `threading.RLock()` in `LocalDB.__init__()` to prevent a re-entrancy deadlock when `add_fact()`, `store_learning()`, or `store_preferences()` called `_save()` while already holding the lock.

---

## [2.0.0] — 2026-02-01

### Added
- **NIBLIT-AIOS** architecture — full AI Operating System with 7-phase boot sequence (BIOS → HAL → Bootloader → Memory → Brain → ALE → Interface).
- **SECA** (Self-Evolving Cognitive Architecture) — `MemoryGraph` (ARG), `RewardModel` (SRM), and `ConceptSynthesizer` integrated into `KnowledgeComprehension`.
- **RAG Pipeline** — `RAGPipeline` combining dense vector retrieval (`VectorStore`) and SECA graph search (`search_graph()`).
- **LLM Provider Manager** — unified switching between HuggingFace Router (primary) and Anthropic (fallback); CLI `llm-provider` command.
- **LLM Chat Memory** — SQLite-backed persistent conversation history (`LLMChatMemory`).
- **LLM Training Agent** — structured Q/A pair generation for knowledge gaps (`LLMTrainingAgent`).
- **RL Trading Policy** — PPO, DQN, and Transformer policies via `RLTradingPolicy`; wired into `TradingBrain`.
- **TradingBrain** — 7-dimensional state vector (close, volume, RSI, MACD, EMA-20, ATR-14, volatility).
- **Autonomous GitHub** — self-push of evolved files to GitHub (`modules/autonomous_github.py`).
- **Nibblebot** — weekly improvement bot that studies top GitHub repos and creates issues (`nibblebots/improvement_bot.py`).
- **Research Bot** — autonomous research pipeline with Niblit integration (`nibblebots/research_bot.py`).
- **MCP Server** — Model Context Protocol server for tool exposure (`modules/mcp_server.py`; standalone stdio/HTTP entry points were later removed, use the governed gateway on 8794).
- **GradedCurriculum** — grade-aligned ALE topic progression from primary school to advanced programming.
- **Distributed Niblit** — experimental multi-node mode (`distributed_niblit/`).
- **Hybrid Qdrant Manager** — local + cloud Qdrant routing (`modules/hybrid_qdrant_manager.py`).

### Changed
- `niblit_memory/` rewritten as a canonical package, merging `FusedMemory`, `FusedMemoryPrimary`, `LocalDB`, `KnowledgeDB`, and ingestion helpers into a single importable surface.
- `logging.basicConfig()` centralized in `main.py`; individual modules only call `logging.getLogger()`.
- All routing/classification metadata in `niblit_router.py` demoted to `log.debug()`.
- Embedding model changed to `intfloat/multilingual-e5-small` (384-dim, 100-language support).

---

## [1.0.0] — 2025-11-01

### Added
- Initial release of Niblit AI agent.
- HuggingFace LLM integration.
- REST API (FastAPI).
- SQLite memory backend.
- Kivy mobile app with Android APK support via Buildozer.
- Vercel + Render + Fly.io deployment support.
- Self-researcher, self-healer, and self-teacher modules.
- Autonomous Learning Engine (ALE) with background research loop.

---

[Unreleased]: https://github.com/riddo9906/Niblit/compare/v2.0.0...HEAD
[2.0.0]: https://github.com/riddo9906/Niblit/compare/v1.0.0...v2.0.0
[1.0.0]: https://github.com/riddo9906/Niblit/releases/tag/v1.0.0
