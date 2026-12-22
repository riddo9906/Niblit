"""Core-owned inference gateway over the managed llama-server.

This is the governed path for native chat. It does not own the llama-server
process (``llama_server_manager`` does) and it does not create a second model
registry (``native_llm_registry`` does). It resolves the active binding, refuses
to answer when the loaded model contradicts that binding, applies bounds and a
timeout, streams with cancellation, and audits every call.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

import httpx

CONTRACT = "niblit.native-inference/1"
MAX_MESSAGES = 32
MAX_MESSAGE_CHARS = 32_000
MAX_NEW_TOKENS = 1024
DEFAULT_NEW_TOKENS = 256
MIN_TIMEOUT_SECONDS = 1
MAX_TIMEOUT_SECONDS = 300
DEFAULT_TIMEOUT_SECONDS = 120
ALLOWED_ROLES = ("system", "user", "assistant")


class InferenceError(RuntimeError):
    """A structured, truthful inference failure."""

    def __init__(self, code: str, message: str, *, status_code: int = 503,
                 correlation_id: str = "", detail: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.correlation_id = correlation_id
        self.detail = dict(detail or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "correlation_id": self.correlation_id,
            "detail": self.detail,
        }


KINDS = ("llama_cpp", "openai_compatible", "vllm", "ollama", "mock")

#: Every non-mock kind speaks the OpenAI-compatible chat route (vLLM, Ollama's
#: compatible endpoint and llama-server all implement it), so a new backend is
#: a registry entry, not a new client.
_CHAT_PATH = "/v1/chat/completions"
_HEALTH_PATH = {
    "llama_cpp": "/health",
    "openai_compatible": "/health",
    "vllm": "/health",
    "ollama": "/api/tags",
    "mock": "",
}
_PROVIDER = {
    "llama_cpp": "local_llama_cpp",
    "openai_compatible": "openai_compatible",
    "vllm": "vllm_openai",
    "ollama": "ollama",
    "mock": "mock",
}


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


@dataclass
class InferenceBinding:
    model_id: str
    profile_id: str
    model_path: str
    model_hash: str = ""
    ctx_size: int = 4096
    capabilities: list[str] | None = None
    runtime_version: str = ""
    kind: str = "llama_cpp"
    #: Where this binding is actually served. A primary and an expert can be
    #: two llama-server processes on different ports; the profile owns the URL.
    endpoint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "profile_id": self.profile_id,
            "model_path": self.model_path,
            "model_hash": self.model_hash,
            "ctx_size": self.ctx_size,
            "capabilities": list(self.capabilities or []),
            "runtime_version": self.runtime_version,
            "kind": self.kind,
            "endpoint": self.endpoint,
        }


def _audit_noop(*, action: str, target: str, outcome: str, detail: dict[str, Any]) -> None:
    return None


class NativeInferenceGateway:
    """Resolve the active profile, then speak to llama-server under bounds."""

    def __init__(
        self,
        *,
        registry: Any | None = None,
        transport: httpx.BaseTransport | None = None,
        server_url: str | None = None,
        auditor: Callable[..., None] | None = None,
        clock: Callable[[], float] = time.time,
        runtime_version_probe: Callable[[], str] | None = None,
    ) -> None:
        self._registry = registry
        self._transport = transport
        self.server_url = (
            server_url
            or os.getenv("NIBLIT_LLAMA_SERVER_URL")
            or "http://127.0.0.1:8080"
        ).rstrip("/")
        self._auditor = auditor or _audit_noop
        self._clock = clock
        self._runtime_version_probe = runtime_version_probe or self._probe_props_build_info
        # (path, size, mtime_ns, expected hash) -> verified; avoids re-hashing
        # a multi-GB shard on every call while still catching replacement.
        self._verified: dict[tuple[str, int, int, str], bool] = {}

    # ── registry binding ────────────────────────────────────────────────────

    def _registry_or_default(self) -> Any:
        if self._registry is None:
            from modules.native_llm_api import get_native_registry

            self._registry = get_native_registry()
        return self._registry

    def active_binding(self, *, correlation_id: str = "") -> InferenceBinding:
        reg = self._registry_or_default()
        active = next((m for m in reg.list_models() if m.get("active")), None)
        if not active:
            raise InferenceError(
                "no_active_model",
                "No model is active. Validate and activate a registered model first.",
                status_code=409,
                correlation_id=correlation_id,
            )
        profile_id = str(active.get("active_profile_id") or "")
        profiles = active.get("profiles") or []
        profile = next((p for p in profiles if p.get("profile_id") == profile_id), None)
        if profile is None:
            raise InferenceError(
                "no_active_profile",
                f"Model {active.get('model_id')} has no resolved active profile.",
                status_code=409,
                correlation_id=correlation_id,
            )
        if not profile.get("validated"):
            raise InferenceError(
                "active_profile_not_validated",
                f"Profile {profile_id} is not validated; activation is refused.",
                status_code=409,
                correlation_id=correlation_id,
            )
        if active.get("validation_status") != "verified":
            raise InferenceError(
                "model_not_verified",
                f"Model {active.get('model_id')} is not verified; inference is refused.",
                status_code=409,
                correlation_id=correlation_id,
            )
        kind = str(profile.get("kind") or active.get("kind") or "llama_cpp").strip()
        if kind not in KINDS:
            raise InferenceError(
                "unknown_backend_kind",
                f"Profile {profile_id} names backend kind {kind!r}; known kinds are "
                f"{', '.join(KINDS)}.",
                status_code=409,
                correlation_id=correlation_id,
            )
        return InferenceBinding(
            model_id=str(active.get("model_id")),
            profile_id=profile_id,
            model_path=str(profile.get("model_path") or active.get("file_path") or ""),
            model_hash=str(profile.get("model_hash") or active.get("sha256") or ""),
            ctx_size=int(profile.get("ctx_size") or active.get("context_window") or 4096),
            capabilities=list(active.get("capabilities") or []),
            runtime_version=str(profile.get("runtime_version") or ""),
            kind=kind,
            endpoint=str(profile.get("endpoint") or self.server_url).rstrip("/"),
        )

    def expert_binding(self, model_id: str, *, correlation_id: str = "") -> InferenceBinding:
        """Resolve a verified ``expert`` model that is not the active one.

        A delegation is answered by a different llama-server, so the profile's
        endpoint — not the gateway default — decides where the request goes.
        Only a model registered with ``role: expert`` may be reached this way;
        any other non-active model keeps the existing ``model_not_active``
        refusal so a caller cannot claim an answer from a model it does not own.
        """
        wanted = str(model_id or "").strip()
        records = list(self._registry_or_default().list_models())
        rec = next((m for m in records if str(m.get("model_id")) == wanted), None)
        if not rec:
            active = next((str(m.get("model_id")) for m in records if m.get("active")), "")
            raise InferenceError(
                "model_not_active",
                f"{wanted!r} was selected but it is not a registered model.",
                status_code=409,
                correlation_id=correlation_id,
                detail={"expected_model_id": wanted, "active_model_id": active},
            )
        role = str(rec.get("role") or "primary").strip().lower()
        if role != "expert":
            active = next((str(m.get("model_id")) for m in records if m.get("active")), "")
            raise InferenceError(
                "model_not_active",
                f"{wanted!r} is registered as {role!r}; only an expert profile may be "
                "consulted while another model is active.",
                status_code=409,
                correlation_id=correlation_id,
                detail={"expected_model_id": wanted, "active_model_id": active,
                        "role": role},
            )
        if rec.get("validation_status") != "verified":
            raise InferenceError(
                "model_not_verified",
                f"Expert {wanted!r} is not verified; inference is refused.",
                status_code=409,
                correlation_id=correlation_id,
            )
        profiles = list(rec.get("profiles") or [])
        active_profile_id = str(rec.get("active_profile_id") or "")
        profile = next(
            (p for p in profiles if p.get("profile_id") == active_profile_id and p.get("validated")),
            None,
        ) or next((p for p in reversed(profiles) if p.get("validated")), None)
        if profile is None:
            raise InferenceError(
                "no_active_profile",
                f"Expert {wanted!r} has no validated profile.",
                status_code=409,
                correlation_id=correlation_id,
            )
        kind = str(profile.get("kind") or rec.get("kind") or "llama_cpp").strip()
        if kind not in KINDS:
            raise InferenceError(
                "unknown_backend_kind",
                f"Profile {profile.get('profile_id')} names backend kind {kind!r}.",
                status_code=409,
                correlation_id=correlation_id,
            )
        return InferenceBinding(
            model_id=str(rec.get("model_id")),
            profile_id=str(profile.get("profile_id") or ""),
            model_path=str(profile.get("model_path") or rec.get("file_path") or ""),
            model_hash=str(profile.get("model_hash") or rec.get("sha256") or ""),
            ctx_size=int(profile.get("ctx_size") or rec.get("context_window") or 4096),
            capabilities=list(rec.get("capabilities") or []),
            runtime_version=str(profile.get("runtime_version") or ""),
            kind=kind,
            endpoint=str(profile.get("endpoint") or self.server_url).rstrip("/"),
        )

    # ── runtime probing ────────────────────────────────────────────────────

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, trust_env=False, transport=self._transport)

    def runtime_health(self, kind: str = "llama_cpp", endpoint: str | None = None) -> dict[str, Any]:
        """Probe the kind's own health route (mock is always ready)."""
        if kind == "mock":
            return {"ready": True, "status": "ready", "http_status": 200, "body": {"mock": True}}
        path = _HEALTH_PATH.get(kind, "/health")
        base = (endpoint or self.server_url).rstrip("/")
        try:
            with self._client(3.0) as client:
                resp = client.get(f"{base}{path}")
        except httpx.HTTPError as exc:
            return {"ready": False, "status": "unreachable", "error": type(exc).__name__}
        status = "ready" if resp.status_code == 200 else "loading" if resp.status_code == 503 else "error"
        body: dict[str, Any] = {}
        try:
            parsed = resp.json()
            if isinstance(parsed, dict):
                body = parsed
        except ValueError:
            body = {}
        return {
            "ready": status == "ready",
            "status": status,
            "http_status": resp.status_code,
            "body": body,
        }

    def loaded_model_id(self, endpoint: str | None = None) -> str:
        """Best-effort loaded-model identity. Empty when this build exposes none."""
        base = (endpoint or self.server_url).rstrip("/")
        try:
            with self._client(3.0) as client:
                resp = client.get(f"{base}/v1/models")
                if resp.status_code != 200:
                    return ""
                body = resp.json()
                data = body.get("data") or body.get("models") or []
                if isinstance(data, list) and data and isinstance(data[0], dict):
                    first = data[0]
                    return str(first.get("id") or first.get("name") or first.get("model") or "")
        except (httpx.HTTPError, ValueError, AttributeError):
            return ""
        return ""

    def _probe_props_build_info(self) -> str:
        try:
            with self._client(3.0) as client:
                resp = client.get(f"{self.server_url}/props")
                if resp.status_code != 200:
                    return ""
                payload = resp.json()
        except (httpx.HTTPError, ValueError):
            return ""
        if not isinstance(payload, dict):
            return ""
        for key in ("build_info", "version"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""

    def runtime_version(self) -> str:
        try:
            return str(self._runtime_version_probe() or "")
        except Exception:  # pragma: no cover - diagnostics must never fail a call
            return ""

    @staticmethod
    def _model_matches(binding: InferenceBinding, loaded: str) -> bool | None:
        if not loaded:
            return None
        loaded_stem = Path(loaded).stem.lower()
        binding_stem = Path(binding.model_path).stem.lower() if binding.model_path else binding.model_id.lower()
        if loaded_stem == binding_stem:
            return True
        if loaded.lower() == binding.model_id.lower():
            return True
        # A llama-server instance started without a registry id may report a
        # path-shaped id; fall back to containment before declaring a mismatch.
        return bool(binding_stem and (binding_stem in loaded.lower() or loaded.lower() in binding_stem))

    # ── health envelope ────────────────────────────────────────────────────

    def health(self) -> dict[str, Any]:
        checks: list[dict[str, Any]] = []
        binding: dict[str, Any] | None = None
        binding_error: dict[str, Any] | None = None
        try:
            binding = self.active_binding().to_dict()
            checks.append({"check": "active_binding", "ok": True})
        except InferenceError as exc:
            binding_error = exc.to_dict()
            checks.append({"check": "active_binding", "ok": False, "code": exc.code})

        active_endpoint = (binding or {}).get("endpoint") or None
        runtime = self.runtime_health(endpoint=active_endpoint)
        checks.append({
            "check": "runtime_health",
            "ok": bool(runtime.get("ready")),
            "status": runtime.get("status"),
        })
        loaded = self.loaded_model_id(active_endpoint)
        match: bool | None = None
        if binding is not None:
            match = self._model_matches(
                InferenceBinding(
                    model_id=binding["model_id"],
                    profile_id=binding["profile_id"],
                    model_path=binding["model_path"],
                ),
                loaded,
            )
            checks.append({
                "check": "model_profile_match",
                "ok": match is not False,
                "model_match": match,
                "loaded_model_id": loaded,
            })

        from modules.native_embedding_provider import EmbeddingRouter, get_reranker_registry

        return {
            "contract": CONTRACT,
            "ready": bool(binding) and bool(runtime.get("ready")) and match is not False,
            "endpoint": self.server_url,
            "binding": binding,
            "binding_error": binding_error,
            "runtime": runtime,
            "runtime_version": (binding or {}).get("runtime_version") or self.runtime_version(),
            "model_match": match,
            "checks": checks,
            "embeddings": EmbeddingRouter().availability(),
            "rerank": get_reranker_registry().availability(),
        }

    # ── chat ───────────────────────────────────────────────────────────────

    @staticmethod
    def validate_messages(messages: Iterable[dict[str, Any]] | None) -> list[dict[str, str]]:
        items = list(messages or [])
        if not items:
            raise InferenceError("messages_required", "At least one chat message is required.", status_code=400)
        if len(items) > MAX_MESSAGES:
            raise InferenceError(
                "too_many_messages",
                f"At most {MAX_MESSAGES} messages are accepted per call.",
                status_code=400,
            )
        out: list[dict[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                raise InferenceError("invalid_message", "Each message must be an object.", status_code=400)
            role = str(item.get("role") or "").strip().lower()
            content = str(item.get("content") or "")
            if role not in ALLOWED_ROLES:
                raise InferenceError(
                    "invalid_message_role",
                    f"Role {role!r} is not one of {ALLOWED_ROLES}.",
                    status_code=400,
                )
            if not content.strip():
                raise InferenceError("empty_message", "Message content must not be empty.", status_code=400)
            if len(content) > MAX_MESSAGE_CHARS:
                raise InferenceError(
                    "message_too_large",
                    f"Message content exceeds {MAX_MESSAGE_CHARS} characters.",
                    status_code=400,
                )
            out.append({"role": role, "content": content})
        return out

    @staticmethod
    def bounds(*, max_tokens: int, timeout_seconds: int) -> tuple[int, int]:
        tokens = max(1, min(MAX_NEW_TOKENS, int(max_tokens)))
        timeout = max(MIN_TIMEOUT_SECONDS, min(MAX_TIMEOUT_SECONDS, int(timeout_seconds)))
        return tokens, timeout

    def _prepare(self, messages: Any, max_tokens: int, temperature: float,
                 timeout_seconds: int, correlation_id: str | None,
                 expected_model_id: str | None = None) -> tuple[
                     list[dict[str, str]], InferenceBinding, str, int, int, str]:
        clean = self.validate_messages(messages)
        cid = (correlation_id or "").strip() or uuid.uuid4().hex
        tokens, timeout = self.bounds(max_tokens=max_tokens, timeout_seconds=timeout_seconds)
        binding = self.active_binding(correlation_id=cid)
        if expected_model_id and expected_model_id != binding.model_id:
            # A caller that names a model must not be answered by a different
            # one: that would make its own disclosure untrue. An expert has its
            # own endpoint, so it resolves from its own profile instead.
            binding = self.expert_binding(expected_model_id, correlation_id=cid)
        self._verify_binding(binding, cid)
        runtime = self.runtime_health(binding.kind, binding.endpoint)
        if not runtime.get("ready"):
            code = "inference_runtime_not_ready" if runtime.get("status") == "loading" else "inference_runtime_unavailable"
            raise InferenceError(
                code,
                f"llama-server at {binding.endpoint} is {runtime.get('status')}.",
                status_code=503,
                correlation_id=cid,
            )
        loaded = "" if binding.kind == "mock" else self.loaded_model_id(binding.endpoint)
        if self._model_matches(binding, loaded) is False:
            raise InferenceError(
                "model_profile_mismatch",
                f"Runtime has {loaded!r} loaded but the active profile expects "
                f"{Path(binding.model_path).name!r}.",
                status_code=409,
                correlation_id=cid,
                detail={"loaded_model_id": loaded, "profile_id": binding.profile_id},
            )
        # The runtime's own name for the model it has loaded. The payload must
        # use it: an endpoint (Cloud) serves its alias, and a 404 "unknown
        # model" is a naming refusal, not a missing model.
        return clean, binding, cid, tokens, timeout, loaded

    def _verify_binding(self, binding: InferenceBinding, cid: str) -> None:
        """Verify the shard hash once per (path, mtime, size) before serving.

        The registry pins the hash at validation time; this re-checks the file
        that is actually on disk, so a model replaced after activation is
        refused instead of served. A short/absent hash is legacy data and is
        left to activation-time validation.
        """
        if binding.kind == "mock":
            return
        expected = str(binding.model_hash or "").strip().lower()
        if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
            # Fail closed: a non-mock profile must pin a full SHA-256 digest.
            # The legacy NIBLIT_NATIVE_VERIFY_CHECKSUM=0 bypass is removed.
            raise InferenceError(
                "model_checksum_missing",
                "The active profile has no valid 64-hex model_hash; serving is refused.",
                status_code=409,
                correlation_id=cid,
                detail={"profile_id": binding.profile_id, "model_path": str(binding.model_path or "")},
            )
        path = Path(binding.model_path) if binding.model_path else None
        if path is None or not path.is_file():
            raise InferenceError(
                "model_file_missing",
                f"The active profile's model file is missing: {binding.model_path!r}.",
                status_code=409,
                correlation_id=cid,
            )
        try:
            stat = path.stat()
        except OSError as exc:
            raise InferenceError(
                "model_file_unreadable", f"Cannot stat {path.name}: {type(exc).__name__}.",
                status_code=409, correlation_id=cid,
            ) from exc
        key = (str(path), int(stat.st_ino), int(stat.st_size), int(stat.st_mtime_ns), expected)
        cached = self._verified.get(key)
        if cached is None:
            try:
                actual = _file_sha256(path)
            except OSError as exc:
                raise InferenceError(
                    "model_file_unreadable", f"Cannot read {path.name}: {type(exc).__name__}.",
                    status_code=409, correlation_id=cid,
                ) from exc
            cached = actual == expected
            self._verified[key] = cached
        if not cached:
            raise InferenceError(
                "model_checksum_mismatch",
                f"{path.name} does not match the active profile's sha256; serving is refused.",
                status_code=409,
                correlation_id=cid,
                detail={"profile_id": binding.profile_id, "model_path": str(path)},
            )

    def _payload(self, messages: list[dict[str, str]], binding: InferenceBinding,
                 tokens: int, temperature: float, stream: bool,
                 *, served_model_id: str = "",
                 response_format: dict[str, Any] | None = None,
                 tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": served_model_id or binding.model_id,
            "messages": messages,
            "max_tokens": tokens,
            "temperature": max(0.0, min(2.0, float(temperature))),
            "stream": stream,
        }
        if response_format:
            payload["response_format"] = response_format
        if tools:
            payload["tools"] = tools
        return payload

    def _record(self, *, action: str, binding: InferenceBinding | None, cid: str,
                outcome: str, detail: dict[str, Any]) -> None:
        try:
            self._auditor(
                action=action,
                target=(binding.model_id if binding else "none"),
                outcome=outcome,
                detail={"correlation_id": cid, "contract": CONTRACT, **detail},
            )
        except Exception:  # pragma: no cover - auditing must not break inference
            return None

    def _failure(self, code: str, message: str, *, status: int, cid: str,
                 binding: InferenceBinding | None, outcome: str = "failed",
                 detail: dict[str, Any] | None = None) -> InferenceError:
        """Record the one audit row for this call and build its error."""
        self._record(action="native_inference.chat", binding=binding, cid=cid,
                     outcome=outcome, detail={"code": code, **(detail or {})})
        # The structured detail is part of the refusal the caller sees, not only
        # of the audit row: a caller that distinguishes a checksum mismatch from
        # a model_not_active needs it on the exception.
        return InferenceError(code, message, status_code=status, correlation_id=cid,
                              detail=detail)

    def chat(
        self,
        messages: Any,
        *,
        max_tokens: int = DEFAULT_NEW_TOKENS,
        temperature: float = 0.2,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        correlation_id: str | None = None,
        expected_model_id: str | None = None,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        try:
            clean, binding, cid, tokens, timeout, served = self._prepare(
                messages, max_tokens, temperature, timeout_seconds, correlation_id,
                expected_model_id,
            )
        except InferenceError as exc:
            raise self._failure(exc.code, exc.message, status=exc.status_code,
                                cid=exc.correlation_id, binding=None, detail=exc.detail)
        started = self._clock()
        if binding.kind == "mock":
            last = clean[-1]["content"] if clean else ""
            text = "mock:" + " ".join(last.split())[:40]
            self._record(action="native_inference.chat", binding=binding, cid=cid,
                         outcome="ok", detail={"stream": False, "kind": "mock",
                                               "tokens": max(1, len(text) // 4)})
            return {
                "contract": CONTRACT,
                "status": "ok",
                "correlation_id": cid,
                "model_id": binding.model_id,
                "profile_id": binding.profile_id,
                "provider": "mock",
                "runtime_version": "mock",
                "ctx_size": binding.ctx_size,
                "text": text,
                "usage": {"completion_tokens": max(1, len(text) // 4)},
                "duration_ms": round((self._clock() - started) * 1000.0, 2),
                "agent_tools_enabled": False,
                "execution_dispatched": False,
            }
        try:
            with self._client(timeout) as client:
                resp = client.post(
                    f"{binding.endpoint}{_CHAT_PATH}",
                    json=self._payload(clean, binding, tokens, temperature, False,
                                       served_model_id=served,
                                       response_format=response_format, tools=tools),
                )
        except httpx.TimeoutException as exc:
            raise self._failure("inference_timeout", f"Inference exceeded {timeout}s.",
                                status=504, cid=cid, binding=binding, outcome="timeout",
                                detail={"timeout_seconds": timeout}) from exc
        except httpx.HTTPError as exc:
            raise self._failure("inference_runtime_unavailable", str(exc),
                                status=503, cid=cid, binding=binding,
                                detail={"error": type(exc).__name__}) from exc

        if resp.status_code >= 400:
            raise self._failure(
                "runtime_rejected_request",
                f"llama-server returned HTTP {resp.status_code}: {resp.text[:200]}",
                status=502, cid=cid, binding=binding,
                detail={"http_status": resp.status_code},
            )
        try:
            body = resp.json()
            choice = (body.get("choices") or [{}])[0]
            text = str((choice.get("message") or {}).get("content") or "")
        except (ValueError, AttributeError, IndexError) as exc:
            raise self._failure("runtime_response_invalid",
                                "llama-server returned no usable choice.",
                                status=502, cid=cid, binding=binding,
                                detail={"error": "malformed_response"}) from exc
        if not text.strip():
            raise self._failure("inference_empty_response",
                                "The model returned an empty answer.",
                                status=502, cid=cid, binding=binding,
                                detail={"error": "empty_response"})

        duration_ms = round((self._clock() - started) * 1000.0, 2)
        usage = body.get("usage") or {}
        self._record(action="native_inference.chat", binding=binding, cid=cid,
                     outcome="ok", detail={"duration_ms": duration_ms, "stream": False,
                                           "tokens": usage.get("completion_tokens")})
        return {
            "contract": CONTRACT,
            "status": "ok",
            "correlation_id": cid,
            "model_id": binding.model_id,
            "profile_id": binding.profile_id,
            "provider": _PROVIDER.get(binding.kind, "local_llama_cpp"),
            "kind": binding.kind,
            "runtime_version": binding.runtime_version or self.runtime_version(),
            "ctx_size": binding.ctx_size,
            "text": text,
            "usage": usage,
            "duration_ms": duration_ms,
            "agent_tools_enabled": bool(tools),
            "execution_dispatched": False,
        }

    def stream_chat(
        self,
        messages: Any,
        *,
        max_tokens: int = DEFAULT_NEW_TOKENS,
        temperature: float = 0.2,
        timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
        correlation_id: str | None = None,
        cancel_event: Any | None = None,
    ) -> Iterator[dict[str, Any]]:
        """Yield ``start``/``delta``/``done`` events; record ``cancelled`` on disconnect."""
        try:
            clean, binding, cid, tokens, timeout, served = self._prepare(
                messages, max_tokens, temperature, timeout_seconds, correlation_id,
            )
        except InferenceError as exc:
            self._record(action="native_inference.chat", binding=None, cid=exc.correlation_id,
                         outcome="failed", detail={"code": exc.code, "stream": True})
            raise
        started = self._clock()
        provider = _PROVIDER.get(binding.kind, "local_llama_cpp")
        if binding.kind == "mock":
            last = clean[-1]["content"] if clean else ""
            text = "mock:" + " ".join(last.split())[:40]
            yield {"event": "start", "contract": CONTRACT, "correlation_id": cid,
                   "model_id": binding.model_id, "profile_id": binding.profile_id,
                   "provider": "mock"}
            yield {"event": "delta", "text": text}
            self._record(action="native_inference.chat", binding=binding, cid=cid,
                         outcome="ok", detail={"stream": True, "kind": "mock",
                                               "chars": len(text)})
            yield {"event": "done", "correlation_id": cid, "model_id": binding.model_id,
                   "profile_id": binding.profile_id, "provider": "mock", "text": text,
                   "duration_ms": round((self._clock() - started) * 1000.0, 2)}
            return
        emitted: list[str] = []
        outcome = "failed"
        failure = ""
        try:
            with self._client(None) as client:
                with client.stream(
                    "POST",
                    f"{binding.endpoint}{_CHAT_PATH}",
                    json=self._payload(clean, binding, tokens, temperature, True,
                                       served_model_id=served),
                ) as resp:
                    if resp.status_code >= 400:
                        raw = resp.read().decode("utf-8", "replace")
                        raise InferenceError(
                            "runtime_rejected_request",
                            f"llama-server returned HTTP {resp.status_code}: {raw[:200]}",
                            status_code=502,
                            correlation_id=cid,
                        )
                    yield {"event": "start", "contract": CONTRACT, "correlation_id": cid,
                           "model_id": binding.model_id, "profile_id": binding.profile_id,
                           "provider": provider}
                    for line in resp.iter_lines():
                        if cancel_event is not None and cancel_event.is_set():
                            outcome = "cancelled"
                            yield {"event": "cancelled", "correlation_id": cid}
                            return
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            break
                        try:
                            delta = (json.loads(data).get("choices") or [{}])[0].get("delta") or {}
                        except (ValueError, AttributeError, IndexError):
                            continue
                        text = delta.get("content")
                        if text:
                            emitted.append(text)
                            yield {"event": "delta", "text": text}
            outcome = "ok"
            yield {"event": "done", "correlation_id": cid, "model_id": binding.model_id,
                   "profile_id": binding.profile_id, "provider": "local_llama_cpp",
                   "runtime_version": binding.runtime_version or self.runtime_version(),
                   "kind": binding.kind,
                   "text": "".join(emitted),
                   "duration_ms": round((self._clock() - started) * 1000.0, 2)}
        except GeneratorExit:
            outcome = "cancelled"
            raise
        except httpx.TimeoutException as exc:
            failure = "inference_timeout"
            yield {"event": "error", "code": failure, "correlation_id": cid,
                   "message": f"Inference exceeded {timeout}s."}
            raise InferenceError(failure, f"Inference exceeded {timeout}s.",
                                 status_code=504, correlation_id=cid) from exc
        except httpx.HTTPError as exc:
            failure = "inference_runtime_unavailable"
            yield {"event": "error", "code": failure, "correlation_id": cid,
                   "message": str(exc)}
            raise InferenceError(failure, str(exc), status_code=503, correlation_id=cid) from exc
        except InferenceError as exc:
            failure = exc.code
            yield {"event": "error", **exc.to_dict()}
            raise
        finally:
            # One row per call: success, failure, timeout or cancellation.
            self._record(action="native_inference.chat", binding=binding, cid=cid,
                         outcome=outcome,
                         detail={"stream": True, "chars": sum(len(p) for p in emitted),
                                 **({"error": failure} if failure else {})})


_GATEWAY: NativeInferenceGateway | None = None


def _control_audit(*, action: str, target: str, outcome: str,
                   detail: dict[str, Any]) -> None:
    """Persist a gateway audit row in the append-only control ledger."""
    from modules.control_api import AuditLog

    AuditLog().append(actor="native-inference", action=action, target=target,
                      outcome=outcome, detail=detail)


def get_native_inference_gateway() -> NativeInferenceGateway:
    global _GATEWAY
    if _GATEWAY is None:
        # Every call gets exactly one row in the operator-visible ledger; the
        # audit write must not be able to break inference, so _record swallows
        # ledger errors.
        _GATEWAY = NativeInferenceGateway(auditor=_control_audit)
    return _GATEWAY


__all__ = [
    "CONTRACT",
    "DEFAULT_NEW_TOKENS",
    "InferenceBinding",
    "InferenceError",
    "MAX_NEW_TOKENS",
    "NativeInferenceGateway",
    "get_native_inference_gateway",
]
