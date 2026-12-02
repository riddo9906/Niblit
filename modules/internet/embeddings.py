"""Core client for the verified Cloud embedding contract.

R20 refused semantic retrieval because no embedding contract had been verified.
R21 completes it: Cloud serves a versioned embedding capability, and this module
is the *client and validator*. Core never trusts a vector it has not checked
against the identity it asked for.

Validation performed before any vector is used:

* the response contract and model id match what the identity endpoint declared;
* the declared weights digest is present and unchanged;
* the number of vectors equals the number of inputs, in order;
* every vector has exactly `dimensions` finite components;
* when `normalized` is true, the L2 norm is 1 within a stated tolerance.

A mismatch is a hard failure (`EmbeddingContractError`), never a fallback that
would silently mix vector spaces from different models. Mixing vectors from two
models produces meaningless similarity scores, which is worse than no semantic
retrieval at all.
"""

from __future__ import annotations

import math
import os
import time
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

CONTRACT = "niblit.embedding/1"
CLIENT_CONTRACT = "niblit.embedding-client/1"
NORM_TOLERANCE = 5e-3

#: Kinds understood by the E5-family preprocessing contract.
INPUT_KINDS = ("query", "passage", "text")


class EmbeddingUnavailable(Exception):
    """Cloud does not offer a verified embedding capability right now."""


class EmbeddingContractError(Exception):
    """Cloud answered, but the answer violates the declared contract."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


@dataclass
class EmbeddingIdentity:
    model_id: str
    model_version: str
    weights_sha256: str
    dimensions: int
    normalized: bool
    dtype: str
    max_input_tokens: int
    preprocessing_version: str
    distance_metric: str
    runtime: str
    tokenizer: str
    ready: bool
    algorithm: str = ""
    limitations: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id, "model_version": self.model_version,
            "weights_sha256": self.weights_sha256, "dimensions": self.dimensions,
            "normalized": self.normalized, "dtype": self.dtype,
            "max_input_tokens": self.max_input_tokens,
            "preprocessing_version": self.preprocessing_version,
            "distance_metric": self.distance_metric, "runtime": self.runtime,
            "tokenizer": self.tokenizer, "ready": self.ready,
            "algorithm": self.algorithm, "limitations": list(self.limitations),
        }

    def fingerprint(self) -> str:
        """Identity that a vector index must be keyed by."""
        return f"{self.model_id}@{self.model_version}#{self.weights_sha256[:16]}:{self.dimensions}"


@dataclass
class EmbeddingBatch:
    identity: EmbeddingIdentity
    vectors: list[list[float]]
    latency_ms: float
    model_call: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {"identity": self.identity.as_dict(), "count": len(self.vectors),
                "latency_ms": self.latency_ms, "model_call": self.model_call}


def _require(mapping: dict[str, Any], key: str, kind: type) -> Any:
    value = mapping.get(key)
    if not isinstance(value, kind):
        raise EmbeddingContractError("missing_field", f"{key} must be {kind.__name__}")
    return value


class EmbeddingClient:
    def __init__(self, base_url: str | None = None, *, timeout: float = 120.0,
                 model_id: str | None = None) -> None:
        self.base_url = (base_url or os.environ.get("NIBLIT_CLOUD_URL")
                         or os.environ.get("NIBLIT_INFERENCE_URL") or "").rstrip("/")
        self.timeout = timeout
        self.requested_model = model_id or os.environ.get("NIBLIT_EMBEDDING_MODEL") or None
        self._identity: EmbeddingIdentity | None = None
        self._reason = ""
        self._checked_at = 0.0

    # ── identity ─────────────────────────────────────────────────────────
    def identity(self, *, refresh: bool = False, max_age: float = 60.0) -> EmbeddingIdentity | None:
        if self._identity is not None and not refresh and time.time() - self._checked_at < max_age:
            return self._identity
        self._checked_at = time.time()
        if not self.base_url:
            self._identity, self._reason = None, "NIBLIT_CLOUD_URL is not configured"
            return None
        try:
            import httpx

            with httpx.Client(timeout=min(self.timeout, 15.0), trust_env=False) as client:
                response = client.get(f"{self.base_url}/v1/embeddings/model")
            if response.status_code != 200:
                self._identity = None
                self._reason = f"/v1/embeddings/model returned {response.status_code}"
                return None
            body = response.json()
        except Exception as exc:
            self._identity = None
            self._reason = f"embedding identity unreachable: {type(exc).__name__}"
            return None
        try:
            identity = self._parse_identity(body)
        except EmbeddingContractError as exc:
            self._identity, self._reason = None, f"{exc.code}: {exc.detail}"
            return None
        if self.requested_model and identity.model_id != self.requested_model:
            self._identity = None
            self._reason = (f"Cloud serves {identity.model_id!r}, "
                            f"requested {self.requested_model!r}")
            return None
        self._identity, self._reason = identity, ""
        return identity

    def _parse_identity(self, body: dict[str, Any]) -> EmbeddingIdentity:
        if body.get("contract") != CONTRACT:
            raise EmbeddingContractError("contract_mismatch",
                                         f"expected {CONTRACT}, got {body.get('contract')!r}")
        dimensions = int(body.get("dimensions") or 0)
        if not 8 <= dimensions <= 8192:
            raise EmbeddingContractError("invalid_dimensions", str(dimensions))
        digest = str(body.get("weights_sha256") or "")
        if len(digest) != 64:
            raise EmbeddingContractError("missing_weights_digest", digest[:16])
        return EmbeddingIdentity(
            model_id=_require(body, "model_id", str),
            model_version=str(body.get("model_version") or ""),
            weights_sha256=digest,
            dimensions=dimensions,
            normalized=bool(body.get("normalized")),
            dtype=str(body.get("dtype") or "float32"),
            max_input_tokens=int(body.get("max_input_tokens") or 0),
            preprocessing_version=str(body.get("preprocessing_version") or ""),
            distance_metric=str(body.get("distance_metric") or ""),
            runtime=str(body.get("runtime") or ""),
            tokenizer=str(body.get("tokenizer") or ""),
            ready=bool(body.get("ready")),
            algorithm=str(body.get("algorithm") or ""),
            limitations=list(body.get("limitations") or []),
        )

    @property
    def unavailable_reason(self) -> str:
        if self._identity is None and not self._reason:
            self.identity()
        return self._reason

    # ── inference ────────────────────────────────────────────────────────
    def embed(self, texts: Sequence[str], *, kind: str = "passage") -> EmbeddingBatch:
        identity = self.identity()
        if identity is None:
            raise EmbeddingUnavailable(self.unavailable_reason or "no embedding identity")
        if not identity.ready:
            raise EmbeddingUnavailable("Cloud reports the embedding model is not ready")
        if kind not in INPUT_KINDS:
            raise EmbeddingContractError("invalid_input_kind", kind)
        inputs = [text if text.strip() else " " for text in texts]
        if not inputs:
            return EmbeddingBatch(identity=identity, vectors=[], latency_ms=0.0)
        started = time.time()
        try:
            import httpx

            with httpx.Client(timeout=self.timeout, trust_env=False) as client:
                response = client.post(f"{self.base_url}/v1/embeddings",
                                       json={"contract": CONTRACT, "input": inputs,
                                             "input_kind": kind,
                                             "model_id": identity.model_id},
                                       headers=_trace_headers())
        except Exception as exc:
            raise EmbeddingUnavailable(f"embedding request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise EmbeddingUnavailable(f"Cloud returned {response.status_code} for embeddings")
        body = response.json()
        vectors = self._validate_batch(body, identity, expected=len(inputs))
        return EmbeddingBatch(identity=identity, vectors=vectors,
                              latency_ms=round((time.time() - started) * 1000, 1))

    def _validate_batch(self, body: dict[str, Any], identity: EmbeddingIdentity,
                        *, expected: int) -> list[list[float]]:
        if body.get("contract") != CONTRACT:
            raise EmbeddingContractError("contract_mismatch", str(body.get("contract")))
        if body.get("model_id") != identity.model_id:
            raise EmbeddingContractError("model_mismatch",
                                         f"asked {identity.model_id}, got {body.get('model_id')}")
        if body.get("weights_sha256") != identity.weights_sha256:
            raise EmbeddingContractError("weights_digest_changed",
                                         "served vectors are from different weights")
        if int(body.get("dimensions") or 0) != identity.dimensions:
            raise EmbeddingContractError("dimension_mismatch", str(body.get("dimensions")))
        data = body.get("data")
        if not isinstance(data, list) or len(data) != expected:
            raise EmbeddingContractError("incomplete_batch",
                                         f"expected {expected} vectors, got "
                                         f"{len(data) if isinstance(data, list) else 'none'}")
        ordered: list[list[float] | None] = [None] * expected
        for item in data:
            index = item.get("index")
            embedding = item.get("embedding")
            if not isinstance(index, int) or not 0 <= index < expected:
                raise EmbeddingContractError("invalid_index", str(index))
            if not isinstance(embedding, list):
                raise EmbeddingContractError("invalid_vector", f"index {index}")
            if len(embedding) != identity.dimensions:
                raise EmbeddingContractError(
                    "dimension_mismatch",
                    f"vector {index} has {len(embedding)} of {identity.dimensions}")
            vector: list[float] = []
            for component in embedding:
                value = float(component)
                if not math.isfinite(value):
                    raise EmbeddingContractError("non_finite_component", f"index {index}")
                vector.append(value)
            if identity.normalized:
                norm = math.sqrt(sum(component * component for component in vector))
                if abs(norm - 1.0) > NORM_TOLERANCE:
                    raise EmbeddingContractError("not_normalized",
                                                 f"index {index} norm {norm:.6f}")
            ordered[index] = vector
        if any(vector is None for vector in ordered):
            raise EmbeddingContractError("incomplete_batch", "duplicate or missing indices")
        return [vector for vector in ordered if vector is not None]  # type: ignore[misc]

    def capability(self) -> dict[str, Any]:
        identity = self.identity()
        if identity is None:
            return {"available": False, "reason": self.unavailable_reason,
                    "contract": CONTRACT, "base_url": self.base_url}
        return {"available": bool(identity.ready), "contract": CONTRACT,
                "base_url": self.base_url,
                "reason": "" if identity.ready else "model not ready",
                **identity.as_dict()}


def cosine(left: Sequence[float], right: Sequence[float]) -> float:
    """Cosine similarity for two already-normalised vectors, with a guard."""
    if not left or len(left) != len(right):
        raise ValueError("vector dimensions differ")
    dot = sum(a * b for a, b in zip(left, right))
    left_norm = math.sqrt(sum(a * a for a in left))
    right_norm = math.sqrt(sum(b * b for b in right))
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return dot / (left_norm * right_norm)


def _trace_headers() -> dict[str, str]:
    """W3C trace context for the Cloud call, when Core is tracing."""
    try:
        from modules import telemetry

        return telemetry.inject({})
    except Exception:
        return {}


__all__ = ["CLIENT_CONTRACT", "CONTRACT", "EmbeddingBatch", "EmbeddingClient",
           "EmbeddingContractError", "EmbeddingIdentity", "EmbeddingUnavailable", "cosine"]
