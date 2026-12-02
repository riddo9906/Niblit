# ADR 20261129F — Native Niblit profile binds to Cloud runtime facts

**Status:** Implemented in Core and Chat UI; source-level verification passed.

## Context

The Chat selector already offers a selectable composite model ID, `niblit`,
which routes through Core cognition and governed capabilities to Cloud's
managed GGUF ModelManager. The profile previously described the composite
architecture but did not expose the exact registered GGUF file metadata and
runtime configuration unless a caller explicitly requested a digest. It also
included fixed generation values that could be mistaken for the effective
parameters of every generation.

## Decision

The native model profile now obtains the Cloud model's safe metadata-only
identity whenever the base model is registered. It exposes the GGUF filename
and size, context limit, configured options, runtime residency and—when
loaded—llama.cpp version and engine settings. It does not compute a digest by
default.

Generation parameters are invocation scoped. The model profile describes the
policy boundary, not invented universal temperature or token values. Effective
generation settings belong in per-request inference receipts and must identify
the selected model and runtime that actually generated the response.

The UI model selector displays the registered base model, context limit and
loaded/registered state when the metadata observation is available. A failed
Cloud identity request does not make the native model appear ready.

Niblit-specific trained weights and biases remain explicitly false. The
currently selected GGUF is the base checkpoint owned by its upstream model
artifact; the Core cognitive controller, memory, tools and agent architecture
do not magically become new learned tensors. A separate fine-tuning/adapters
and evaluation pipeline is required before claiming Niblit-trained weights.

## Verification

- Core focused Chat/model profile suite: **50 passed**.
- Cloud artifact/runtime descriptor suite: **27 passed, 1 skipped**.
- UI application TypeScript check: exit code 0.
- No model was loaded and no service was started or restarted.

## Remaining

A signed immutable model manifest and a per-generation provenance receipt
remain the next engineering stages. Model artifact integrity, runtime
identity, evaluation quality and Niblit-owned learned parameters must remain
separate claims with separate evidence.


## Per-generation provenance propagation (R40)

Core now retains an allowlisted, sanitized Cloud execution receipt with the
native Niblit chat response. The allowlist preserves request/model identity,
loaded runtime version and settings, safe artifact file facts, and actual
request-scoped generation limits. Absolute paths, PIDs, log paths, arbitrary
runtime options and credentials are excluded. The UI API type exposes the
receipt for future display/audit workflows. A source-level test confirms that
Cloud provenance reaches Core without leaking filesystem paths or secrets.
