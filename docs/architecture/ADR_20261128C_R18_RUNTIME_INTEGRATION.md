# ADR 20261128C — R18 runtime integration and ownership reconciliation

Status: accepted · Date: 2026-11-28 · Supersedes nothing; extends
ADR_20261128B (Lean analysis interface) and ADR_20261128 (model reasoning edge).

## 1. Context

R17 delivered a real Lean analysis service, a Core client, a Cloud reasoning
edge and a shared JSON Schema. Re-inspecting the four repositories for R18 found
six facts that the previous report did not state, each verified in source or at
runtime:

| # | Finding | Evidence |
|---|---|---|
| F1 | `llama-cpp-python` is **not installed**, so `GGUFEngine` could never construct a model: the advisor could only ever abstain `advisor_model_unavailable`. | `import llama_cpp` → `ModuleNotFoundError`; two Cloud tests fail on the same import |
| F2 | Real GGUF models **are** on disk (`D:\models`, 8 files, 19.59 GB) and a real `llama-server.exe` (llama.cpp `b9205`, MSVC, Vulkan DLLs) ships inside the packaged Cloud build. | `llama-server --version`; `/health` → `{"status":"ok"}` after loading Qwen3-4B |
| F3 | The desktop UI ships control-plane and market-desk pages that call `/control/*` and `/market/*`; **no repository implements those routes.** | `grep '"/control'` and `'"/market'` return nothing in Core; Cloud only has `/trading/market/{state,snapshot}` |
| F4 | Cloud's `EvaluationEngine` is a stub: in-memory list, a timestamp manufactured from an empty `LogRecord`, and `score = 0.5 + pnl/200`. | `app/trading/evaluation_engine.py` |
| F5 | Core's advisor record dropped the model runtime provenance (`weights_sha256`, `prompt_sha256`, `validation_id`, `rationale`) after applying a proposal, so a decision could not be reconstructed to the model that influenced it. | `modules/market_reasoning_proposal.apply` before this change |
| F6 | Core emitted no telemetry and propagated no trace context to Lean or Cloud; the Lean signal rules had no machine-readable description and no evaluation subsystem existed. | no `opentelemetry` import in Core; `analysis/` had no registry; no `evaluation/` |

## 2. Decisions

### D1 — Cloud owns the llama.cpp **process**, selected explicitly

`app/inference/llama_server.py` supervises one official `llama-server` process
per GGUF file: ephemeral loopback port, `--jinja`, context/threads/GPU layers
from the existing per-model runtime profile, readiness proven by `/health`
polling, log captured to the temp directory, process terminated on engine close
and at interpreter exit. `ModelManager._engine_type` selects it **only** when
`NIBLIT_CLOUD_INFERENCE_BACKEND=llama_server`.

*Alternatives rejected:* pip-installing `llama-cpp-python` (no CPython 3.14
Windows wheel; building would add a native toolchain dependency and duplicate
the runtime already shipped); treating the existing `LlamaCppProvider` HTTP
class as the model engine (it targets an unmanaged external server and returns
`text: ""` on every failure, which would hide inference failures as empty
answers).

*Consequences:* the model lifecycle is now real and observable
(`engine_identity()` in `/trading/contract/status` reports binary, runtime
version, pid, endpoint, model file, weights digest, context and GPU layers).
Operators must supply a binary and a model map; there is no silent fallback.

### D2 — A reasoning proposal's provenance is retained on the decision

`modules/market_reasoning_proposal.provenance()` copies contract, validation id,
status, abstention reason, rationale, TTL, prompt/response/weights digests,
cited evidence ids and the producing service onto the applied record. Authority
is unchanged: agreement still grants nothing and contradiction still abstains.

### D3 — Core owns its own tracer and propagates W3C context

`modules/telemetry.py` builds one process provider from the standard
`OTEL_EXPORTER_OTLP_ENDPOINT`/`_TRACES_ENDPOINT` variables, exposes a no-op
`span()` when unconfigured, and injects `traceparent` into the Lean and Cloud
requests. Spans `lean_analysis_request` and `advisor_assessment` carry only ids,
statuses and digests.

### D4 — Lean signal rules are described, and the description is enforced

`niblit_lean_algos/analysis/registry.py` holds a frozen `AlgorithmDescriptor`
per rule (id, version, description, input/output schema, lookback function,
determinism, implementation reference, mathematical definition).
`interface_manifest()` raises if the registry and the executable version table
disagree, and `analyze()` refuses an algorithm that has no descriptor.

### D5 — Historical evaluation lives in the deterministic pillar

`niblit_lean_algos/evaluation/` provides dataset identity (SHA-256 over canonical
bars), validation that reports rather than repairs defects, chronological
non-overlapping splits, a bar-by-bar backtester with an explicit execution model
(signal on closed bar *i*, fill at *i+1* open, stop-first ambiguity, costs on
both sides), metrics with published definitions, and outcome attribution.

### D6 — Unbacked UI surfaces are declared, not faked

`/control/*` and `/market/*` have no producer. R18 does **not** implement a
control plane or market desk API in this pass and does **not** make those pages
display invented state. They are recorded as an architectural gap with a
defined owner (Core, for both surfaces) and acceptance criteria (each control
must map to a route with auth, audit and a real side effect).

## 3. Consequences

* A decision can now be reconstructed: dataset digest → features → signals →
  prompt digest → weights digest → proposal → advisor record.
* Inference latency is explicit and large on CPU/consumer GPU: 33.1 s cold
  (including ~20 s model load) and 3.4–3.7 s warm for a 4B Q4 model with a
  256-token budget. The advisor read timeout default (8 s) is therefore too low
  for a cold model; operators must raise `NIBLIT_REASONING_ADVISOR_TIMEOUT`
  when the model is not resident.
* Two inference backends now exist. That is deliberate: they are selected, not
  inferred, and the status surface names which one is loaded.
* Lean gained a description and an evaluation subsystem but still does not
  execute QuantConnect `QCAlgorithm` scripts or Freqtrade strategies; those
  remain separate adapters with their own unavailable dependencies.

## 4. Security considerations

* The llama.cpp server binds `127.0.0.1` on an ephemeral port and is reachable
  only from the Cloud process. No TLS, no auth: it is a local child process, and
  exposing it would require a separate decision.
* The model map and binary path are operator configuration; a wrong path fails
  closed with a message naming the variable, never by loading something else.
* Core's telemetry attaches ids, statuses and digests only. Prompt text, account
  identifiers and tokens are not attributes; `inject()` writes only
  `traceparent`/`tracestate`.
* The service token is still required for every reasoning request and must be at
  least 32 characters (enforced at request time with a 503 problem).

## 5. Testing

Unit: argv construction, missing binary/model refusal, weights digest, no-op and
configured telemetry, registry/version agreement, dataset validation, split
disjointness, hand-computed metrics, no-look-ahead entry indices, cost
sensitivity. Integration (opt-in with a real binary and model):
`tests/test_inference_runtime.py::test_real_model_generates_a_structured_answer`.
Chain demonstration: Lean service → Core client → Cloud → llama.cpp → decision.

## 6. Known limitations

* No OTLP collector was run in this pass; span *creation* and context injection
  are tested, export is configured but unobserved.
* The evaluation subsystem is not yet wired to a dataset registry on disk or to
  Cloud's execution records; it is a library plus tests, not a scheduled job.
* Cloud's stub `EvaluationEngine` still exists and is still reachable from older
  code paths; it is superseded, not removed (removal needs its callers audited).
* Correlated-exposure and portfolio-risk production remain unimplemented; the
  existing risk engine is single-intent.
* The desktop UI cannot be exercised against a live control plane because that
  control plane does not exist (D6).
