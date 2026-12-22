# Local inference layer (llama.cpp + Ollama harnesses)

One Core-owned contract for local model chat, streaming, model lists, health
and errors. It is not a second model authority: model IDs are the canonical
Core IDs (`niblit.model-list/1`). Routes run on the existing Core port 8801
under `/v1/local-inference`.

## Endpoints

| Method | Path | Purpose |
| --- | --- | --- |
| GET | `/v1/local-inference/health` | Layer, backend and security status |
| GET | `/v1/local-inference/models` | Models per backend with capabilities |
| POST | `/v1/local-inference/chat` | Chat (JSON) or SSE stream |

Contract schemas: `niblit.inference-harness/1` (base),
`niblit.inference-harness.health/1`, `.modellist/1`, `.chat/1`, `.event/1`,
`.error/1`.

## Backends

- `llamacpp`: llama.cpp Vulkan/CPU server on `127.0.0.1:8766` and `8775`
  (`NIBLIT_LLAMACPP_URLS`). Uses official OpenAI-compatible
  `POST /v1/chat/completions`, `GET /v1/models`, `GET /health`.
  Docs: https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
- `ollama`: native Ollama on `127.0.0.1:11435` (`NIBLIT_OLLAMA_URL` or
  `OLLAMA_HOST`). Uses official `POST /api/chat`, `GET /api/tags`,
  `GET /api/version`.
  Docs: https://docs.ollama.com/api/chat, https://docs.ollama.com/api/tags,
  https://docs.ollama.com/api/version, https://docs.ollama.com/api/streaming,
  https://docs.ollama.com/api/errors
- Port 11434 on this PC is Docker Model Runner (version 0.1.0, docker.io
  models), not native Ollama. Point Ollama at the real server port, 11435.
- Backend selection: per-request `backend` (`llamacpp`, `ollama`, `auto`) or
  `NIBLIT_LOCAL_INFERENCE_BACKEND`; ties use `NIBLIT_LOCAL_INFERENCE_PREFER`
  (default `llamacpp`). No silent fallback mid-request.

## Streaming events (SSE)

Each event is `data: <json>` with `schema: niblit.inference-harness.event/1`:
`meta`, `delta`, `done` or `error`. The stream ends with `data: [DONE]`.

## Error codes

`invalid_request`, `model_not_found`, `capability_unsupported`,
`non_loopback_refused`, `security_refused`, `security_unavailable`,
`backend_unavailable`, `backend_loading`, `backend_timeout`,
`backend_http_error`, `backend_auth_refused`, `backend_auth_unavailable`,
`stream_incomplete`.

## Security (fail-closed)

- `modules/port_security_gate.py`: all routes sit behind
  `PortSecurityGateMiddleware`; `/v1/local-inference/chat` is a prompt surface;
  the layer also calls `evaluate` and `inspect_prompt_surface`.
- `modules/niblit_cyber_membrane.py`: `inspect_input` before a backend call and
  `inspect_output` on replies/chunks to scrub secrets; `status()` feeds health.
- `modules/chat_security_membrane.py`: prompt inspection through the gate.
- `modules/capability_registry.py`: one audit row per call (`core.local_inference.call`)
  with request id, backend, model, outcome and code only.
- Callers must be loopback; Host must be loopback; backend URLs must be loopback
  http with no credentials, path or query. A missing security part refuses with
  `security_unavailable`. Logs carry no prompts, headers or configuration.

## Config

`NIBLIT_LOCAL_INFERENCE_BACKEND`, `NIBLIT_LOCAL_INFERENCE_PREFER`,
`NIBLIT_LLAMACPP_URLS`, `NIBLIT_OLLAMA_URL`, `NIBLIT_LOCAL_INFERENCE_TIMEOUT`,
  `NIBLIT_LLAMA_RUNTIME_MANIFEST`, `NIBLIT_PORTAL_GGUF_KEY_FILE` (llama.cpp
  API key file; default `runtime/client-portal/gguf-api-key`). The llama.cpp
  harness sends `Authorization: Bearer <key>` on chat, stream and model list
  calls. The key is never logged.
