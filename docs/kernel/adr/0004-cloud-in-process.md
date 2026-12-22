# ADR-0004 — Cloud inference as an in-process sub-module

## Status

Proposed. 2026-12-13.

## Context

Cloud runs as its own uvicorn process on 8791 with a venv, a service token and
a 300 s readiness budget (`config/runtime.r23.json`). Core calls it over HTTP
from at least five modules, with two different default ports (`00-AUDIT.md`
F4). Inference is not an authority path, which makes it the safest large module
to bring in-process.

## Decision

- Add `kernel/modules/cloud_inference.py` that imports the Cloud inference path
  from `niblit-cloud-server/app/` into the Core process.
- Enable with `NIBLIT_CLOUD_INPROCESS=1`. Default off in this phase.
- While off, Core calls 8791 exactly as today.
- The service token is not checked for in-process calls: there is no socket.
  Caller identity comes from the envelope.
- The Cloud process stays available as a fallback until P6.

## Consequence

- Easy: one fewer listener and one fewer token to distribute.
- Easy: inference latency loses one HTTP hop.
- Harder: Core's import graph grows, and a Cloud import error can stop Core.
  The loader must mark the module `degraded`, not raise.
- Watch: Core boot time against the 120 s budget; exactly one llama-server per
  model; `inference_ready` in `/health` must still come from one source.
- Not decided: whether the Cloud process is ever deleted. That is P6.

## Alternatives considered

- Keep HTTP forever. Rejected: the port and the token are the coupling we are
  removing.
- Rewrite inference in Core. Rejected: rewrite, not wrap.

## Links

`00-AUDIT.md` §2.2, F8. `04-PLAN.md` P3. `tests/test_cloud_inprocess_parity.py`.
