"""modules/guff_registry.py — declared role requirements + verified model identity.

Core routes GUFF roles to abstract roster ids (``qwen``, ``llama3``, ``cloud``)
while the Cloud runtime owns canonical GGUF identity. This module keeps the
declared role table in one place and maps roster ids to canonical ids only
when the Cloud identity endpoint was actually consulted:

* with no fetcher, or a failed one, ``canonical_id`` is ``None`` and
  ``verification`` is ``unknown`` — the static alias table is a lookup key,
  not evidence;
* a canonical id is reported only when ``identity_source`` is
  ``cloud:/v1/runtime/models``; ``installed`` is a fact about that response;
* nothing is loaded, downloaded, enabled or routed here.

Contract: ``niblit.model-capability/1``.
"""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Callable, Dict, Iterable, Mapping, Optional

CONTRACT = "niblit.model-capability/1"

# Core roster id -> canonical Cloud runtime id. ``None`` means the Core entry
# has no local GGUF identity of its own (remote provider or non-LLM adapter).
CANONICAL_ALIASES: Dict[str, Optional[str]] = {
    "llama3": "llama3.2-1b",
    "qwen": "qwen2.5-0.5b",
    "cloud": None,
    "gpt": None,
    "tft": None,
    "native": "niblit-native",
}

# Role requirements are declarative: they say what a role needs, not which
# model is installed. ``preferred`` is the Core roster id the orchestrator has
# always used, preserved byte-for-byte so routing behaviour does not change.
ROLE_REQUIREMENTS: Dict[str, Dict[str, Any]] = {
    "developer": {"complexity": 0.72, "intent": "coding", "preferred": "qwen",
                  "requires": ["coding", "tools"]},
    "planner": {"complexity": 0.55, "intent": "planning", "preferred": "qwen",
                "requires": ["structured_output"]},
    "analyst": {"complexity": 0.68, "intent": "analysis", "preferred": "llama3",
                "requires": ["reasoning"]},
    "reasoner": {"complexity": 0.75, "intent": "reasoning", "preferred": "llama3",
                 "requires": ["reasoning"]},
    "reviewer": {"complexity": 0.75, "intent": "code_review", "preferred": "llama3",
                 "requires": ["coding", "reasoning"]},
    "vision": {"complexity": 0.70, "intent": "vision", "preferred": "cloud",
               "requires": ["vision"]},
    "council": {"complexity": 0.75, "intent": "council", "preferred": "llama3",
                "requires": ["reasoning", "structured_output"]},
}


def role_defaults() -> Dict[str, Dict[str, Any]]:
    """Role routing defaults in the shape ``select_for_guff_role`` consumes."""
    return {
        role: {"complexity": spec["complexity"], "intent": spec["intent"],
               "preferred": spec["preferred"]}
        for role, spec in ROLE_REQUIREMENTS.items()
    }


def default_identity_fetcher(
    base_url: Optional[str] = None,
    timeout: float = 1.5,
) -> Optional[Callable[[], Iterable[Any]]]:
    """Fetcher over Cloud's local identity endpoint, or ``None`` when unset."""
    configured = (base_url or os.getenv("NIBLIT_GUFF_IDENTITY_URL") or "").strip()
    if not configured:
        return None
    target = configured.rstrip("/")
    if not target.endswith("/v1/runtime/models"):
        target = f"{target}/v1/runtime/models"

    def fetch() -> Iterable[Any]:
        with urllib.request.urlopen(target, timeout=timeout) as response:  # noqa: S310 - operator-configured URL
            payload = json.loads(response.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("identity payload must be an object")
        return payload.get("registered_models") or []

    return fetch


def _identity_ids(rows: Iterable[Any]) -> set[str]:
    ids: set[str] = set()
    for row in rows or ():
        if isinstance(row, Mapping):
            value = row.get("id") or row.get("model_id") or row.get("name")
        else:
            value = row
        text = str(value or "").strip()
        if text:
            ids.add(text)
    return ids


def _roster() -> list[Any]:
    try:
        from modules.model_orchestrator import _MODELS

        return list(_MODELS)
    except Exception:
        return []


def _field(entry: Any, name: str, default: Any = None) -> Any:
    if isinstance(entry, Mapping):
        return entry.get(name, default)
    return getattr(entry, name, default)


def build_registry(
    *,
    fetch_identity: Optional[Callable[[], Iterable[Any]]] = None,
) -> Dict[str, Any]:
    """Describe the roster, its verified identity and the role requirements."""
    problems: list[str] = []
    known: Optional[set[str]] = None
    identity_source = "static-aliases"
    if fetch_identity is not None:
        try:
            known = _identity_ids(fetch_identity())
            identity_source = "cloud:/v1/runtime/models"
        except Exception as exc:  # network, schema or timeout: never guessed
            identity_source = "cloud-unavailable"
            problems.append(f"identity fetch failed: {type(exc).__name__}")

    models: list[Dict[str, Any]] = []
    for entry in _roster():
        model_id = str(_field(entry, "model_id") or "").strip()
        if not model_id:
            continue
        declared = CANONICAL_ALIASES.get(model_id)
        if declared is None:
            installed: Optional[bool] = None
            verification = "unidentified"
        elif known is None:
            installed = None
            verification = "unknown"
        else:
            installed = declared in known
            verification = "verified" if installed else "unverified"
        models.append({
            "model_id": model_id,
            "display_name": str(_field(entry, "display_name") or model_id),
            "provider": "local" if bool(_field(entry, "is_local", False)) else "remote",
            "local": bool(_field(entry, "is_local", False)),
            "context_tokens": int(_field(entry, "max_tokens", 0) or 0),
            "ram_requirement_mb": float(_field(entry, "ram_requirement_mb", 0) or 0),
            # Never name a canonical id that no identity source supplied.
            "canonical_id": declared if known is not None else None,
            "installed": installed,
            "verification": verification,
        })

    by_id = {model["model_id"]: model for model in models}
    roles: Dict[str, Dict[str, Any]] = {}
    for role, spec in ROLE_REQUIREMENTS.items():
        preferred = str(spec.get("preferred") or "qwen")
        entry = by_id.get(preferred)
        roles[role] = {
            "role": role,
            "complexity": float(spec.get("complexity", 0.5)),
            "intent": str(spec.get("intent") or role),
            "preferred": preferred,
            "preferred_canonical_id": entry["canonical_id"] if entry else None,
            "requires": list(spec.get("requires") or []),
        }

    return {
        "contract": CONTRACT,
        "identity_source": identity_source,
        "verified": identity_source == "cloud:/v1/runtime/models",
        "models": models,
        "roles": roles,
        "problems": problems,
    }
