"""One local model inference layer (llama.cpp + Ollama harnesses) for Niblit Core.

Contract schema: niblit.inference-harness/1
Routes: /v1/local-inference/{health,models,chat} on the existing Core port.
"""
from .contract import (
    HARNESS_CONTRACT, CHAT_SCHEMA, EVENT_SCHEMA, HEALTH_SCHEMA, MODELS_SCHEMA,
    ERROR_SCHEMA, HarnessError, error_envelope,
)
from .layer import LocalInferenceLayer, get_layer

__all__ = [
    "HARNESS_CONTRACT", "CHAT_SCHEMA", "EVENT_SCHEMA", "HEALTH_SCHEMA",
    "MODELS_SCHEMA", "ERROR_SCHEMA", "HarnessError", "error_envelope",
    "LocalInferenceLayer", "get_layer",
]
