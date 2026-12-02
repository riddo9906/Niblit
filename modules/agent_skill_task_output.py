"""Structured, redacted task-result envelope for governed Niblit skills.

This module formats evidence; it does not grant authority, dispatch commands,
read broker positions, or approve trading activity.
"""
from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from typing import Any

_SCHEMA = "niblit.skill-task-output/1"
_SENSITIVE_KEY = re.compile(r"(?:secret|token|password|credential|authorization|api.?key|dsn)", re.I)
_LONG_IDENTIFIER = re.compile(r"(?<!\d)\d{8,}(?!\d)")
_MAX_FINDINGS = 100
_MAX_TEXT = 2000


def _safe_text(value: str, *, limit: int = _MAX_TEXT) -> str:
    clipped = value[:limit]
    return _LONG_IDENTIFIER.sub("[redacted-reference]", clipped)


def _safe_value(value: Any, depth: int = 0) -> Any:
    if depth > 8:
        return "[depth-limited]"
    if isinstance(value, Mapping):
        safe: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if _SENSITIVE_KEY.search(name):
                safe[name] = "[redacted]"
            else:
                safe[name] = _safe_value(item, depth + 1)
        return safe
    if isinstance(value, (list, tuple)):
        return [_safe_value(item, depth + 1) for item in value[:_MAX_FINDINGS]]
    if isinstance(value, str):
        return _safe_text(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None or isinstance(value, (bool, int)):
        return value
    return str(type(value).__name__)


def build_skill_task_output(
    task_id: str,
    skill_name: str,
    doctor_status: str = "UNKNOWN",
    gguf_valid: bool | None = None,
    cognition_summary: Mapping[str, Any] | None = None,
    findings: Sequence[str] = (),
    source_provenance: Sequence[str] = (),
) -> dict[str, Any]:
    """Build a stable task result with explicit authority and trading boundaries."""
    if not isinstance(task_id, str) or not task_id.strip():
        raise ValueError("task_id is required")
    if not isinstance(skill_name, str) or not skill_name.strip():
        raise ValueError("skill_name is required")
    status = str(doctor_status).upper()
    if status not in {"PASS", "WARN", "FAIL", "UNKNOWN"}:
        raise ValueError("doctor_status must be PASS, WARN, FAIL or UNKNOWN")
    if gguf_valid is not None and not isinstance(gguf_valid, bool):
        raise TypeError("gguf_valid must be bool or None")
    if not isinstance(findings, Sequence) or isinstance(findings, (str, bytes)):
        raise TypeError("findings must be a sequence of strings")
    if not isinstance(source_provenance, Sequence) or isinstance(source_provenance, (str, bytes)):
        raise TypeError("source_provenance must be a sequence of strings")
    if cognition_summary is not None and not isinstance(cognition_summary, Mapping):
        raise TypeError("cognition_summary must be a mapping")

    clean_findings = [
        _safe_text(item, limit=1000)
        for item in findings[:_MAX_FINDINGS]
        if isinstance(item, str) and item.strip()
    ]
    clean_sources = [
        _safe_text(item, limit=500)
        for item in source_provenance[:_MAX_FINDINGS]
        if isinstance(item, str) and item.strip()
    ]
    return {
        "schema": _SCHEMA,
        "task_id": _safe_text(task_id.strip(), limit=128),
        "skill_name": _safe_text(skill_name.strip(), limit=128),
        "doctor_status": status,
        "gguf_status": "not_checked" if gguf_valid is None else ("valid" if gguf_valid else "invalid"),
        "cognition": _safe_value(cognition_summary or {}),
        "findings": clean_findings,
        "source_provenance": clean_sources,
        "authority": "niblit-core",
        "trading": {
            "backend_default": "paper",
            "execution_authorized": False,
            "demo_live_approval_required": True,
            "broker_position_projection": "unavailable_protected_position_boundary",
        },
    }
