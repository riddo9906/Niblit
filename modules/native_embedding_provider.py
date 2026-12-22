"""Core-owned embedding and rerank providers.

Local ONNX e5-small is the default and only automatic embedding provider. Cloud
embeddings are opt-in (``NIBLIT_EMBEDDINGS_ALLOW_REMOTE=1``) and always
disclosed. Reranking is local-only: with no registered cross-encoder the caller
receives an explicit ``rerank_unavailable`` instead of a silent remote call.
"""
from __future__ import annotations

import os
import threading
from pathlib import Path
from typing import Any, Sequence

import httpx

CONTRACT = "niblit.native-embedding/1"
def _default_model_dir() -> str:
    explicit = os.getenv("NIBLIT_EMBEDDING_MODEL_DIR", "").strip()
    if explicit:
        return explicit
    gguf = os.getenv("NIBLIT_GGUF_MODEL_DIR", "").strip()
    if gguf:
        return str(Path(gguf) / "onnx" / "e5-small")
    return str(Path(__file__).resolve().parents[1] / "models" / "onnx" / "e5-small")


DEFAULT_MODEL_DIR = _default_model_dir()
DEFAULT_DIMENSIONS = 384
DEFAULT_MAX_TOKENS = 512
REMOTE_OPT_IN_ENV = "NIBLIT_EMBEDDINGS_ALLOW_REMOTE"
MODEL_DIR_ENV = "NIBLIT_EMBEDDING_MODEL_DIR"
E5_MODEL_ID = "intfloat/multilingual-e5-small"


class EmbeddingUnavailable(RuntimeError):
    """Local provider cannot run (or no reranker is registered)."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code if not detail else f"{code}: {detail}")
        self.code = code
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "detail": self.detail}


class LocalOnnxEmbeddingProvider:
    """e5-small ONNX: prefix → tokenize → mean-pool → L2 normalize."""

    provider = "local_onnx"
    model_id = E5_MODEL_ID

    def __init__(
        self,
        model_dir: str | Path | None = None,
        *,
        dimensions: int = DEFAULT_DIMENSIONS,
        max_tokens: int = DEFAULT_MAX_TOKENS,
        query_prefix: str = "query: ",
        document_prefix: str = "passage: ",
    ) -> None:
        self.model_dir = Path(
            model_dir or _default_model_dir()
        )
        self.dimensions = int(dimensions)
        self.max_tokens = int(max_tokens)
        self.query_prefix = query_prefix
        self.document_prefix = document_prefix
        self._lock = threading.Lock()
        self._session: Any | None = None
        self._tokenizer: Any | None = None
        self._input_names: set[str] = set()

    @property
    def model_path(self) -> Path:
        return self.model_dir / "model.onnx"

    @property
    def tokenizer_path(self) -> Path:
        return self.model_dir / "tokenizer.json"

    def _preflight(self) -> str:
        if not self.model_path.is_file():
            return "local_embedding_model_missing"
        if not self.tokenizer_path.is_file():
            return "local_embedding_tokenizer_missing"
        return ""

    def availability(self) -> dict[str, Any]:
        if self._session is not None:
            return {"available": True, "code": "", "loaded": True,
                    "provider": self.provider, "model_id": self.model_id,
                    "model_dir": str(self.model_dir), "dimensions": self.dimensions}
        code = self._preflight()
        return {
            "available": not code,
            "code": code,
            "loaded": False,
            "provider": self.provider,
            "model_id": self.model_id,
            "model_dir": str(self.model_dir),
            "dimensions": self.dimensions,
        }

    def _ensure_loaded(self) -> None:
        with self._lock:
            if self._session is not None and self._tokenizer is not None:
                return
            code = self._preflight()
            if code:
                raise EmbeddingUnavailable(code, str(self.model_dir))
            try:
                import onnxruntime as ort
            except ImportError as exc:
                raise EmbeddingUnavailable(
                    "onnxruntime_missing", "pip install onnxruntime (optional extra)"
                ) from exc
            try:
                from tokenizers import Tokenizer
            except ImportError as exc:
                raise EmbeddingUnavailable("tokenizers_missing", "pip install tokenizers") from exc
            try:
                tokenizer = Tokenizer.from_file(str(self.tokenizer_path))
                tokenizer.enable_truncation(max_length=self.max_tokens)
                session = ort.InferenceSession(
                    str(self.model_path), providers=["CPUExecutionProvider"]
                )
            except Exception as exc:
                raise EmbeddingUnavailable(
                    "local_embedding_model_invalid", type(exc).__name__
                ) from exc
            self._tokenizer = tokenizer
            self._session = session
            self._input_names = {item.name for item in session.get_inputs()}

    def _prepare(self, text: str, input_type: str) -> str:
        prefix = self.query_prefix if input_type == "query" else self.document_prefix
        return f"{prefix}{text}"

    def embed(self, texts: Sequence[str], *, input_type: str = "passage") -> list[list[float]]:
        items = [str(t) for t in (texts or [])]
        if not items:
            raise EmbeddingUnavailable("embedding_input_required")
        self._ensure_loaded()
        assert self._session is not None and self._tokenizer is not None
        try:
            import numpy as np
        except ImportError as exc:  # pragma: no cover - numpy ships with onnxruntime
            raise EmbeddingUnavailable("numpy_missing") from exc

        encodings = self._tokenizer.encode_batch(
            [self._prepare(t, input_type) for t in items]
        )
        width = max(1, max(len(enc.ids) for enc in encodings))
        ids = np.zeros((len(encodings), width), dtype=np.int64)
        mask = np.zeros((len(encodings), width), dtype=np.int64)
        for row, enc in enumerate(encodings):
            length = min(len(enc.ids), width)
            ids[row, :length] = enc.ids[:length]
            mask[row, :length] = 1
        feed: dict[str, Any] = {"input_ids": ids, "attention_mask": mask}
        if "token_type_ids" in self._input_names:
            feed["token_type_ids"] = np.zeros_like(ids)
        hidden = self._session.run(None, feed)[0]
        weights = mask[:, :, None].astype("float32")
        pooled = (hidden * weights).sum(axis=1) / np.clip(weights.sum(axis=1), 1e-6, None)
        norms = np.linalg.norm(pooled, axis=1, keepdims=True)
        pooled = pooled / np.maximum(norms, 1e-12)
        vectors = pooled.astype("float32").tolist()
        for vector in vectors:
            if len(vector) != self.dimensions:
                raise EmbeddingUnavailable(
                    "embedding_dimension_mismatch",
                    f"expected={self.dimensions},got={len(vector)}",
                )
        return vectors


class CloudEmbeddingProvider:
    """Explicit, opt-in remote embeddings. Never selected automatically."""

    provider = "cloud_embeddings"

    def __init__(
        self,
        cloud_url: str | None = None,
        *,
        model_id: str = "e5-small-onnx-384",
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.cloud_url = (
            cloud_url or os.getenv("NIBLIT_CLOUD_SERVER_URL") or "http://127.0.0.1:8791"
        ).rstrip("/")
        self.model_id = model_id
        self.timeout = timeout
        self._transport = transport

    def availability(self) -> dict[str, Any]:
        return {"available": True, "provider": self.provider, "url": self.cloud_url,
                "model_id": self.model_id, "opt_in": True}

    def embed(self, texts: Sequence[str], *, input_type: str = "passage") -> list[list[float]]:
        try:
            with httpx.Client(timeout=self.timeout, trust_env=False,
                              transport=self._transport) as client:
                resp = client.post(
                    f"{self.cloud_url}/v1/embeddings",
                    json={"input": list(texts), "model": self.model_id, "input_type": input_type},
                )
                resp.raise_for_status()
                body = resp.json()
        except httpx.HTTPError as exc:
            raise EmbeddingUnavailable("cloud_embedding_failed", type(exc).__name__) from exc
        except ValueError as exc:
            raise EmbeddingUnavailable("cloud_embedding_response_invalid") from exc
        return [item["embedding"] for item in (body.get("data") or [])]


class EmbeddingRouter:
    """Local-first embedding with an explicit, disclosed opt-in fallback."""

    def __init__(
        self,
        *,
        model_dir: str | Path | None = None,
        dimensions: int = DEFAULT_DIMENSIONS,
        cloud_url: str | None = None,
        allow_remote: bool | None = None,
        local: Any | None = None,
        remote: Any | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.local = local or LocalOnnxEmbeddingProvider(model_dir, dimensions=dimensions)
        self.allow_remote = (
            (os.getenv(REMOTE_OPT_IN_ENV, "").strip().lower() in ("1", "true", "yes"))
            if allow_remote is None else bool(allow_remote)
        )
        self.remote = remote or CloudEmbeddingProvider(cloud_url, transport=transport)

    def availability(self) -> dict[str, Any]:
        local = self.local.availability()
        return {
            "contract": CONTRACT,
            "local": local,
            "remote": {"enabled": self.allow_remote, "opt_in_env": REMOTE_OPT_IN_ENV},
            "active_provider": local.get("provider") if local.get("available") else (
                "cloud_embeddings" if self.allow_remote else "unavailable"
            ),
        }

    def embed(self, texts: Sequence[str], *, input_type: str = "passage") -> tuple[list[list[float]], dict[str, Any]]:
        try:
            vectors = self.local.embed(texts, input_type=input_type)
            return vectors, {
                "provider": self.local.provider,
                "model_id": getattr(self.local, "model_id", E5_MODEL_ID),
                "local": True,
                "fallback_used": False,
            }
        except EmbeddingUnavailable as exc:
            if not self.allow_remote:
                raise EmbeddingUnavailable(
                    "local_embedding_unavailable",
                    f"{exc.code}; remote embeddings require {REMOTE_OPT_IN_ENV}=1",
                ) from exc
            vectors = self.remote.embed(texts, input_type=input_type)
            return vectors, {
                "provider": self.remote.provider,
                "model_id": getattr(self.remote, "model_id", ""),
                "local": False,
                "fallback_used": True,
                "fallback_reason": exc.code,
            }


class RerankerRegistry:
    """Local rerankers registered by Core; absence is an explicit error.

    No loader ships here: a cross-encoder is registered with ``register`` (or
    ``get_reranker_registry``) at startup. Until then ``rerank`` reports
    ``rerank_unavailable`` instead of calling a remote service.
    """

    def __init__(self) -> None:
        self._rerankers: dict[str, Any] = {}

    def register(self, name: str, reranker: Any) -> Any:
        self._rerankers[name] = reranker
        return reranker

    def resolve(self, name: str | None = None) -> Any:
        key = name or next(iter(self._rerankers), "")
        reranker = self._rerankers.get(key) if key else None
        if reranker is None:
            raise EmbeddingUnavailable(
                "rerank_unavailable",
                "no local reranker registered; register a cross-encoder before requesting rerank",
            )
        return reranker

    def availability(self) -> dict[str, Any]:
        return {
            "provider": "local_only",
            "available": bool(self._rerankers),
            "registered": sorted(self._rerankers),
            "remote_fallback": False,
        }


_RERANKERS = RerankerRegistry()


def get_reranker_registry() -> RerankerRegistry:
    """Process-wide registry so Core can register a reranker once."""
    return _RERANKERS


__all__ = [
    "CONTRACT",
    "CloudEmbeddingProvider",
    "DEFAULT_DIMENSIONS",
    "EmbeddingRouter",
    "EmbeddingUnavailable",
    "LocalOnnxEmbeddingProvider",
    "REMOTE_OPT_IN_ENV",
    "RerankerRegistry",
    "get_reranker_registry",
]
