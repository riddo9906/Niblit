# Native LLM Inventory — 2026-12-08

Read-only inventory of the components that participate in native inference,
embeddings and retrieval, with the authority each one holds, its deficiency, and
the action taken by this work. "Core" means the Niblit control plane
(`modules/control_api.py` guard/audit, single local authority).

## 1. Components

| Component | File | Authority today | Deficiency | Action |
| --- | --- | --- | --- | --- |
| Model registry | `modules/native_llm_registry.py` | Records, sha256, licence, capabilities, versioned profiles, activation/rollback | No runtime identity on the profile; no single "active binding" accessor | Add `runtime_version` to `ModelProfile`, `record_runtime_identity()` |
| GGUF validator | `modules/gguf_validator.py` | Magic/version/bounded metadata, sha256 | None found | Unchanged |
| Resource admission | `modules/inference_resource_manager.py` | RAM via ctypes, VRAM via `llama-server --list-devices`, KV estimate, OOM refusal | Estimates are formula-based, unmeasured | Unchanged; estimates labelled as estimates |
| Server lifecycle | `modules/llama_server_manager.py` | start/stop/switch/health/adopt | Not governed: anyone can switch without a registry check | Left as process owner; the gateway governs *use*, not the process |
| Inference gateway | *(missing)* | — | No `/inference/chat`, no `/inference/health`, no correlation ID, no per-call audit | New `modules/native_inference_gateway.py` |
| Legacy inference | `modules/local_brain.py`, `modules/chat_stream.py`, `modules/governed_gguf_inference.py` | Existing chat paths | Bypass registry/profile governance and Core v1 audit | Untouched; new v1 route is the governed path |
| Embedding provider | `modules/native_memory_service.py` (`embed_texts`) | Calls Cloud `/v1/embeddings` | Cloud dependency for a purely local model | New `modules/native_embedding_provider.py`; local ONNX first, Cloud opt-in |
| Memory service | `modules/native_memory_service.py` | Per-domain+profile collections, dims guard, provenance, `untrusted_content` | No dedup, no scope validation, no re-embed migration | Content-hash dedup, scope set, `reembed_domain()` + route |
| Reranker | `modules/native_llm_api.py` (rerank route) | Forwards to Cloud `/v1/rerank` | Silent remote; no local path | Local cross-encoder registry; else explicit `503 rerank_unavailable` |
| GUFF council | `modules/guff_council.py` | Role→model selection, bounded plan, review | No provider disclosure, no explicit local/remote policy | `_route()`, `provider` on contributions, `inference_policy` |
| API router | `modules/native_llm_api.py` | `/api/v1` models/resources/embeddings/rerank/memory | Missing inference routes; `AuditLog().record()` does not exist → every audited route raises `AttributeError` | Fix to `audit(request, …)`, add inference + reembed routes |
| Control plane | `modules/control_api.py` | `guard()` loopback/origin/token, append-only `AuditLog` | None | Reused, not duplicated |
| UI | `niblit-ui/src/{components/NativeLlmPanel,services/nativeLlmApi}.tsx|ts` | Model scan/validate/activate, resources, memory health | No inference health, no smoke test, no provider badge | Extend both files |
| Packaging | `niblit.spec` | Stages `_internal/llama-runtime/llama-server.exe` | Registry/config not staged | Stage `config/native_llm_architecture.json`; build/install left to approval |

## 2. Data flow (governed path)

```
operator / UI / GUFF
        │  HTTP (loopback, guard())
        ▼
modules/native_llm_api.py  ── audit(request, …) ──► AuditLog (append-only)
        │
        ├─ native_inference_gateway ──► llama-server :8080 /v1/chat/completions
        │        └─ active binding ◄── native_llm_registry (verified + validated profile)
        │
        ├─ native_embedding_provider ──► ONNX e5-small (CPU)  [Cloud only if opt-in]
        │
        └─ native_memory_service ──► Qdrant :6333 (/collections/{domain}_{profile})
                 └─ payload: untrusted_content, content_hash, profile, preprocessing_version
```

## 3. Authority boundaries

1. **Core owns decisions.** Registry activation, resource admission, provider
   choice, scope and rerank availability are decided in Core, never in the UI
   and never by llama-server.
2. **llama-server owns the process.** It loads one GGUF at a time; Core refuses
   to use it when the active registry profile does not match what is loaded.
3. **Cloud is never implicit.** Embeddings fall back to Cloud only with
   `NIBLIT_EMBEDDINGS_ALLOW_REMOTE=1`; rerank has no Cloud fallback at all.
   Every response carries the provider that actually ran.
4. **Retrieved text is data.** Payloads keep `untrusted_content: true`; the
   council records provenance, never executes retrieved instructions.
5. **No second registry.** `hybrid_qdrant_manager` and `model_orchestrator`
   keep their existing roles; the new service and registry remain the governed
   path, and nothing migrates their state.

## 4. Files modified by this work

New:
- `modules/native_inference_gateway.py`
- `modules/native_embedding_provider.py`
- `tests/test_native_inference_gateway.py`
- `docs/architecture/NATIVE_LLM_RESEARCH_20261208.md` (this report's sibling)
- `docs/architecture/NATIVE_LLM_INVENTORY_20261208.md`
- `docs/architecture/ADR_20261208_NATIVE_INFERENCE_AUTHORITY.md`

Extended:
- `modules/native_llm_api.py` (audit fix, inference routes, embeddings/rerank/memory)
- `modules/native_llm_registry.py` (`runtime_version`, `record_runtime_identity`)
- `modules/native_memory_service.py` (local provider, dedup, scope, reembed)
- `modules/guff_council.py` (routing disclosure, policy)
- `tests/test_native_llm_architecture.py`
- `niblit-ui/src/services/nativeLlmApi.ts`, `niblit-ui/src/components/NativeLlmPanel.tsx`
- `niblit.spec` (config staging)

Untouched on purpose: `local_brain.py`, `chat_stream.py`,
`governed_gguf_inference.py`, `llama_server_manager.py`, `hybrid_qdrant_manager`,
`model_orchestrator.py`, `server.py` (the router is already mounted at line 4444).
