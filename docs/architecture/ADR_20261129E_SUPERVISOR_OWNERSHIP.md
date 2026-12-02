# ADR 20261129E — One supervisor owns the desktop runtime lifecycle

**Status:** Implemented in source and runtime descriptor; contract tests pass. A new packaged build and live acceptance are pending.

## Context

Niblit's source tree had two service-start paths:

1. The declarative runtime supervisor in `scripts/niblit-runtime.ps1`, driven by
   `config/runtime.r23.json`.
2. The desktop UI launcher, which could independently start Core and Cloud
   when health checks failed.

The second path used legacy default ports and inherited environment. It could
start Cloud without the model directory and default model identity declared by
the runtime descriptor. A Cloud process could therefore be alive but have an
empty model registry. A second launcher could also attempt to start a process on
a port already occupied by an unready service.

## Decision

### One lifecycle owner

The declarative runtime supervisor is the owner of Core, Cloud, Lean analysis
and the Lean trading service. It starts them in dependency order and checks
readiness before proceeding. The UI launcher is a client/desktop frontend.

The runtime descriptor revision is now **r23.4**.

### Supervisor-managed attach-only mode

The Core service receives:

- `NIBLIT_RUNTIME_SUPERVISOR_MANAGED=1`
- `NIBLIT_API_PORT=8801`
- `NIBLIT_CLOUD_SERVER_URL=http://127.0.0.1:8791`
- `NIBLIT_CLOUD_SERVER_PRIMARY_PORT=8791`
- `NIBLIT_GGUF_MODEL_DIR=D:/models`
- `NIBLIT_DEFAULT_MODEL_ID=qwen2.5-coder-3b`
- `NIBLIT_NATIVE_MODEL_ID=qwen2.5-coder-3b`

Cloud receives:

- `NIBLIT_PORT=8791`
- `NIBLIT_GGUF_MODEL_DIR=D:/models`
- `NIBLIT_DEFAULT_MODEL_ID=qwen2.5-coder-3b`
- `NIBLIT_CLOUD_INFERENCE_BACKEND=llama_server`
- the declared llama-server binary path.

When the supervisor-managed flag is present, the desktop launcher refuses to
start a second Core API or Cloud process. It attaches to the declared endpoints
and reports unavailable readiness rather than silently starting another owner.

### Readiness means the selected model exists

- Cloud `/healthz` is a liveness endpoint.
- Cloud `/health` is the inference-readiness endpoint.
- The runtime descriptor and dependency graph now use `/health`.
- Cloud reports inference ready only when its configured default model ID is
  present in the usable registered model IDs.
- The desktop launcher checks Cloud's readiness payload, confirms the
  registered default and the configured Niblit-selected model, and uses HTTPX
  with `trust_env=False` and `follow_redirects=False`.

### Duplicate-process protection

The desktop launcher probes TCP ownership before attempting a secondary start.
If a port is occupied but the service is not ready, it refuses to launch a
second process. The declarative supervisor independently refuses a start when
the configured service port is already occupied.

## Implementation surface

Core:
- `modules/niblit_ui_launcher.py`: supervisor-managed attach-only behavior,
  model-aware Cloud readiness, no-proxy/no-redirect local probes, and occupied
  port protection for Core and Cloud.
- `config/runtime.r23.json`: r23.4 ports, service ownership flag, model
  directory and explicit model identity, and Cloud readiness endpoint.
- `scripts/niblit-runtime.ps1`: existing declarative lifecycle owner; its
  environment application and port-conflict checks are reused unchanged.
- `tests/test_niblit_ui_launcher.py`: attach-only behavior, model readiness,
  proxy/redirect controls and duplicate-start prevention.
- `tests/test_runtime_supervisor_contract.py`: descriptor/environment
  consistency and revision validation.

Cloud:
- `app/main.py`: strict default-model readiness condition.
- `tests/test_model_artifact_identity_api.py`: readiness regression test.

## Verification

- Core curated integration suite: **201 passed**.
- Cloud artifact/auth/readiness suite: **28 passed, 1 skipped**.
- UI TypeScript check: passed.
- Python AST parse and runtime-descriptor contract tests: passed.

The skipped Cloud test requires an operator-configured llama-server binary and
real model. No service was started or restarted by this change. No GGUF model
was loaded, no live Webz call was made and no trading action was submitted.

## Known operational state

An already-running legacy packaged process set was observed on ports 5000,
8000, 8100 and 8150. Cloud readiness on port 8000 returned HTTP 503 with an
empty model inventory. The r23.4 supervisor descriptor uses ports 8801, 8791
and 8792 and is not deployed in that existing process set. The existing package
was not changed or restarted.

The configured model file exists under `D:/models`, but no model was loaded
or hashed during this work. The new descriptor must be included in a separate
release candidate before its Cloud model discovery can be verified live.

## Next step

Build a new release candidate in a new directory from the designated Core,
Cloud and UI source trees. Verify package provenance, the r23.4 descriptor,
model directory binding and service executables. Do not overwrite or restart
the currently running legacy package. Only after the candidate's static
preflight passes should an isolated runtime test be scheduled.
