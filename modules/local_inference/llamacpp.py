"""llama.cpp harness: official OpenAI-compatible endpoints.

Docs: https://github.com/ggml-org/llama.cpp/blob/master/tools/server/README.md
"""
from __future__ import annotations
import json, os
from pathlib import Path
from typing import Any, AsyncIterator
import httpx
from .contract import HarnessError
from .security import validate_backend_url

DEFAULT_URLS = "http://127.0.0.1:8766,http://127.0.0.1:8775"
MANIFEST = os.getenv("NIBLIT_LLAMA_RUNTIME_MANIFEST", str(Path(__file__).resolve().parents[2].parent / "niblit-cloud-server" / "config" / "llama-runtime.windows.json"))
DEFAULT_KEY_FILE = Path(__file__).resolve().parents[2] / "runtime/client-portal/gguf-api-key"

def _timeout() -> float:
    try: return float(os.getenv("NIBLIT_LOCAL_INFERENCE_TIMEOUT", "180"))
    except ValueError: return 180.0

def _read_api_key() -> str:
    """Read the llama-server API key. Never log the key or its contents."""
    path = Path(os.getenv("NIBLIT_PORTAL_GGUF_KEY_FILE") or DEFAULT_KEY_FILE)
    try:
        key = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        raise HarnessError(
            "backend_auth_unavailable",
            "llama.cpp API key file is missing or unreadable; set NIBLIT_PORTAL_GGUF_KEY_FILE",
            backend="llamacpp",
        ) from None
    if len(key) < 32:
        raise HarnessError(
            "backend_auth_unavailable",
            "llama.cpp API key file is empty or invalid; set NIBLIT_PORTAL_GGUF_KEY_FILE",
            backend="llamacpp",
        )
    return key

def _auth_headers(*, required: bool) -> dict[str, str]:
    if required:
        return {"Authorization": "Bearer " + _read_api_key()}
    try:
        return {"Authorization": "Bearer " + _read_api_key()}
    except HarnessError:
        return {}

def _map_http(status: int, body: str) -> HarnessError:
    text = (body or "")[:300]
    if status == 401:
        return HarnessError("backend_auth_refused", "llama.cpp refused the API key (HTTP 401)", backend="llamacpp", upstream_status=401)
    if status == 503 and "loading" in text.lower():
        return HarnessError("backend_loading", "llama.cpp is still loading the model", backend="llamacpp", retryable=True, upstream_status=status)
    if status == 404:
        return HarnessError("model_not_found", f"llama.cpp model not found: {text}", backend="llamacpp", upstream_status=status)
    if status in (400, 422):
        return HarnessError("invalid_request", f"llama.cpp rejected the request: {text}", backend="llamacpp", upstream_status=status)
    return HarnessError("backend_http_error", f"llama.cpp returned HTTP {status}: {text}", backend="llamacpp", retryable=status >= 500, upstream_status=status)

def _runtime_info() -> dict[str, Any]:
    info = {"version": os.getenv("NIBLIT_LLAMACPP_VERSION", ""), "binary_sha256": os.getenv("NIBLIT_LLAMACPP_SHA256", ""),
            "device": os.getenv("NIBLIT_LLAMACPP_DEVICE", ""), "build_backend": "vulkan"}
    try:
        data = json.loads(Path(MANIFEST).read_text(encoding="utf-8"))
        info["version"] = info["version"] or str(data.get("runtime_version") or "")
        info["binary_sha256"] = info["binary_sha256"] or str(data.get("binary_sha256") or "")
        lines = str(data.get("device_probe") or "").splitlines()
        info["device"] = info["device"] or (lines[-1] if lines else "")
        info["build_backend"] = data.get("build_backend") or "vulkan"
        info["binary_path"] = data.get("binary_path") or ""
    except Exception:
        pass
    return info

def normalize_tool_calls(calls: Any) -> list[dict[str, Any]]:
    out = []
    for i, c in enumerate(calls or []):
        fn = (c.get("function") if isinstance(c, dict) else None) or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try: args = json.loads(args)
            except Exception: args = {}
        out.append({"id": c.get("id") or f"call_{i}", "name": fn.get("name") or "",
                    "arguments": args if isinstance(args, dict) else {}})
    return out

class LlamaCppHarness:
    backend = "llamacpp"
    def __init__(self, urls: list[str] | None = None):
        raw = urls if urls is not None else [u for u in os.getenv("NIBLIT_LLAMACPP_URLS", DEFAULT_URLS).split(",") if u.strip()]
        self.urls = [u.strip().rstrip("/") for u in raw]
        for u in self.urls: validate_backend_url(u)

    def build_payload(self, *, model, messages, stream, temperature=0.2, max_tokens=512,
                      tools=None, tool_choice=None, response_format=None) -> dict[str, Any]:
        body = {"model": model, "messages": messages, "stream": stream,
                "temperature": temperature, "max_tokens": max_tokens}
        if stream: body["stream_options"] = {"include_usage": True}
        if tools: body["tools"] = tools
        if tool_choice is not None: body["tool_choice"] = tool_choice
        if response_format: body["response_format"] = response_format
        return body

    async def health(self) -> dict[str, Any]:
        info = _runtime_info()
        out = {"backend": self.backend, "status": "unavailable", "healthy": False,
               "urls": self.urls, "models": [], **info}
        for url in self.urls:
            try:
                with httpx.Client(trust_env=False, timeout=2.0) as client:
                    r = client.get(url + "/health")
                    if r.status_code == 200 and r.json().get("status") == "ok":
                        out.update(status="ready", healthy=True, active_url=url)
                    elif r.status_code == 503:
                        out["status"] = "loading"
                    if out["healthy"]:
                        mr = client.get(url + "/v1/models", headers=_auth_headers(required=False))
                        if mr.status_code == 200:
                            out["models"] = [m.get("id") for m in (mr.json().get("data") or []) if m.get("id")]
                        break
            except Exception as exc:
                out["last_error"] = type(exc).__name__
        return out

    async def models(self) -> list[dict[str, Any]]:
        found = []
        info = _runtime_info()
        headers = _auth_headers(required=False)
        for url in self.urls:
            try:
                with httpx.Client(trust_env=False, timeout=3.0) as client:
                    r = client.get(url + "/v1/models", headers=headers)
                    if r.status_code == 401:
                        raise HarnessError("backend_auth_refused", "llama.cpp refused the API key (HTTP 401)", backend="llamacpp", upstream_status=401)
                    if r.status_code != 200: continue
                    for item in r.json().get("data") or []:
                        if item.get("id"):
                            found.append({"id": item["id"], "backend": self.backend,
                                          "runtime_version": info.get("version") or None,
                                          "capabilities": {"chat": True, "stream": True, "tools": True, "embeddings": False},
                                          "context": item.get("context_length") or None, "health": "ready", "url": url})
            except HarnessError:
                raise
            except Exception:
                continue
        return found

    async def chat(self, *, model, messages, stream, temperature=0.2, max_tokens=512,
                   tools=None, tool_choice=None, response_format=None, num_ctx=None):
        payload = self.build_payload(model=model, messages=messages, stream=stream, temperature=temperature,
                                     max_tokens=max_tokens, tools=tools, tool_choice=tool_choice,
                                     response_format=response_format)
        return self._stream(payload) if stream else await self._chat_once(payload)

    async def _chat_once(self, payload):
        last = None
        headers = _auth_headers(required=True)
        for url in self.urls:
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=_timeout()) as client:
                    r = await client.post(url + "/v1/chat/completions", json=payload, headers=headers)
                    if r.status_code >= 400:
                        err = _map_http(r.status_code, r.text)
                        if r.status_code == 404:
                            last = err
                            continue
                        raise err
                    data = r.json()
                    choice = (data.get("choices") or [{}])[0]
                    msg = choice.get("message") or {}
                    return {"backend": self.backend, "model": data.get("model") or payload["model"],
                            "message": {"role": msg.get("role") or "assistant",
                                        "content": msg.get("content") or "",
                                        "tool_calls": normalize_tool_calls(msg.get("tool_calls"))},
                            "finish_reason": choice.get("finish_reason") or "stop",
                            "usage": {"prompt_tokens": (data.get("usage") or {}).get("prompt_tokens"),
                                      "completion_tokens": (data.get("usage") or {}).get("completion_tokens")}}
            except HarnessError:
                raise
            except httpx.TimeoutException:
                raise HarnessError("backend_timeout", "llama.cpp timed out", backend="llamacpp", retryable=True)
            except httpx.HTTPError as exc:
                last = HarnessError("backend_unavailable", f"cannot reach llama.cpp at {url}: {exc}", backend="llamacpp", retryable=True)
        raise last or HarnessError("backend_unavailable", "no llama.cpp server is reachable", backend="llamacpp", retryable=True)

    async def _stream(self, payload) -> AsyncIterator[dict[str, Any]]:
        last = None
        headers = _auth_headers(required=True)
        for url in self.urls:
            try:
                async with httpx.AsyncClient(trust_env=False, timeout=_timeout()) as client:
                    async with client.stream("POST", url + "/v1/chat/completions", json=payload, headers=headers) as r:
                        if r.status_code >= 400:
                            body = (await r.aread()).decode("utf-8", "replace")
                            err = _map_http(r.status_code, body)
                            if r.status_code == 404:
                                last = err
                                continue
                            raise err
                        finished, usage, tool_calls = False, {}, []
                        async for line in r.aiter_lines():
                            if not line or not line.startswith("data:"):
                                continue
                            raw = line[5:].strip()
                            if raw == "[DONE]":
                                break
                            try:
                                chunk = json.loads(raw)
                            except ValueError:
                                continue
                            if chunk.get("usage"):
                                usage = chunk["usage"]
                            choice = (chunk.get("choices") or [{}])[0]
                            delta = choice.get("delta") or {}
                            calls = normalize_tool_calls(delta.get("tool_calls"))
                            if calls:
                                tool_calls.extend(calls)
                            content, thinking = delta.get("content") or "", delta.get("thinking") or ""
                            if content or thinking or calls:
                                yield {"type": "delta", "content": content, "thinking": thinking,
                                       "tool_calls": calls or None}
                            if choice.get("finish_reason"):
                                finished = True
                                yield {"type": "done", "finish_reason": choice["finish_reason"],
                                       "usage": {"prompt_tokens": usage.get("prompt_tokens"),
                                                 "completion_tokens": usage.get("completion_tokens")},
                                       "tool_calls": tool_calls}
                        if not finished:
                            raise HarnessError("stream_incomplete", "llama.cpp stream ended without a finish event", backend="llamacpp", upstream_status=200)
                        return
            except HarnessError:
                raise
            except httpx.TimeoutException:
                raise HarnessError("backend_timeout", "llama.cpp stream timed out", backend="llamacpp", retryable=True)
            except httpx.HTTPError as exc:
                last = HarnessError("backend_unavailable", f"cannot reach llama.cpp at {url}: {exc}", backend="llamacpp", retryable=True)
        raise last or HarnessError("backend_unavailable", "no llama.cpp server is reachable", backend="llamacpp", retryable=True)
