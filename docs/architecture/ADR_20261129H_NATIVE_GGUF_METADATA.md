# ADR 20261129H — Native Niblit profile uses parsed GGUF metadata

**Status:** Implemented in Core and Chat UI; live GGUF parser integration verified against local registered-model artifacts.

## Decision

The native Niblit profile now receives parsed GGUF metadata from Cloud's
authoritative ModelManager identity endpoint. It keeps two distinct context
values:

- `context_limit_tokens`: Cloud's configured runtime context limit.
- `gguf_metadata.model.context_length`: the context length declared by the
  base model artifact.

The Chat selector labels these separately as runtime context and model context.
It also displays the parsed architecture when available. It does not infer
architecture, quantization or tokenizer identity from the filename.

The Core profile carries the GGUF schema and metadata status. Missing or invalid
metadata remains explicitly unavailable; it does not create fake model
readiness. The per-generation receipt continues to identify the executed
artifact file and runtime without exposing paths or token vocabulary.

Niblit-specific trained weights and biases remain false. GGUF metadata
describes the upstream base checkpoint; it does not prove that Niblit trained
or owns those tensors.

## Verification

Cloud metadata parser and API tests passed with synthetic fixtures and
real-model metadata inspection. Core profile tests verify the distinction
between configured runtime context and the model-declared context. The Chat UI
TypeScript build is pending final R45 verification.

## Next

Bind the GGUF metadata record to a verified artifact digest in a versioned
model manifest, then propagate the manifest ID through generation receipts,
cognition traces and agent tasks.
