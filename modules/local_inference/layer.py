"""Local model inference layer: one contract over llama.cpp and Ollama harnesses."""
from __future__ import annotations

import asyncio, os, uuid
from typing import Any, AsyncIterator

from .contract import (
    BACKENDS, CHAT_SCHEMA, HEALTH_SCHEMA, MODELS_SCHEMA, CANONICAL_MODEL_LIST_SCHEMA,
    EVENT_SCHEMA, HarnessError, error_envelope, event,
)
from .security import SecurityGuard
from .llamacpp import LlamaCppHarness
from .ollama import OllamaHarness


def _names(model: str, listed: str) -> bool:
    wanted = str(model or "").strip()
    item = str(listed or "").strip()
    if not wanted or not item:
        return False
    if wanted == item or wanted == item.split(":")[0] or item.startswith(wanted + ":"):
        return True
    return item.endswith("/" + wanted) or item.split("/")[-1] == wanted


class LocalInferenceLayer:
    def __init__(self, llamacpp=None, ollama=None, guard=None):
        self.harnesses = {"llamacpp": llamacpp or LlamaCppHarness(), "ollama": ollama or OllamaHarness()}
        self.guard = guard or SecurityGuard()

    async def health(self) -> dict[str, Any]:
        results = await asyncio.gather(*[h.health() for h in self.harnesses.values()], return_exceptions=True)
        backends = {}
        for name, res in zip(self.harnesses, results):
            backends[name] = res if isinstance(res, dict) else {"backend": name, "status": "unavailable", "healthy": False, "last_error": type(res).__name__}
        try:
            security = self.guard.status()
        except Exception as exc:
            security = {"ok": False, "fail_closed": True, "error": type(exc).__name__}
        ready = any(bool(b.get("healthy")) for b in backends.values())
        loading = any(b.get("status") == "loading" for b in backends.values())
        ok = ready and bool(security.get("ok"))
        status = "ok" if ok else ("degraded" if ready or loading else "unavailable")
        return {"schema": HEALTH_SCHEMA, "contract": "niblit.inference-harness/1", "ok": ok, "status": status,
                "backends": backends, "security": security}

    async def models(self) -> dict[str, Any]:
        results = await asyncio.gather(*[h.models() for h in self.harnesses.values()], return_exceptions=True)
        data = []
        for res in results:
            if isinstance(res, list):
                data.extend(res)
        return {"schema": MODELS_SCHEMA, "object": "list", "canonical_schema": CANONICAL_MODEL_LIST_SCHEMA,
                "backends": list(self.harnesses), "count": len(data), "data": data}

    async def select(self, *, model: str, backend: str | None = None) -> tuple[str, str]:
        if not str(model or "").strip():
            raise HarnessError("invalid_request", "model is required", status=400)
        chosen = (backend or "").strip().lower() or (os.getenv("NIBLIT_LOCAL_INFERENCE_BACKEND", "auto").strip().lower())
        if chosen and chosen != "auto":
            if chosen not in BACKENDS:
                raise HarnessError("invalid_request", f"unknown backend '{chosen}' (expected auto, llamacpp or ollama)", status=400)
            return chosen, model
        results = await asyncio.gather(*[h.models() for h in self.harnesses.values()], return_exceptions=True)
        matched = {}
        for name, res in zip(self.harnesses, results):
            if isinstance(res, list) and any(_names(model, m.get("id")) for m in res):
                matched[name] = True
        if not matched:
            raise HarnessError("model_not_found", f"model '{model}' is not listed by llama.cpp or Ollama", status=404)
        prefer = os.getenv("NIBLIT_LOCAL_INFERENCE_PREFER", "llamacpp").strip().lower()
        order = [prefer] + [b for b in BACKENDS if b != prefer]
        for name in order:
            if name in matched:
                return name, model
        return next(iter(matched)), model

    async def chat(self, *, body: dict[str, Any], ip: str, host: str, session_id: str = ""):
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            raise HarnessError("invalid_request", "messages must be a non-empty list", status=400)
        for m in messages:
            if not isinstance(m, dict) or not m.get("role"):
                raise HarnessError("invalid_request", "each message needs a role and content", status=400)
        model = str(body.get("model") or "").strip()
        backend, model = await self.select(model=model, backend=body.get("backend"))
        request_id = str(body.get("request_id") or uuid.uuid4().hex)
        stream = bool(body.get("stream"))
        self.guard.check_input(ip=ip, host=host, messages=messages, session_id=session_id)
        self.guard.audit(request_id=request_id, backend=backend, model=model, outcome="started")
        harness = self.harnesses[backend]
        kwargs = dict(model=model, messages=messages, stream=stream,
                      temperature=float(body.get("temperature", 0.2) if body.get("temperature") is not None else 0.2),
                      max_tokens=int(body.get("max_tokens") or 512),
                      tools=body.get("tools"), tool_choice=body.get("tool_choice"),
                      response_format=body.get("response_format"), num_ctx=body.get("num_ctx"))
        if stream:
            return self._stream_events(harness=harness, backend=backend, model=model, request_id=request_id, kwargs=kwargs)
        try:
            result = await harness.chat(**kwargs)
        except HarnessError as err:
            self._safe_audit(request_id, backend, model, "error", err.code)
            raise
        result["message"]["content"] = self.guard.scrub_output(str(result["message"].get("content") or ""))
        self.guard.audit(request_id=request_id, backend=backend, model=model, outcome="ok")
        return {"schema": CHAT_SCHEMA, "id": "chatcmpl-" + request_id, "backend": backend, "model": result.get("model") or model,
                "message": result["message"], "finish_reason": result.get("finish_reason") or "stop",
                "usage": result.get("usage") or {}}

    def _safe_audit(self, request_id: str, backend: str, model: str, outcome: str, code: str | None = None) -> None:
        try:
            self.guard.audit(request_id=request_id, backend=backend, model=model, outcome=outcome, code=code)
        except Exception:
            pass

    async def _stream_events(self, *, harness, backend: str, model: str, request_id: str, kwargs) -> AsyncIterator[dict[str, Any]]:
        yield event("meta", id="chatcmpl-" + request_id, backend=backend, model=model)
        try:
            stream = await harness.chat(**kwargs)
            async for chunk in stream:
                kind = chunk.get("type")
                if kind == "delta":
                    content = str(chunk.get("content") or "")
                    if content:
                        content = self.guard.scrub_output(content)
                    yield event("delta", content=content, thinking=chunk.get("thinking") or "",
                                tool_calls=chunk.get("tool_calls"))
                elif kind == "done":
                    yield event("done", finish_reason=chunk.get("finish_reason") or "stop",
                                usage=chunk.get("usage") or {}, tool_calls=chunk.get("tool_calls") or [])
            self.guard.audit(request_id=request_id, backend=backend, model=model, outcome="ok")
        except HarnessError as err:
            self._safe_audit(request_id, backend, model, "error", err.code)
            yield event("error", error=error_envelope(err)["error"])
        except Exception as exc:
            self._safe_audit(request_id, backend, model, "error", "backend_http_error")
            err = HarnessError("backend_http_error", f"stream failed: {type(exc).__name__}", backend=backend)
            yield event("error", error=error_envelope(err)["error"])


_layer = None

def get_layer() -> LocalInferenceLayer:
    global _layer
    if _layer is None:
        _layer = LocalInferenceLayer()
    return _layer
