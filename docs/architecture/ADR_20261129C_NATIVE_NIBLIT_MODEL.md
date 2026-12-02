# ADR 20261129C — Niblit native cognitive model identity and unified GGUF inference

**Status:** Implemented at the Core/Cloud contract boundary; source tests pass. Live runtime verification and model-weight attestation remain pending.

## Context

The Chat selector already exposed a `niblit` option, but it was only a UI mode.
The Core cognitive-chat generation path used `modules.portal_model` and a
separately launched GGUF listener at `127.0.0.1:8766`. Direct model chat used
the authenticated Core-to-Cloud model manager. That split meant Niblit Chat and
direct GGUF selection could use different model inventories, configuration,
process ownership and readiness evidence.

The separate client portal uses the 8766 transport for its own workflows. It
must remain intact; this decision only changes the Niblit Core Chat inference
path.

## Decisions

1. **One inference owner for Niblit Chat:** cognitive-chat generation now uses
   the existing `NiblitCloudBrain` Core-to-Cloud client and Cloud
   `ModelManager`. The Core does not start a model or call the portal GGUF
   sidecar for Niblit Chat.
2. **One authoritative model inventory:** `inference_snapshot()` reads
   Cloud's `GET /v1/models/detail` registry, including its configured default
   and aliases. `NIBLIT_NATIVE_MODEL_ID`, when set, must resolve to a model
   present in that registry. Otherwise the Cloud default is used. No
   first-model guessing or paid-provider fallback is permitted.
3. **Shared inference admission:** `NiblitCloudBrain.chat_completion_sync()`
   uses the existing Core `core_inference` admission contract. Nested calls
   inside an existing Niblit chat lease reuse that lease; they do not acquire a
   competing lease.
4. **Secure transport:** JSON Cloud requests use HTTPX with
   `trust_env=False` and `follow_redirects=False`. Streaming requests use a
   no-proxy opener with redirect handling disabled. API and task-delegation
   credentials are not sent through ambient proxies or redirected to another
   authority.
5. **Niblit is a first-class composite profile:** `GET /api/models/native`
   returns versioned identity `niblit.native-model/1`, including the Core
   cognitive route, selected Cloud base model, generation bounds, component
   ownership and readiness status. The UI reads this profile and displays the
   actual selected base model.
6. **Selection behavior:** Chat defaults to `niblit` when the user has not
   explicitly chosen a different default. An explicit saved direct-model
   preference is preserved. Direct GGUF models remain selectable.
7. **Honest parameter/weight ownership:** the current Niblit identity is a
   composite cognitive runtime profile over a Cloud-managed base checkpoint.
   It is not represented as a separately trained Niblit checkpoint. The profile
   explicitly reports that no Niblit-specific trained weights or biases are
   registered and that the base-model digest is not yet exposed by the Cloud
   model catalog. Runtime generation parameters are configuration, not learned
   weights.
8. **Portal separation:** the existing 8766 client-portal service, scripts and
   readiness workflow were not removed, stopped or rewritten. It remains a
   separate portal-owned transport and is no longer a dependency of the Niblit
   desktop Chat model path.

## Implementation surface

Core:
- `niblit_brain.py`: synchronous catalog/chat methods; authenticated HTTPX
  transport; no ambient proxy or redirects; protected streaming opener.
- `modules/cognitive_chat.py`: Cloud ModelManager-based inference snapshot and
  native composite model profile.
- `server.py`: Niblit cognitive chat generation routes through Cloud;
  `GET /api/models/native`; response identifies the Niblit profile and
  executed base model.

UI:
- `src/services/niblitApi.ts`: native profile type and fetch operation;
  response type includes native profile/base-model identity.
- `src/pages/ChatPage.tsx`: fetches native profile, shows the actual base
  model in the selector and defaults to Niblit unless a different preference
  was explicitly saved.

Tests:
- `tests/test_cognitive_chat.py`
- `tests/test_niblit_conversation.py`
- `tests/test_inference_bridge.py`

## Verification

Combined focused suite: **113 passed, 0 failed**. It includes Niblit cognitive
chat, Core-to-Cloud inference, task admission, large-model routing, portal
model/readiness behavior, runtime supervisor, Webz provider and Internet R20/R21
contracts.

Additional checks:
- UI TypeScript `tsc --noEmit`: passed.
- Streaming redirect/no-proxy contract: passed against isolated local HTTP
  servers.
- Native model catalog and profile endpoint: passed with fake Cloud registry.
- No model was loaded and no live inference request was sent.

## Remaining acceptance gaps

1. The Cloud model catalog does not yet expose a verified GGUF SHA-256 digest,
   GGUF metadata, tokenizer identity, chat-template digest, quantization,
   context length and runtime-binary version as one immutable model identity.
2. Niblit has no independent trained checkpoint or separately trained biases.
   Producing those requires a documented training/fine-tuning pipeline, versioned
   datasets, licensing/provenance, training manifests, evaluation and artifact
   signing. This ADR does not pretend a composite profile is a new set of weights.
3. Live Core-to-Cloud generation and model readiness were not verified because
   Core and Cloud services are offline. The code-level contract and mocked tests
   pass, but end-to-end execution remains pending.
4. The 8766 client-portal path remains separate and must be reconciled with the
   runtime ownership graph in a later portal-specific change if it is intended
   to be part of the same managed desktop runtime.

## Next decision

Extend Cloud `LocalModelSpec` and its detailed model catalog with an immutable,
verified GGUF artifact identity and a model metadata contract. Hash large
weights once during a bounded verification/load workflow, cache the digest
against file identity, expose tokenizer/chat-template/runtime metadata, and
propagate the exact identity through Core chat responses and audit traces.


## Verified base-checkpoint identity extension (R34)

Cloud now exposes `GET /v1/models/{model_id}/identity`. The default response
is metadata-only and does not hash model files. Supplying
`include_weights_digest=true` explicitly requests a streaming SHA-256
verification of the registered GGUF artifact. Results are cached against
canonical path, file size, modification time and file index; the file is
re-statted after hashing and a concurrent file change is rejected.

For a loaded llama.cpp engine, the runtime identity now binds its cached digest
to the file stat observed during hashing and reports whether that file has
changed since. The API compares the runtime digest to the current artifact
digest and returns `runtime_weights_match` rather than silently treating a
stale digest as current.

Core's `NiblitCloudBrain.model_identity_sync()` and
`GET /api/models/native?include_weights_digest=true` can request this
verification explicitly. The Chat UI continues to use the metadata-only profile
so it does not hash multi-gigabyte weights on every page load.

Cloud focused verification: **25 passed, 1 skipped**. The skipped test requires
an operator-supplied llama-server binary and real model for live integration.
No live model was loaded or hashed during this change; digest tests used small
temporary GGUF fixtures.


## Remote Core-to-Cloud model identity access (R35)

Cloud protects the model-artifact identity route with a dedicated
`NIBLIT_CORE_SERVICE_TOKEN` principal. Loopback desktop/Core calls remain
permitted without a token; remote Core instances must configure the same
minimum-32-character secret on both sides. Core sends it as
`X-Niblit-Service-Token` only when configured. This identity is separate from
`NIBLIT_TRADING_SERVICE_TOKEN` and grants no trading control authority.


**Verification update:** the expanded Core native-model, inference-bridge and cognitive-profile suite now passes **50 tests**, including the dedicated Core service-token header contract.
