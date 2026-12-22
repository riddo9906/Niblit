"""Ollama harness: official native /api/chat, /api/tags, /api/version.

Docs: https://docs.ollama.com/api/chat, /api/tags, /api/version, /api/streaming, /api/errors
"""
from __future__ import annotations
import json, os
from typing import Any, AsyncIterator
import httpx
from .contract import HarnessError
from .security import validate_backend_url

def _default_url() -> str:
    if os.getenv("NIBLIT_OLLAMA_URL"): return os.environ["NIBLIT_OLLAMA_URL"]
    host = (os.getenv("OLLAMA_HOST") or "").strip()
    if host: return host if host.startswith("http://") else "http://" + host
    return "http://127.0.0.1:11435"

def _timeout() -> float:
    try: return float(os.getenv("NIBLIT_LOCAL_INFERENCE_TIMEOUT", "180"))
    except ValueError: return 180.0

def _map_http(status: int, body: str) -> HarnessError:
    text = (body or "")[:300]
    try:
        parsed = json.loads(body)
        if isinstance(parsed, dict) and parsed.get("error"): text = str(parsed["error"])[:300]
    except Exception:
        pass
    if status == 404: return HarnessError("model_not_found", f"Ollama model not found: {text}", backend="ollama", upstream_status=status)
    if status in (400, 422): return HarnessError("invalid_request", f"Ollama rejected the request: {text}", backend="ollama", upstream_status=status)
    return HarnessError("backend_http_error", f"Ollama returned HTTP {status}: {text}", backend="ollama", retryable=status >= 500, upstream_status=status)

def _tool_calls(calls: Any) -> list[dict[str, Any]]:
    out = []
    for i, c in enumerate(calls or []):
        fn = (c.get("function") if isinstance(c, dict) else None) or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try: args = json.loads(args)
            except Exception: args = {}
        out.append({"id": f"call_{i}", "name": fn.get("name") or "", "arguments": args if isinstance(args, dict) else {}})
    return out

def to_ollama_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for m in messages:
        role = m.get("role") or "user"
        if role == "tool":
            out.append({"role": "tool", "tool_name": m.get("tool_name") or m.get("name") or "",
                        "content": str(m.get("content") or "")})
        elif role == "assistant" and m.get("tool_calls"):
            calls = []
            for c in m["tool_calls"]:
                fn = c.get("function") or c
                args = fn.get("arguments")
                if isinstance(args, str):
                    try: args = json.loads(args)
                    except Exception: args = {}
                calls.append({"type": "function", "function": {"name": fn.get("name") or "", "arguments": args or {}}})
            out.append({"role": "assistant", "content": str(m.get("content") or ""), "tool_calls": calls})
        else:
            item = {"role": role, "content": str(m.get("content") or "")}
            if m.get("images"): item["images"] = m["images"]
            out.append(item)
    return out

class OllamaHarness:
    backend = "ollama"
    def __init__(self, base_url: str | None = None):
        self.base_url = validate_backend_url(base_url if base_url is not None else _default_url())

    def build_payload(self, *, model, messages, stream, temperature=0.2, max_tokens=512,
                      tools=None, response_format=None, num_ctx=None) -> dict[str, Any]:
        opts: dict[str, Any] = {"temperature": temperature}
        if max_tokens: opts["num_predict"] = max_tokens
        if num_ctx: opts["num_ctx"] = num_ctx
        body: dict[str, Any] = {"model": model, "messages": to_ollama_messages(messages),
                                "stream": stream, "options": opts, "keep_alive": "15m"}
        if tools: body["tools"] = tools
        if isinstance(response_format, dict) and response_format.get("type") == "json_object":
            body["format"] = "json"
        return body

    async def health(self) -> dict[str, Any]:
        out: dict[str, Any] = {"backend": self.backend, "status": "unavailable", "healthy": False,
                               "base_url": self.base_url, "models": [], "version": None}
        try:
            with httpx.Client(trust_env=False, timeout=2.0) as client:
                vr = client.get(self.base_url + "/api/version")
                version = vr.json().get("version") if vr.status_code == 200 else None
                tr = client.get(self.base_url + "/api/tags")
                models = [m.get("name") for m in (tr.json().get("models") or []) if m.get("name")] if tr.status_code == 200 else []
                out["version"] = version
                out["models"] = models
                docker = version == "0.1.0" and any(str(n).startswith("docker.io/") for n in models)
                if docker:
                    out["status"] = "wrong_server"
                    out["error"] = "port holds Docker Model Runner, not native Ollama"
                elif vr.status_code == 200 and tr.status_code == 200:
                    out.update(status="ready", healthy=True)
        except Exception as exc:
            out["last_error"] = type(exc).__name__
        return out

    async def models(self) -> list[dict[str, Any]]:
        try:
            with httpx.Client(trust_env=False, timeout=3.0) as client:
                vr = client.get(self.base_url + "/api/version")
                version = vr.json().get("version") if vr.status_code == 200 else None
                r = client.get(self.base_url + "/api/tags")
                if r.status_code != 200: return []
                out = []
                for m in r.json().get("models") or []:
                    if not m.get("name"): continue
                    out.append({"id": m["name"], "backend": self.backend, "runtime_version": version,
                                "capabilities": {"chat": True, "stream": True, "tools": True, "embeddings": True},
                                "context": None, "health": "ready", "size_bytes": m.get("size")})
                return out
        except Exception:
            return []

    async def chat(self, *, model, messages, stream, temperature=0.2, max_tokens=512,
                   tools=None, tool_choice=None, response_format=None, num_ctx=None):
        payload = self.build_payload(model=model, messages=messages, stream=stream, temperature=temperature,
                                     max_tokens=max_tokens, tools=tools, response_format=response_format, num_ctx=num_ctx)
        return self._stream(payload) if stream else await self._chat_once(payload)

    async def _chat_once(self, payload):
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=_timeout()) as client:
                r = await client.post(self.base_url + "/api/chat", json=payload)
                if r.status_code >= 400:
                    raise _map_http(r.status_code, r.text)
                data = r.json()
                if data.get("error"):
                    raise HarnessError("backend_http_error", str(data["error"])[:300], backend="ollama", upstream_status=r.status_code)
                msg = data.get("message") or {}
                return {"backend": self.backend, "model": data.get("model") or payload["model"],
                        "message": {"role": msg.get("role") or "assistant",
                                    "content": msg.get("content") or "",
                                    "thinking": msg.get("thinking") or "",
                                    "tool_calls": _tool_calls(msg.get("tool_calls"))},
                        "finish_reason": data.get("done_reason") or "stop",
                        "usage": {"prompt_tokens": data.get("prompt_eval_count"),
                                  "completion_tokens": data.get("eval_count")}}
        except HarnessError:
            raise
        except httpx.TimeoutException:
            raise HarnessError("backend_timeout", "Ollama timed out", backend="ollama", retryable=True)
        except httpx.HTTPError as exc:
            raise HarnessError("backend_unavailable", f"cannot reach Ollama at {self.base_url}: {exc}", backend="ollama", retryable=True)

    async def _stream(self, payload) -> AsyncIterator[dict[str, Any]]:
        try:
            async with httpx.AsyncClient(trust_env=False, timeout=_timeout()) as client:
                async with client.stream("POST", self.base_url + "/api/chat", json=payload) as r:
                    if r.status_code >= 400:
                        raise _map_http(r.status_code, (await r.aread()).decode("utf-8", "replace"))
                    done, tool_calls = False, []
                    async for line in r.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                        except ValueError:
                            continue
                        if chunk.get("error"):
                            raise HarnessError("backend_http_error", str(chunk["error"])[:300], backend="ollama", upstream_status=200)
                        msg = chunk.get("message") or {}
                        calls = _tool_calls(msg.get("tool_calls"))
                        if calls:
                            tool_calls.extend(calls)
                        content, thinking = msg.get("content") or "", msg.get("thinking") or ""
                        if content or thinking or calls:
                            yield {"type": "delta", "content": content, "thinking": thinking,
                                   "tool_calls": calls or None}
                        if chunk.get("done"):
                            done = True
                            yield {"type": "done", "finish_reason": chunk.get("done_reason") or "stop",
                                   "usage": {"prompt_tokens": chunk.get("prompt_eval_count"),
                                             "completion_tokens": chunk.get("eval_count")},
                                   "tool_calls": tool_calls}
                    if not done:
                        raise HarnessError("stream_incomplete", "Ollama stream ended without done:true", backend="ollama", upstream_status=200)
        except HarnessError:
            raise
        except httpx.TimeoutException:
            raise HarnessError("backend_timeout", "Ollama stream timed out", backend="ollama", retryable=True)
        except httpx.HTTPError as exc:
            raise HarnessError("backend_unavailable", f"cannot reach Ollama at {self.base_url}: {exc}", backend="ollama", retryable=True)
