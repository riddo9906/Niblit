"""Shared local-inference contract for the llama.cpp and Ollama harnesses.

Schema: niblit.inference-harness/1
Model IDs are the canonical Core IDs (schema niblit.model-list/1); this layer
exposes a backend-scoped view of them and never owns a second registry.
"""
from __future__ import annotations

import json
from typing import Any, Optional

HARNESS_CONTRACT = "niblit.inference-harness/1"
HEALTH_SCHEMA = "niblit.inference-harness.health/1"
MODELS_SCHEMA = "niblit.inference-harness.modellist/1"
CHAT_SCHEMA = "niblit.inference-harness.chat/1"
EVENT_SCHEMA = "niblit.inference-harness.event/1"
ERROR_SCHEMA = "niblit.inference-harness.error/1"
CANONICAL_MODEL_LIST_SCHEMA = "niblit.model-list/1"

BACKENDS = ("llamacpp", "ollama")

ERROR_CODES = {
    "invalid_request": 400,
    "model_not_found": 404,
    "capability_unsupported": 400,
    "non_loopback_refused": 403,
    "security_refused": 403,
    "security_unavailable": 503,
    "backend_unavailable": 503,
    "backend_loading": 503,
    "backend_timeout": 504,
    "backend_http_error": 502,
    "backend_auth_refused": 502,
    "backend_auth_unavailable": 503,
    "stream_incomplete": 502,
}


class HarnessError(Exception):
    """Normalized layer error; code is stable and safe to log/return."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        backend: Optional[str] = None,
        retryable: bool = False,
        upstream_status: Optional[int] = None,
        status: Optional[int] = None,
    ) -> None:
        super().__init__(message)
        self.code = code if code in ERROR_CODES else "backend_http_error"
        self.message = str(message)
        self.backend = backend
        self.retryable = bool(retryable)
        self.upstream_status = upstream_status
        self.status = status if status is not None else ERROR_CODES[self.code]

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"


def error_envelope(err: HarnessError) -> dict[str, Any]:
    error: dict[str, Any] = {
        "code": err.code,
        "message": err.message,
        "backend": err.backend,
        "retryable": err.retryable,
    }
    if err.upstream_status is not None:
        error["upstream_status"] = err.upstream_status
    return {"schema": ERROR_SCHEMA, "error": error}


def event(kind: str, **fields: Any) -> dict[str, Any]:
    return {"schema": EVENT_SCHEMA, "type": kind, **fields}


def sse_line(payload: Any) -> str:
    if payload == "[DONE]":
        return "data: [DONE]\n\n"
    return "data: " + json.dumps(payload, ensure_ascii=False) + "\n\n"
