"""``modules/native_model_roster.py`` — load the roster into the Core registry.

``config/native_llm/models.yaml`` lists the models this machine is allowed to
serve, their role (``primary`` or ``expert``), their pinned sha256, the port
each llama-server listens on and its health path.

The roster is a seed, never an authority: :func:`sync_registry` verifies the
runtime binary and every model file hash, registers each model with its role,
creates a validated profile pointing at that model's own endpoint, and
activates the primary. The inference gateway then resolves bindings from
``NativeModelRegistry`` only, so a model that fails verification is not served.

Contract: ``niblit.native-model-roster/1``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

import yaml

CONTRACT = "niblit.native-model-roster/1"
_ROSTER_PATH = Path(__file__).resolve().parents[1] / "config" / "native_llm" / "models.yaml"


class RosterError(RuntimeError):
    """The roster is malformed, or a pinned artefact does not match it."""


def file_sha256(path: str | Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_roster(path: str | Path | None = None) -> dict[str, Any]:
    source = Path(path) if path else _ROSTER_PATH
    try:
        raw = yaml.safe_load(source.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RosterError(f"roster {source} is unreadable: {type(exc).__name__}") from exc
    except yaml.YAMLError as exc:
        raise RosterError(f"roster {source} is not valid YAML: {exc}") from exc
    if not isinstance(raw, Mapping) or raw.get("contract") != CONTRACT:
        raise RosterError(f"roster {source} does not declare contract {CONTRACT!r}")
    models = raw.get("models")
    if not isinstance(models, list) or not models:
        raise RosterError("roster has no models")
    seen: set[str] = set()
    for entry in models:
        if not isinstance(entry, Mapping):
            raise RosterError("each roster model must be a mapping")
        model_id = str(entry.get("id") or "").strip()
        if not model_id or model_id in seen:
            raise RosterError(f"roster model id {model_id!r} is missing or duplicated")
        seen.add(model_id)
        if entry.get("role") not in ("primary", "expert"):
            raise RosterError(f"{model_id}: role must be primary or expert")
        if len(str(entry.get("sha256") or "")) != 64:
            raise RosterError(f"{model_id}: sha256 must be 64 hex characters")
        if int(entry.get("ctx_size") or 0) <= 0:
            raise RosterError(f"{model_id}: ctx_size must be positive")
    return dict(raw)


def verify_runtime(roster: Mapping[str, Any]) -> dict[str, Any]:
    """Refuse a runtime binary whose sha256 is not the pinned one."""
    runtime = dict(roster.get("runtime") or {})
    binary = Path(str(runtime.get("binary") or ""))
    if not binary.is_file():
        raise RosterError(f"runtime binary {binary} is missing")
    actual = file_sha256(binary)
    expected = str(runtime.get("sha256") or "").lower()
    if actual != expected:
        raise RosterError(
            f"runtime binary hash mismatch: {actual} != pinned {expected}"
        )
    return {"binary": str(binary), "sha256": actual, "build": runtime.get("build", "")}


def model_endpoint(roster: Mapping[str, Any], entry: Mapping[str, Any]) -> str:
    runtime = dict(roster.get("runtime") or {})
    host = str(runtime.get("host") or "127.0.0.1")
    return f"http://{host}:{int(entry['port'])}"


def serve_command(
    roster: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    ctx_size: int | None = None,
) -> list[str]:
    """The exact llama-server argv for one roster entry (no shell)."""
    runtime = dict(roster.get("runtime") or {})
    command = [
        str(runtime.get("binary") or ""),
        "--model", str(entry["file"]),
        "--alias", str(entry["id"]),
        "--host", str(runtime.get("host") or "127.0.0.1"),
        "--port", str(int(entry["port"])),
        "--ctx-size", str(int(ctx_size if ctx_size is not None else entry["ctx_size"])),
        "--n-gpu-layers", str(int(entry.get("n_gpu_layers", -1))),
        "--threads", str(int(entry.get("n_threads", 4))),
        "--metrics",
    ]
    command.extend(str(flag) for flag in (runtime.get("flags") or []))
    return command


def sync_registry(
    roster: Mapping[str, Any],
    registry: Any,
    *,
    activate_primary: bool = True,
) -> dict[str, Any]:
    """Verify and register every roster model; returns what was done.

    A hash mismatch raises :class:`RosterError` before that model is registered,
    so a model whose file changed after the roster was written is refused
    rather than served under a stale identity.
    """
    models: list[dict[str, Any]] = []
    primary_profile = ""
    primary_model = ""
    for entry in roster.get("models") or []:
        model_id = str(entry["id"])
        path = Path(str(entry.get("file") or ""))
        if not path.is_file():
            raise RosterError(f"{model_id}: model file {path} is missing")
        size = path.stat().st_size
        if int(entry.get("file_size_bytes") or 0) and size != int(entry["file_size_bytes"]):
            raise RosterError(
                f"{model_id}: size {size} does not match pinned {entry['file_size_bytes']}"
            )
        actual = file_sha256(path)
        if actual != str(entry["sha256"]).lower():
            raise RosterError(f"{model_id}: sha256 {actual} does not match the roster")

        registry.register_model(
            model_id=model_id,
            name=model_id,
            file_path=str(path),
            model_format="gguf",
            family=str(entry.get("family") or ""),
            source_provenance="local_disk",
            capabilities=list(entry.get("capabilities") or ["chat"]),
            role=str(entry["role"]),
        )
        validation = registry.validate_model(
            model_id, expected_sha256=str(entry["sha256"]), compute_hash=True,
        )
        if not validation.get("valid"):
            raise RosterError(f"{model_id}: registry validation failed: {validation}")
        profile = registry.create_profile(
            model_id,
            ctx_size=int(entry["ctx_size"]),
            n_threads=int(entry.get("n_threads", 4)),
            n_gpu_layers=int(entry.get("n_gpu_layers", -1)),
            endpoint=model_endpoint(roster, entry),
        )
        if not profile.get("validated"):
            raise RosterError(
                f"{model_id}: profile {profile.get('profile_id')} is not validated "
                f"({profile.get('validation_error')})"
            )
        # The profile carrying this model's own endpoint is the current one,
        # whether or not the model is the one answering turns.
        registry.set_active_profile(model_id, str(profile["profile_id"]))
        if str(entry["role"]) == "primary":
            primary_profile = str(profile["profile_id"])
            primary_model = model_id
        models.append({
            "model_id": model_id,
            "role": str(entry["role"]),
            "sha256": actual,
            "file_size_bytes": size,
            "endpoint": model_endpoint(roster, entry),
            "ctx_size": int(entry["ctx_size"]),
            "profile_id": str(profile["profile_id"]),
            "validated": True,
        })
    if activate_primary and primary_model:
        registry.activate_model(primary_model, profile_id=primary_profile)
    return {
        "contract": CONTRACT,
        "models": models,
        "primary_profile": primary_profile,
        "active_model": primary_model,
    }


__all__ = [
    "CONTRACT", "RosterError", "file_sha256", "load_roster", "model_endpoint",
    "serve_command", "sync_registry", "verify_runtime",
]
