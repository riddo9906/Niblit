# ADR 2026-12-08 — Native inference authority

Status: accepted (implemented in this change set)
Context: `docs/architecture/NATIVE_LLM_RESEARCH_20261208.md`,
`NATIVE_LLM_INVENTORY_20261208.md`

## Decision

Niblit Core is the single authority for *which* model may answer, *how* it is
configured, *where* embeddings come from, and *what* a caller is told ran. The
`llama-server` process and the ONNX session are execution engines; they hold no
policy.

## Lifecycles

### Model

1. `register_model` records provenance, licence, capabilities and file identity.
2. `validate_model` runs `inspect_gguf_file` (magic, version, bounds) and pins
   sha256 when asked. Validation failure sets `validation_status=failed`.
3. Profiles are versioned (`ModelProfile.version`), immutable in effect: a new
   tuning is a new profile, never an edit.
4. `activate_model` refuses unless `validation_status == "verified"` and the
   target profile is itself validated. Activation is exclusive: one active model.
5. On activation, Core records the runtime identity (`runtime_version`) on the
   active profile, so an answer can be traced to model + profile + runtime.
6. `rollback_profile` swaps to the previous validated profile; deactivation
   clears the active flag.

### Inference

1. A caller hits `POST /api/v1/inference/chat`.
2. Core resolves the **active binding**: active model + active validated profile.
   No binding ⇒ `409 no_active_model`.
3. Core probes `/health`; `503` (documented "loading") ⇒
   `503 inference_runtime_not_ready`, not a crash.
4. If the runtime reports a loaded model (`/v1/models`) and it contradicts the
   binding's file stem, Core refuses with `409 model_profile_mismatch`. When the
   runtime reports nothing, Core proceeds and reports `model_match: null`.
5. The request carries a `correlation_id` (caller-supplied or generated), a
   bounded timeout and bounded token count.
6. Every call appends one audit row: action, target model, outcome
   (`ok`/`failed`/`cancelled`/`timeout`) and correlation id.
7. Streaming is server-sent events with `start` → `delta`* → `done`; client
   disconnect closes the upstream stream and records `cancelled`.

### Embedding

1. `memory_contract` fixes dimensions (384), model
   (`intfloat/multilingual-e5-small`) and preprocessing (`niblit.e5-prefix/1`).
2. Local ONNX e5-small is the default and only automatic provider: prefix by
   `input_type`, truncate at 512, mean-pool under the attention mask,
   L2-normalize.
3. Cloud `/v1/embeddings` is used **only** when
   `NIBLIT_EMBEDDINGS_ALLOW_REMOTE=1`, and the response records
   `provider=cloud_embeddings` plus `fallback_reason`.
4. Every vector is dimension-checked against the active profile before it
   reaches Qdrant. Mismatch ⇒ governance error, never a silent truncation.

### Retrieval

1. Collection = `{prefix}_{domain}_{profile}`; domain ∈
   `conversation|knowledge|workspace|agent_execution|architecture|long_term`.
2. Scope ∈ `private|workspace|global`; upsert and search both validate it.
3. Upsert computes `content_hash` and returns the existing point when the same
   content is already present (`deduplicated: true`).
4. Payload always carries `untrusted_content: true`, `source_ref`, profile id,
   preprocessing version and timestamp.
5. Re-embedding is an explicit command (`reembed_domain` /
   `POST /api/v1/memory/reembed`) into the target profile's collection; the
   source collection is never rewritten in place.

### Reranking

Local cross-encoder only. `RerankerRegistry.resolve()` raises
`rerank_unavailable` when no model is registered, and the route returns
`503` with that code. There is no Cloud rerank fallback.

## GUFF routing

- Roles map to required capabilities (`vision`, `code_generation`,
  `tool_planning`, `chat`).
- `inference_policy` is explicit: `local_only` (default) or `allow_remote`.
  Under `local_only`, a remote-looking selection is never returned.
- Each contribution carries `provider` (`local_llama_cpp`, `local_onnx`,
  `remote:*`, `unresolved_local`), and the session exposes `routing` per role, so
  a reader can always see what ran.
- Council work stays bounded: a fixed five-step plan, one review pass, no
  unbounded tool loop. Tool requests remain approval-gated elsewhere.

## API contracts (versioned, `/api/v1`)

| Route | Method | Contract |
| --- | --- | --- |
| `/inference/health` | GET | `{contract, ready, endpoint, binding, runtime{ready,status,loaded_model_id}, model_match, checks[], embeddings{local,remote}, rerank}` |
| `/inference/chat` | POST | request `{messages[], max_tokens, temperature, timeout_seconds, stream, correlation_id}`; non-stream response `{contract, correlation_id, model_id, profile_id, provider, runtime_version, text, usage, duration_ms}`; stream = SSE `start/delta/done/error` |
| `/inference/embeddings` | POST | adds `provider` and `fallback_used` |
| `/inference/rerank` | POST | local only; `503 rerank_unavailable` otherwise |
| `/memory/reembed` | POST | `{domain, source_profile_id, target_profile_id, limit}` → counts |

Errors are structured: `{"code", "message", "correlation_id"}` with a truthful
HTTP status (`409` policy/state, `503` unavailable, `504` timeout, `502`
upstream failure).

## Migration

- Registry schema is unchanged except an additive `runtime_version` on profiles;
  old JSON loads with the default empty string.
- Memory collections are additive: a new profile creates a new collection, the
  old one stays readable. `reembed_domain` is the only writer of the new one.
- `hybrid_qdrant_manager`, `local_brain`, `chat_stream` and
  `governed_gguf_inference` are untouched, so existing callers keep working.

## Test map

| Behaviour | Test |
| --- | --- |
| Fit/mismatch/timeout/stream-cancel/audit | `tests/test_native_inference_gateway.py` |
| Unverified activation, rollback, runtime identity | `tests/test_native_llm_architecture.py` |
| Embedding dims/preprocessing, local-first, opt-in fallback | `tests/test_native_inference_gateway.py` |
| Dedup, scope rejection, collection naming | `tests/test_native_llm_architecture.py` |
| Rerank unavailability (no silent Cloud) | `tests/test_native_llm_architecture.py` |
| Routes exist and are guarded | `tests/test_native_llm_architecture.py` |
| GUFF provider disclosure | `tests/test_native_llm_architecture.py` |

## Consequences

- A local-only answer can no longer be quietly produced by a remote provider,
  and a remote answer can no longer be presented as local.
- Chat gains a governance hop; the legacy paths are unchanged for compatibility
  but are no longer the documented route.
- Anything relying on Cloud embeddings must opt in explicitly; the default is
  local, which is slower on CPU but reproducible.
