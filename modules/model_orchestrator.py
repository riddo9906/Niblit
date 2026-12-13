#!/usr/bin/env python3
"""
modules/model_orchestrator.py — Phase 21 Multi-Model Orchestration

Automatically selects the best available model for a given task,
replacing the manual model-swapping approach with intelligent delegation.

Model roster
------------
Model           | Role                        | Env flag
----------------|-----------------------------|-----------------------
Llama 3.2 1B    | Reasoning / medium tasks    | NIBLIT_LLAMA_ENABLED=1
Qwen 0.5B       | Fast fallback / light tasks | always available (local)
Remote GPT      | Deep synthesis / complex    | OPENAI_API_KEY set
TFT adapter     | Market forecasting          | always available (EWMA)
Cloud LLM       | Remote LLM (Ollama etc.)    | NIBLIT_CLOUD_LLM_URL set

Selection logic (from ``select()``)
------------------------------------
1. Query :class:`~modules.runtime_resource_manager.RuntimeResourceManager`
   for resource constraints.
2. Consider the task's ``complexity``, ``requires_forecast``, and
   ``safety_level`` fields.
3. Return the model descriptor best matching all constraints.

Output
------
:class:`ModelSelection`::

    model_id      : str   — "qwen" | "llama3" | "gpt" | "tft" | "cloud"
    reason        : str   — human-readable rationale
    fallback      : str   — fallback model_id if primary fails
    is_local      : bool  — True when the model runs on-device
    max_tokens    : int   — recommended context window

Configuration (env vars)
------------------------
    NIBLIT_MO_ENABLED         — "0" to disable (default 1)
    NIBLIT_LLAMA_ENABLED      — "1" to include Llama 3.2 in roster (default 1)
    OPENAI_API_KEY            — set to enable remote GPT delegation
    NIBLIT_CLOUD_LLM_URL      — Ollama / LMStudio / custom URL
    NIBLIT_MO_HEALTH_PROBE           — "0" to disable health probing (default 1)
    NIBLIT_MO_HEALTH_TTL_SECONDS     — verdict cache lifetime (default 15.0)
    NIBLIT_MO_HEALTH_TIMEOUT_SECONDS — per-probe timeout (default 1.5)
    NIBLIT_MO_VERIFY_GGUF_MAGIC      — validate .gguf magic/version (default 1)
    NIBLIT_MO_VERIFY_GGUF_STRUCTURE  — also check tensor/KV counts (default 0)
    NIBLIT_MO_REJECT_TRUNCATED_BODY  — require a plausible tensor body (default 0)
    NIBLIT_MO_BLOCK_DEGRADED_REMOTE  — make a degraded remote blocking (default 0)
    NIBLIT_NATIVE_LLM_ENABLED        — "0" to drop the native model (default 1)
    NIBLIT_NATIVE_LLM_CONFIG         — native architecture config path

Usage::

    from modules.model_orchestrator import get_model_orchestrator

    orch = get_model_orchestrator()
    sel = orch.select(task={"complexity": 0.8, "requires_forecast": False})
    print(sel.model_id, sel.reason)
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import socket
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, Iterable, List, Optional

log = logging.getLogger(__name__)

_ENABLED: bool = os.getenv("NIBLIT_MO_ENABLED", "1").strip() not in ("0", "false")
_LLAMA_ENABLED: bool = os.getenv("NIBLIT_LLAMA_ENABLED", "1").strip() == "1"
_GPT_AVAILABLE: bool = bool(os.getenv("OPENAI_API_KEY", "").strip())
_CLOUD_URL: str = os.getenv("NIBLIT_CLOUD_LLM_URL", "").strip()
_NATIVE_ENABLED: bool = os.getenv("NIBLIT_NATIVE_LLM_ENABLED", "1").strip() not in ("0", "false")


def _env_float(name: str, default: float) -> float:
    """Read a numeric env override without ever raising on bad input."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Bounded, cacheable health probing (see ``HealthProbe``). Defaults are a short
# TTL so a recovered provider is picked up quickly, and a hard timeout so a
# black-holed endpoint cannot stall ``select()``.
_HEALTH_PROBE_ENABLED: bool = os.getenv("NIBLIT_MO_HEALTH_PROBE", "1").strip() not in ("0", "false")
_HEALTH_TTL_SECONDS: float = max(0.0, _env_float("NIBLIT_MO_HEALTH_TTL_SECONDS", 15.0))
_HEALTH_TIMEOUT_SECONDS: float = max(0.05, _env_float("NIBLIT_MO_HEALTH_TIMEOUT_SECONDS", 1.5))

# GGUF header verification. Existence alone cannot tell a real artifact from a
# truncated download or a non-GGUF file renamed to ``*.gguf``, so the local probe
# also validates the magic and version bytes. Only the header is read — routing
# never touches a multi-gigabyte tensor payload.
_VERIFY_GGUF_MAGIC: bool = os.getenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "1").strip() not in ("0", "false")
# Structural verification is opt-in. The 8-byte magic check stays the default so
# minimal fixtures and older artifacts keep routing normally; an operator who
# wants truncated bodies demoted enables these explicitly.
_VERIFY_GGUF_STRUCTURE: bool = os.getenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", "0").strip() not in ("0", "false")
_REJECT_TRUNCATED_BODY: bool = os.getenv("NIBLIT_MO_REJECT_TRUNCATED_BODY", "0").strip() not in ("0", "false")

# Degraded remote escalation policy. ``degraded`` is advisory by default: a
# reachable-but-unserviceable provider stays a candidate because ``qwen`` is the
# terminal fallback. Operators who prefer strict fail-closed routing can flip
# this so a degraded *remote* candidate is skipped exactly like an unhealthy one.
_BLOCK_DEGRADED_REMOTE: bool = os.getenv("NIBLIT_MO_BLOCK_DEGRADED_REMOTE", "0").strip() not in ("0", "false")
_REMOTE_MODEL_IDS = frozenset({"cloud", "gpt"})


# ── Model descriptors ──────────────────────────────────────────────────────────

@dataclass
class ModelDescriptor:
    model_id: str
    display_name: str
    is_local: bool
    max_tokens: int
    complexity_threshold: float   # tasks with complexity > this are passed up
    ram_requirement_mb: float     # approximate RAM footprint


_MODELS: List[ModelDescriptor] = [
    ModelDescriptor("llama3","Llama 3.2 1B",      is_local=True,  max_tokens=16384, complexity_threshold=0.75, ram_requirement_mb=2000),
    ModelDescriptor("qwen",  "Qwen 2.5 0.5B",    is_local=True,  max_tokens=2048,  complexity_threshold=0.5, ram_requirement_mb=800),
    ModelDescriptor("cloud", "Cloud LLM (Ollama)",is_local=False, max_tokens=16384, complexity_threshold=0.9, ram_requirement_mb=0),
    ModelDescriptor("gpt",   "Remote GPT",        is_local=False, max_tokens=16384, complexity_threshold=1.0, ram_requirement_mb=0),
    ModelDescriptor("tft",   "TFT Forecast",      is_local=True,  max_tokens=0,     complexity_threshold=0.0, ram_requirement_mb=100),
    ModelDescriptor("native","Niblit Native LLM", is_local=True,  max_tokens=4096,  complexity_threshold=0.0, ram_requirement_mb=64),
]

_LLAMA_PRIORITY_INTENTS = {
    "reasoning",
    "reflection",
    "runtime_analysis",
    "telemetry_interpretation",
    "architecture_reasoning",
    "memory_synthesis",
    "ale_interpretation",
    "knowledge_gap_synthesis",
    "summarization",
}

# Intents that belong to the standalone native parameter architecture rather
# than to an external GGUF/Ollama model.
_NATIVE_INTENTS = {
    "native",
    "native_reasoning",
    "parameter_introspection",
    "weight_audit",
    "bias_calibration",
}


# ── Health probing ────────────────────────────────────────────────────────────
#
# The orchestrator must never hang or crash because a provider is unreachable.
# A probe therefore has three properties:
#   * bounded     — every network call receives ``timeout_seconds`` and reads a
#                   capped number of bytes;
#   * cached      — verdicts live for ``ttl_seconds`` so the hot routing path
#                   does not pay for I/O on every ``select()``;
#   * fail-closed — an exception or an explicit negative verdict makes that
#                   candidate ineligible, never the whole orchestrator.
#
# The states are deliberately distinct. ``unhealthy`` removes a candidate from
# the cascade; ``degraded`` (reachable but not fully serviceable) and
# ``unknown`` (probe disabled or artifact not configured) are advisory, because
# the caller still needs a usable answer and ``qwen`` remains the terminal
# local fallback.

HEALTH_HEALTHY = "healthy"
HEALTH_DEGRADED = "degraded"
HEALTH_UNHEALTHY = "unhealthy"
HEALTH_UNKNOWN = "unknown"

HEALTH_REASON_PROBE_DISABLED = "health_probe_disabled"
HEALTH_REASON_NOT_CONFIGURED = "local_artifact_not_configured"
HEALTH_REASON_ARTIFACT_MISSING = "artifact_missing"
HEALTH_REASON_ENDPOINT_UNREACHABLE = "endpoint_unreachable"
HEALTH_REASON_ENDPOINT_TIMEOUT = "endpoint_timeout"
HEALTH_REASON_PROVIDER_DISABLED = "provider_disabled"
# GGUF header verdicts (see :func:`gguf_header_state`).
HEALTH_REASON_ARTIFACT_CORRUPT = "artifact_corrupt"
HEALTH_REASON_ARTIFACT_TRUNCATED = "artifact_truncated"
HEALTH_REASON_ARTIFACT_UNREADABLE = "artifact_unreadable"
HEALTH_REASON_INVALID_GGUF_HEADER = "invalid_gguf_header"
HEALTH_REASON_UNSUPPORTED_GGUF_VERSION = "unsupported_gguf_version"
HEALTH_REASON_ARTIFACT_NO_TENSORS = "artifact_no_tensors"
HEALTH_REASON_ARTIFACT_METADATA_UNBOUNDED = "artifact_metadata_unbounded"
HEALTH_REASON_ARTIFACT_STRUCTURE_TRUNCATED = "artifact_structure_truncated"
HEALTH_REASON_ARTIFACT_SHA256_MISMATCH = "artifact_sha256_mismatch"
HEALTH_REASON_ARTIFACT_SHA256_EXPECTED_INVALID = "artifact_sha256_expected_invalid"
HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID = "artifact_sha256_manifest_invalid"
HEALTH_REASON_ARTIFACT_MANIFEST_METADATA_MISMATCH = "artifact_manifest_metadata_mismatch"

# A GGUF file starts with the ASCII magic ``GGUF`` followed by a uint32
# little-endian format version. ``GGUF_MIN_HEADER_BYTES`` is the shortest prefix
# carrying both; versions 1-3 are what llama.cpp writes today.
GGUF_MAGIC = b"GGUF"
GGUF_MIN_HEADER_BYTES = 8
GGUF_HEADER_PROBE_BYTES = 8
GGUF_SUPPORTED_VERSIONS = frozenset({1, 2, 3})

# A GGUF v2/v3 header continues with a uint64 tensor count and a uint64
# metadata-KV count, so 24 bytes is the shortest prefix that can be checked
# without parsing metadata or reading a tensor payload.
GGUF_STRUCTURE_HEADER_BYTES = 24
GGUF_STRUCTURE_PROBE_BYTES = 24
GGUF_MAX_TENSORS = 500_000
GGUF_MAX_METADATA_FIELDS = 50_000
# Conservative floor for one tensor descriptor (name length + one dimension +
# storage type + data offset). Only used to detect gross truncation.
GGUF_MIN_TENSOR_DESCRIPTOR_BYTES = 24
# Conservative floor for one metadata KV pair: key length (8) + value type
# (4) + the smallest value payload (a one-byte BOOL). Strings and arrays are
# larger, so this is a true lower bound. Adding it to the descriptor floor
# lets truncation inside the metadata table be caught, which a tensor-only
# floor cannot see.
GGUF_MIN_METADATA_FIELD_BYTES = 13
GGUF_BODY_FLOOR_CONTRACT = "niblit.gguf-body-floor/1"
GGUF_SHA256_CHUNK_BYTES = 8 * 1024 * 1024
GGUF_INTEGRITY_MANIFEST_ENV = "NIBLIT_MO_GGUF_SHA256_MANIFEST"


def compute_gguf_minimum_body_bytes(tensor_count: int, metadata_field_count: int) -> int:
    """Documented minimum byte length of a structurally valid GGUF v2/v3 file.

    ``24 + tensor_count * 24 + metadata_field_count * 13``: the header, one
    descriptor per tensor, and the smallest possible KV pair per metadata field
    (key length 8 + value type 4 + a one-byte BOOL). Strings and arrays are
    larger, so the metadata term is a true lower bound and cannot reject a
    well-formed file. This is a truncation floor only: it says nothing about
    layout correctness, and :func:`inspect_gguf_metadata` stays authoritative.

    Negative or non-integer counts are refused rather than coerced, because a
    coerced count would silently shrink the floor the caller relies on.
    """
    for name, value in (
        ("tensor_count", tensor_count),
        ("metadata_field_count", metadata_field_count),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{name} must be an integer")
        if value < 0:
            raise ValueError(f"{name} must be non-negative")
    return (
        GGUF_STRUCTURE_HEADER_BYTES
        + tensor_count * GGUF_MIN_TENSOR_DESCRIPTOR_BYTES
        + metadata_field_count * GGUF_MIN_METADATA_FIELD_BYTES
    )

_BLOCKING_HEALTH_STATES = frozenset({HEALTH_UNHEALTHY})

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_DEFAULT_GGUF_INTEGRITY_MANIFEST = os.path.join(_REPO_ROOT, "config", "gguf_artifact_integrity.json")

_NATIVE_CONFIG_ENV = "NIBLIT_NATIVE_LLM_CONFIG"
_DEFAULT_NATIVE_CONFIG = os.path.join(_REPO_ROOT, "config", "native_llm_architecture.json")

# Explicit artifact locations win; directories are only scanned one level deep
# and only for the family hint, so probing never walks an arbitrary tree.
_LOCAL_ARTIFACT_ENV: Dict[str, tuple] = {
    "qwen": ("NIBLIT_GGUF_MODEL_PATH", "NIBLIT_LOCAL_MODEL", "NIBLIT_NATIVE_LOCAL_MODEL"),
    "llama3": ("NIBLIT_LLAMA_MODEL_PATH", "NIBLIT_NATIVE_LOCAL_MODEL"),
}
_LOCAL_DIR_ENV: Dict[str, tuple] = {
    "qwen": ("NIBLIT_MODEL_DIRS", "NIBLIT_GGUF_DIRS"),
    "llama3": ("NIBLIT_LLAMA_MODEL_DIRS", "NIBLIT_MODEL_DIRS"),
}
_LOCAL_NAME_HINTS: Dict[str, tuple] = {
    "qwen": ("qwen",),
    "llama3": ("llama",),
}


def _split_path_list(value: str) -> List[str]:
    parts: List[str] = []
    for chunk in value.split(os.pathsep):
        for piece in chunk.split(";"):
            piece = piece.strip()
            if piece:
                parts.append(piece)
    return parts


def _resolve_path(raw: str) -> str:
    path = os.path.expanduser(raw.strip())
    if not os.path.isabs(path):
        path = os.path.join(_REPO_ROOT, path)
    return os.path.normpath(path)


def native_config_path() -> str:
    """Authoritative config path for the standalone native LLM."""
    raw = os.getenv(_NATIVE_CONFIG_ENV, "").strip()
    return _resolve_path(raw) if raw else _DEFAULT_NATIVE_CONFIG


@dataclass(frozen=True)
class HealthReport:
    """Immutable verdict for one routing candidate."""

    model_id: str
    state: str
    reason: str = ""
    checked_at: float = 0.0
    latency_ms: float = 0.0
    cached: bool = False
    # Set when the active policy (``block_degraded_remote``) promotes an
    # advisory ``degraded`` verdict to a blocking one for a remote candidate.
    policy_blocked: bool = False

    @property
    def blocks_selection(self) -> bool:
        return self.policy_blocked or self.state in _BLOCKING_HEALTH_STATES

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "state": self.state,
            "reason": self.reason,
            "checked_at": round(self.checked_at, 6),
            "latency_ms": round(self.latency_ms, 3),
            "cached": self.cached,
            "policy_blocked": self.policy_blocked,
            "blocks_selection": self.blocks_selection,
        }


def verify_gguf_magic_enabled() -> bool:
    """Read the GGUF header-verification flag at call time (env-overridable)."""
    raw = os.getenv("NIBLIT_MO_VERIFY_GGUF_MAGIC", "").strip()
    if not raw:
        return _VERIFY_GGUF_MAGIC
    return raw not in ("0", "false")


def verify_gguf_structure_enabled() -> bool:
    """Read the structural-verification flag at call time (env-overridable)."""
    raw = os.getenv("NIBLIT_MO_VERIFY_GGUF_STRUCTURE", "").strip()
    if not raw:
        return _VERIFY_GGUF_STRUCTURE
    return raw not in ("0", "false")


def reject_truncated_body_enabled() -> bool:
    """Read the body-truncation flag at call time (env-overridable)."""
    raw = os.getenv("NIBLIT_MO_REJECT_TRUNCATED_BODY", "").strip()
    if not raw:
        return _REJECT_TRUNCATED_BODY
    return raw not in ("0", "false")


def gguf_header_state(path: str) -> tuple:
    """Validate a GGUF magic/version header without reading tensor payloads.

    Returns ``(HEALTH_HEALTHY, "gguf_v<N>")`` for a plausible artifact and an
    explicit ``unhealthy`` verdict with a stable reason otherwise. At most
    ``GGUF_HEADER_PROBE_BYTES`` bytes are read, and a malformed header is never
    guessed at or repaired.
    """
    try:
        size = int(os.path.getsize(path))
    except OSError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MISSING
    if not os.path.isfile(path):
        # A directory or device is not a model artifact; report that honestly
        # instead of calling it truncated.
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_UNREADABLE
    if size < GGUF_MIN_HEADER_BYTES:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_TRUNCATED
    try:
        with open(path, "rb") as handle:
            header = handle.read(GGUF_HEADER_PROBE_BYTES)
    except OSError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_UNREADABLE
    if len(header) < GGUF_MIN_HEADER_BYTES:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_TRUNCATED
    if header[:4] != GGUF_MAGIC:
        return HEALTH_UNHEALTHY, HEALTH_REASON_INVALID_GGUF_HEADER
    version = int.from_bytes(header[4:8], "little")
    if version not in GGUF_SUPPORTED_VERSIONS:
        return HEALTH_UNHEALTHY, HEALTH_REASON_UNSUPPORTED_GGUF_VERSION
    return HEALTH_HEALTHY, f"gguf_v{version}"


def gguf_structure_state(path: str, reject_truncated_body: Optional[bool] = None) -> tuple:
    """Check GGUF magic, version, tensor/KV counts and optionally body size.

    This is the opt-in escalation above :func:`gguf_header_state`: it reads one
    bounded 24-byte header and never seeks into metadata or tensor payloads, so
    a multi-gigabyte artifact costs the same as a tiny one. Counts are range
    checked rather than parsed, which is enough to catch a renamed file, a
    truncated download and an implausible header without duplicating the
    upstream GGUF reader.

    Body truncation (``reject_truncated_body``) is judged against the documented
    floor

    ``GGUF_STRUCTURE_HEADER_BYTES
      + tensor_count * GGUF_MIN_TENSOR_DESCRIPTOR_BYTES
      + field_count * GGUF_MIN_METADATA_FIELD_BYTES``

    which no structurally valid GGUF v2/v3 file can be shorter than, because
    the metadata table precedes the tensor descriptors and every entry needs at
    least that many bytes. It is a truncation floor only: it never claims the
    layout is correct, and :func:`inspect_gguf_metadata` remains the
    authoritative parser.
    """
    try:
        size = int(os.path.getsize(path))
    except OSError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MISSING
    if not os.path.isfile(path):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_UNREADABLE
    if size < GGUF_STRUCTURE_HEADER_BYTES:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_TRUNCATED
    try:
        with open(path, "rb") as handle:
            header = handle.read(GGUF_STRUCTURE_PROBE_BYTES)
    except OSError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_UNREADABLE
    if len(header) < GGUF_STRUCTURE_HEADER_BYTES:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_TRUNCATED
    if header[:4] != GGUF_MAGIC:
        return HEALTH_UNHEALTHY, HEALTH_REASON_INVALID_GGUF_HEADER
    version = int.from_bytes(header[4:8], "little")
    if version not in GGUF_SUPPORTED_VERSIONS:
        return HEALTH_UNHEALTHY, HEALTH_REASON_UNSUPPORTED_GGUF_VERSION
    tensor_count = int.from_bytes(header[8:16], "little")
    field_count = int.from_bytes(header[16:24], "little")
    if tensor_count == 0:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_NO_TENSORS
    if tensor_count > GGUF_MAX_TENSORS or field_count > GGUF_MAX_METADATA_FIELDS:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_METADATA_UNBOUNDED
    if reject_truncated_body is None:
        reject_truncated_body = reject_truncated_body_enabled()
    if reject_truncated_body:
        floor = compute_gguf_minimum_body_bytes(tensor_count, field_count)
        if size < floor:
            return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_STRUCTURE_TRUNCATED
    return HEALTH_HEALTHY, f"gguf_v{version}"


def probe_gguf_structure(path: str) -> Dict[str, Any]:
    """Return bounded GGUF header/count/body-floor evidence without loading tensors."""
    state, reason = gguf_structure_state(path, reject_truncated_body=True)
    report: Dict[str, Any] = {
        "path": os.path.abspath(path),
        "state": state,
        "reason": reason,
        "size_bytes": None,
        "gguf_version": None,
        "tensor_count": None,
        "metadata_field_count": None,
        "minimum_body_bytes": None,
        "meets_floor": False,
    }
    if state != HEALTH_HEALTHY:
        return report
    try:
        size = int(os.path.getsize(path))
        with open(path, "rb") as handle:
            header = handle.read(GGUF_STRUCTURE_HEADER_BYTES)
    except OSError:
        report.update(state=HEALTH_UNHEALTHY, reason=HEALTH_REASON_ARTIFACT_UNREADABLE)
        return report
    version = int.from_bytes(header[4:8], "little")
    tensors = int.from_bytes(header[8:16], "little")
    fields = int.from_bytes(header[16:24], "little")
    floor = compute_gguf_minimum_body_bytes(tensors, fields)
    report.update(
        size_bytes=size,
        gguf_version=version,
        tensor_count=tensors,
        metadata_field_count=fields,
        minimum_body_bytes=floor,
        meets_floor=size >= floor,
    )
    return report


def gguf_sha256_state(path: str, expected_sha256: str) -> tuple:
    """Stream and compare a GGUF artifact against a pinned SHA-256 digest."""
    if (
        not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
        or any(char not in "0123456789abcdefABCDEF" for char in expected_sha256)
    ):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_EXPECTED_INVALID
    if not os.path.isfile(path):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MISSING
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while True:
                chunk = handle.read(GGUF_SHA256_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
    except OSError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_UNREADABLE
    if digest.hexdigest().lower() != expected_sha256.lower():
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_MISMATCH
    return HEALTH_HEALTHY, "sha256_verified"


def _normalise_artifact_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(os.path.expanduser(os.path.expandvars(path))))


def verify_gguf_preload(path: str) -> tuple:
    """Fail closed on invalid structure and verify a digest when the artifact is pinned.

    The manifest is intentionally exact-path keyed. Unpinned GGUFs still have
    the full 24-byte header/count/body-floor validation, but report that a
    digest pin was not configured rather than pretending SHA-256 was checked.
    """
    probe = probe_gguf_structure(path)
    if probe["state"] != HEALTH_HEALTHY:
        return HEALTH_UNHEALTHY, str(probe["reason"])

    configured_manifest = os.getenv(GGUF_INTEGRITY_MANIFEST_ENV, "").strip()
    manifest_path = configured_manifest or _DEFAULT_GGUF_INTEGRITY_MANIFEST
    if not os.path.isfile(manifest_path):
        if configured_manifest:
            return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID
        return HEALTH_HEALTHY, "gguf_structure_verified_unpinned"

    try:
        with open(manifest_path, "r", encoding="utf-8") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError, UnicodeError):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID
    if not isinstance(manifest, dict) or manifest.get("schema") != "niblit.gguf-integrity/1":
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID
    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID

    target = _normalise_artifact_path(path)
    matches = [
        entry for entry_path, entry in artifacts.items()
        if isinstance(entry_path, str) and _normalise_artifact_path(entry_path) == target
    ]
    if not matches:
        return HEALTH_HEALTHY, "gguf_structure_verified_unpinned"
    if len(matches) != 1 or not isinstance(matches[0], dict):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_SHA256_MANIFEST_INVALID

    expected = matches[0]
    actual_metadata = {
        "size_bytes": probe["size_bytes"],
        "gguf_version": probe["gguf_version"],
        "tensor_count": probe["tensor_count"],
        "metadata_field_count": probe["metadata_field_count"],
    }
    for key, actual in actual_metadata.items():
        if key in expected and expected[key] != actual:
            return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MANIFEST_METADATA_MISMATCH
    state, reason = gguf_sha256_state(path, expected.get("sha256"))
    if state != HEALTH_HEALTHY:
        return state, reason
    return HEALTH_HEALTHY, "gguf_structure_sha256_verified"


def _artifact_state(path: str) -> tuple:
    """Existence plus optional header/structure verification for one artifact."""
    if not verify_gguf_magic_enabled() or not path.lower().endswith(".gguf"):
        return HEALTH_HEALTHY, "artifact_present"
    if verify_gguf_structure_enabled():
        return gguf_structure_state(path)
    return gguf_header_state(path)


def _probe_local_artifact(model_id: str) -> tuple:
    """Existence check of the configured local artifact.

    Only a bounded header is opened, and only when verification is enabled:
    routing never reads a tensor payload. A model with no configured artifact
    reports ``unknown`` rather than ``unhealthy`` so the pre-existing
    flag-driven behaviour is preserved.
    """
    for env_name in _LOCAL_ARTIFACT_ENV.get(model_id, ()):
        raw = os.getenv(env_name, "").strip()
        if raw:
            candidate = _resolve_path(raw)
            if os.path.isfile(candidate):
                return _artifact_state(candidate)
            return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MISSING

    hints = _LOCAL_NAME_HINTS.get(model_id, ())
    for env_name in _LOCAL_DIR_ENV.get(model_id, ()):
        for raw_dir in _split_path_list(os.getenv(env_name, "")):
            directory = _resolve_path(raw_dir)
            if not os.path.isdir(directory):
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        name = entry.name.lower()
                        if name.endswith(".gguf") and all(hint in name for hint in hints):
                            return _artifact_state(entry.path)
            except OSError:
                return HEALTH_UNHEALTHY, HEALTH_REASON_ENDPOINT_UNREACHABLE
            return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MISSING

    return HEALTH_UNKNOWN, HEALTH_REASON_NOT_CONFIGURED


def _probe_cloud_endpoint(timeout: float) -> tuple:
    """Probe an OpenAI/Ollama-compatible endpoint's model catalogue.

    Reads at most 64 KiB and never raises: transport failures become an
    explicit ``unhealthy`` verdict with a normalised reason.
    """
    url = (_CLOUD_URL or "").strip()
    if not url:
        return HEALTH_UNHEALTHY, HEALTH_REASON_PROVIDER_DISABLED
    probe_url = url.rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(probe_url, timeout=timeout) as response:
            raw = response.read(65536)
    except urllib.error.HTTPError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ENDPOINT_UNREACHABLE
    except urllib.error.URLError as exc:
        if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)):
            return HEALTH_UNHEALTHY, HEALTH_REASON_ENDPOINT_TIMEOUT
        return HEALTH_UNHEALTHY, HEALTH_REASON_ENDPOINT_UNREACHABLE
    except (TimeoutError, socket.timeout):
        return HEALTH_UNHEALTHY, HEALTH_REASON_ENDPOINT_TIMEOUT
    except OSError:
        return HEALTH_UNHEALTHY, HEALTH_REASON_ENDPOINT_UNREACHABLE

    try:
        payload = json.loads(raw.decode("utf-8", "replace"))
    except ValueError:
        return HEALTH_DEGRADED, "endpoint_unrecognised_payload"
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        return HEALTH_DEGRADED, "endpoint_unrecognised_payload"
    if not models:
        # Reachable daemon with an empty catalogue: degraded, not unhealthy.
        # The endpoint still cannot serve a request today, so escalate past it.
        return HEALTH_DEGRADED, "no_models_served"
    return HEALTH_HEALTHY, f"{len(models)}_models_served"


def _probe_gpt_provider() -> tuple:
    """Credential presence only.

    An authenticated round-trip would spend the operator's credits on every
    routing decision, so the probe deliberately performs no network I/O.
    """
    if _GPT_AVAILABLE:
        return HEALTH_HEALTHY, "provider_configured"
    return HEALTH_UNHEALTHY, HEALTH_REASON_PROVIDER_DISABLED


def _probe_native_config() -> tuple:
    path = native_config_path()
    if os.path.isfile(path):
        return HEALTH_HEALTHY, "config_present"
    return HEALTH_UNHEALTHY, HEALTH_REASON_ARTIFACT_MISSING


_DEFAULT_PROBES: Dict[str, Callable[[float], tuple]] = {
    "qwen": lambda _timeout: _probe_local_artifact("qwen"),
    "llama3": lambda _timeout: _probe_local_artifact("llama3"),
    "cloud": _probe_cloud_endpoint,
    "gpt": lambda _timeout: _probe_gpt_provider(),
    "tft": lambda _timeout: (HEALTH_HEALTHY, "deterministic_ewma_adapter"),
    "native": lambda _timeout: _probe_native_config(),
}


class HealthProbe:
    """Bounded, TTL-cached, fail-closed health verdicts for routing.

    ``check()`` never raises: an exception inside a probe becomes
    ``unhealthy`` with a ``health_probe_error:<Type>`` reason, which removes
    only that candidate. A disabled probe returns ``unknown`` and allows the
    candidate, preserving the original flag-driven selection behaviour.
    """

    def __init__(
        self,
        *,
        enabled: Optional[bool] = None,
        ttl_seconds: Optional[float] = None,
        timeout_seconds: Optional[float] = None,
        clock: Optional[Callable[[], float]] = None,
        probes: Optional[Dict[str, Callable[[float], tuple]]] = None,
        block_degraded_remote: Optional[bool] = None,
        remote_model_ids: Optional[Iterable[str]] = None,
    ) -> None:
        self.enabled = _HEALTH_PROBE_ENABLED if enabled is None else bool(enabled)
        self.ttl_seconds = _HEALTH_TTL_SECONDS if ttl_seconds is None else max(0.0, float(ttl_seconds))
        self.timeout_seconds = (
            _HEALTH_TIMEOUT_SECONDS if timeout_seconds is None else max(0.05, float(timeout_seconds))
        )
        self._clock = clock or time.monotonic
        self._probes: Dict[str, Callable[[float], tuple]] = (
            dict(probes) if probes is not None else dict(_DEFAULT_PROBES)
        )
        self.block_degraded_remote = (
            _BLOCK_DEGRADED_REMOTE
            if block_degraded_remote is None
            else bool(block_degraded_remote)
        )
        self.remote_model_ids = (
            frozenset(_REMOTE_MODEL_IDS)
            if remote_model_ids is None
            else frozenset(str(model_id) for model_id in remote_model_ids)
        )
        self._cache: Dict[str, HealthReport] = {}
        self._lock = threading.Lock()

    def invalidate(self, model_id: Optional[str] = None) -> None:
        with self._lock:
            if model_id is None:
                self._cache.clear()
            else:
                self._cache.pop(model_id, None)

    def check(
        self,
        model_id: str,
        probe_fn: Optional[Callable[[float], tuple]] = None,
    ) -> HealthReport:
        if not self.enabled:
            return HealthReport(
                model_id=model_id,
                state=HEALTH_UNKNOWN,
                reason=HEALTH_REASON_PROBE_DISABLED,
                checked_at=self._clock(),
            )

        now = self._clock()
        with self._lock:
            cached = self._cache.get(model_id)
        if cached is not None and (now - cached.checked_at) <= self.ttl_seconds:
            return replace(cached, cached=True)

        started = self._clock()
        try:
            probe = probe_fn or self._probes.get(model_id)
            if probe is None:
                state, reason = HEALTH_UNKNOWN, "no_probe_registered"
            else:
                state, reason = probe(self.timeout_seconds)
                state = str(state)
                reason = str(reason)
        except Exception as exc:  # fail closed, never propagate
            state, reason = HEALTH_UNHEALTHY, f"health_probe_error:{type(exc).__name__}"

        policy_blocked = (
            self.block_degraded_remote
            and state == HEALTH_DEGRADED
            and model_id in self.remote_model_ids
        )
        report = HealthReport(
            model_id=model_id,
            state=state,
            reason=reason,
            checked_at=self._clock(),
            latency_ms=max(0.0, (self._clock() - started) * 1000.0),
            policy_blocked=policy_blocked,
        )
        with self._lock:
            self._cache[model_id] = report
        return report

    def allows(self, model_id: str, probe_fn: Optional[Callable[[float], tuple]] = None) -> bool:
        return not self.check(model_id, probe_fn).blocks_selection

    def snapshot(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            return {model_id: report.to_dict() for model_id, report in self._cache.items()}


_health_probe: Optional[HealthProbe] = None
_health_probe_lock = threading.Lock()


def get_health_probe() -> HealthProbe:
    """Return the process-level :class:`HealthProbe` singleton."""
    global _health_probe
    with _health_probe_lock:
        if _health_probe is None:
            _health_probe = HealthProbe()
    return _health_probe


# ── ModelSelection ────────────────────────────────────────────────────────────

@dataclass
class ModelSelection:
    """The orchestrator's model recommendation for a task."""
    model_id: str
    display_name: str
    reason: str
    fallback: str
    is_local: bool
    max_tokens: int
    # Routing diagnostics. Excluded from ``to_dict()`` so the documented wire
    # shape stays stable, and from equality so determinism assertions compare
    # only the routing decision itself.
    health: Dict[str, Any] = field(default_factory=dict, compare=False, repr=False)
    skipped: List[str] = field(default_factory=list, compare=False, repr=False)

    def diagnostics(self) -> Dict[str, Any]:
        """Explain *why* this model was chosen, including skipped candidates."""
        return {"health": dict(self.health), "skipped": list(self.skipped)}

    def to_dict(self) -> Dict:
        return {
            "model_id": self.model_id,
            "display_name": self.display_name,
            "reason": self.reason,
            "fallback": self.fallback,
            "is_local": self.is_local,
            "max_tokens": self.max_tokens,
        }


# ── ModelOrchestrator ─────────────────────────────────────────────────────────

class ModelOrchestrator:
    """Selects the optimal model for a task based on constraints.

    Thread-safe singleton.  Falls back to ``"qwen"`` on any error.
    """

    def __init__(self, health_probe: Optional[HealthProbe] = None) -> None:
        self._lock = threading.Lock()
        self._selection_count: int = 0
        self._model_usage: Dict[str, int] = {}
        self._health: HealthProbe = health_probe if health_probe is not None else get_health_probe()
        self._last_health: Dict[str, HealthReport] = {}
        log.debug("[ModelOrchestrator] initialised (llama=%s gpt=%s cloud=%s native=%s)",
                  _LLAMA_ENABLED, _GPT_AVAILABLE, bool(_CLOUD_URL), _NATIVE_ENABLED)

    # ── Public API ────────────────────────────────────────────────────────────

    def select(self, task: Optional[Dict[str, Any]] = None) -> ModelSelection:
        """Select the best model for *task*.

        Args:
            task: Dict with optional keys:
                  ``complexity``        (float 0.0–1.0, default 0.5)
                  ``requires_forecast`` (bool, default False)
                  ``safety_level``      (str "low"|"medium"|"high", default "low")
                  ``intent``            (str, default "conversational")

        Returns:
            :class:`ModelSelection` — always valid.
        """
        if not _ENABLED:
            return self._qwen_selection("orchestrator disabled")
        try:
            return self._select_inner(dict(task or {}))
        except Exception as exc:
            log.warning("[ModelOrchestrator] select error: %s", exc)
            return self._qwen_selection(f"error: {exc}")

    def _select_inner(self, task: Dict) -> ModelSelection:
        complexity    = float(task.get("complexity", 0.5))
        req_forecast  = bool(task.get("requires_forecast", False))
        safety_level  = str(task.get("safety_level", "low"))
        intent        = str(task.get("intent", "conversational"))
        skipped: List[str] = []

        # Forecasting intent always uses TFT
        if req_forecast or intent in ("forecasting", "trading"):
            return self._make_selection("tft", reason="forecasting task", fallback="qwen")

        if _NATIVE_ENABLED and intent in _NATIVE_INTENTS:
            if self._health_allows("native", skipped):
                return self._make_selection(
                    "native",
                    reason=f"native parameter intent ({intent})",
                    fallback="qwen",
                )

        if _LLAMA_ENABLED and intent in _LLAMA_PRIORITY_INTENTS:
            if self._health_allows("llama3", skipped):
                return self._make_selection(
                    "llama3",
                    reason=f"llama-priority intent ({intent})",
                    fallback="qwen",
                    skipped=skipped,
                )

        # Get resource constraints
        rec = self._get_resource_rec()

        # High safety → stay local
        force_local = safety_level == "high"

        # Cascade through models by complexity
        if complexity <= 0.5 or rec.prefer_qwen:
            return self._qwen_selection(
                "low complexity" if not rec.prefer_qwen else rec.reason,
                skipped=skipped,
            )

        if complexity <= 0.75 and _LLAMA_ENABLED and not rec.prefer_qwen:
            if self._health_allows("llama3", skipped):
                return self._make_selection("llama3", reason=f"medium complexity ({complexity:.2f})", fallback="qwen", skipped=skipped)

        if not force_local and _CLOUD_URL and not rec.prefer_qwen:
            if self._health_allows("cloud", skipped):
                return self._make_selection("cloud", reason=f"high complexity ({complexity:.2f}), cloud available", fallback="llama3" if _LLAMA_ENABLED else "qwen", skipped=skipped)

        if not force_local and _GPT_AVAILABLE and not rec.prefer_qwen:
            if self._health_allows("gpt", skipped):
                return self._make_selection("gpt", reason=f"high complexity ({complexity:.2f}), GPT available", fallback="qwen", skipped=skipped)

        return self._qwen_selection(f"fallback to local (complexity={complexity:.2f})", skipped=skipped)

    def select_for_guff_role(
        self,
        role: str,
        task: Optional[Dict[str, Any]] = None,
    ) -> ModelSelection:
        """Select the best model for a GUFF specialist role.

        Maps ``developer``, ``reasoner``, ``analyst``, ``planner``, ``vision``,
        ``reviewer``, and ``council`` onto the orchestrator's verified roster.
        """
        role_key = str(role or "developer").strip().lower()
        # guff_registry owns the declarative role table; routing keeps no second
        # copy that could drift. If the registry cannot be imported, routing
        # degrades to a neutral default instead of inventing role numbers.
        try:
            from modules.guff_registry import role_defaults as _guff_role_defaults

            role_defaults: Dict[str, Dict[str, Any]] = _guff_role_defaults()
        except Exception:
            log.warning("[ModelOrchestrator] guff_registry unavailable; using neutral role defaults")
            role_defaults = {}
        if str(role_defaults.get("vision", {}).get("preferred")) == "cloud" and not _CLOUD_URL:
            role_defaults["vision"]["preferred"] = "qwen"
        merged_task = dict(
            role_defaults.get(role_key)
            or role_defaults.get("developer")
            or {"complexity": 0.5, "intent": role_key, "preferred": "qwen"}
        )
        if str(merged_task.get("preferred")) == "llama3" and not _LLAMA_ENABLED:
            merged_task["preferred"] = "qwen"
        if task:
            merged_task.update(task)
        preferred = str(merged_task.get("preferred", "qwen"))
        skipped: List[str] = []
        if preferred != "qwen" and self._health_allows(preferred, skipped):
            return self._make_selection(
                preferred,
                reason=f"guff role={role_key} -> {preferred}",
                fallback="qwen",
                skipped=skipped,
            )
        return self.select(task=merged_task)

    def _make_selection(
        self,
        model_id: str,
        reason: str,
        fallback: str = "qwen",
        skipped: Optional[List[str]] = None,
    ) -> ModelSelection:
        desc = next((m for m in _MODELS if m.model_id == model_id), _MODELS[0])
        report = self._health.check(model_id) if _ENABLED else None
        if report is not None:
            with self._lock:
                self._last_health[model_id] = report
        with self._lock:
            self._selection_count += 1
            self._model_usage[model_id] = self._model_usage.get(model_id, 0) + 1
        log.debug("[ModelOrchestrator] selected %s: %s", model_id, reason)
        return ModelSelection(
            model_id=model_id,
            display_name=desc.display_name,
            reason=reason,
            fallback=fallback,
            is_local=desc.is_local,
            max_tokens=desc.max_tokens,
            health=report.to_dict() if report is not None else {},
            skipped=list(skipped or []),
        )

    def _health_allows(self, model_id: str, skipped: List[str]) -> bool:
        """Return False only for an explicit ``unhealthy`` verdict.

        The reason is appended to *skipped* so a caller can explain the
        degraded route without re-probing.
        """
        report = self._health.check(model_id)
        with self._lock:
            self._last_health[model_id] = report
        if not report.blocks_selection:
            return True
        skipped.append(f"{model_id}:{report.reason}")
        return False

    def _qwen_selection(self, reason: str, skipped: Optional[List[str]] = None) -> ModelSelection:
        return self._make_selection("qwen", reason=reason, fallback="qwen", skipped=skipped)

    def _get_resource_rec(self):
        """Fetch resource recommendation (best-effort)."""
        try:
            from modules.runtime_resource_manager import get_resource_manager
            return get_resource_manager().recommend()
        except Exception:
            # Safe default: no constraints
            from dataclasses import dataclass as _dc
            @_dc
            class _FakeRec:
                prefer_qwen = False
                reason = "resource manager unavailable"
            return _FakeRec()

    def status(self) -> Dict:
        with self._lock:
            return {
                "enabled": _ENABLED,
                "selection_count": self._selection_count,
                "model_usage": dict(self._model_usage),
                "available_models": {
                    "qwen": True,
                    "llama3": _LLAMA_ENABLED,
                    "gpt": _GPT_AVAILABLE,
                    "cloud": bool(_CLOUD_URL),
                    "tft": True,
                    "native": _NATIVE_ENABLED,
                },
                "health": {model_id: report.to_dict() for model_id, report in self._last_health.items()},
                "health_policy": {
                    "probe_enabled": self._health.enabled,
                    "ttl_seconds": self._health.ttl_seconds,
                    "timeout_seconds": self._health.timeout_seconds,
                    "verify_gguf_magic": verify_gguf_magic_enabled(),
                    "verify_gguf_structure": verify_gguf_structure_enabled(),
                    "reject_truncated_body": reject_truncated_body_enabled(),
                    "gguf_structure_header_bytes": GGUF_STRUCTURE_PROBE_BYTES,
                    "gguf_body_floor_per_tensor_bytes": GGUF_MIN_TENSOR_DESCRIPTOR_BYTES,
                    "gguf_body_floor_per_metadata_field_bytes": GGUF_MIN_METADATA_FIELD_BYTES,
                    "gguf_body_floor_header_bytes": GGUF_STRUCTURE_HEADER_BYTES,
                    "gguf_body_floor_contract": GGUF_BODY_FLOOR_CONTRACT,
                    "block_degraded_remote": self._health.block_degraded_remote,
                },
            }


# ── Singleton ─────────────────────────────────────────────────────────────────
_orch: Optional[ModelOrchestrator] = None
_orch_lock = threading.Lock()


def get_model_orchestrator() -> ModelOrchestrator:
    """Return the module-level :class:`ModelOrchestrator` singleton."""
    global _orch
    with _orch_lock:
        if _orch is None:
            _orch = ModelOrchestrator()
    return _orch


if __name__ == "__main__":
    print('Running model_orchestrator.py')
