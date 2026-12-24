"""One honest inventory of where inference can actually run.

The native profile, local GGUF files, both loopback Ollama endpoints and Cloud
are probed independently. Each provider reports availability and, when it is
unavailable, a stable reason. Nothing here starts, loads or downloads a model.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Request

from modules import control_api as control
from modules.codex_harness import probe_codex
from modules.antigravity_harness import probe_antigravity
from modules.freebuff_harness import probe_freebuff

router = APIRouter(prefix="/api/models", tags=["models"])

OLLAMA_PORTS = (11434, 11435)
CLOUD_URL_ENV = "NIBLIT_CLOUD_SERVER_URL"
DEFAULT_CLOUD = "http://127.0.0.1:8791"
GGUF_DIR_ENV = "NIBLIT_GGUF_MODEL_DIR"


def _gguf_dir() -> Path:
    raw = (os.getenv(GGUF_DIR_ENV) or "").strip()
    return Path(raw) if raw else Path(__file__).resolve().parents[1] / "models"


def _local_gguf() -> dict[str, Any]:
    root = _gguf_dir()
    if not root.is_dir():
        return {"available": False, "reason": "model_directory_missing", "models": []}
    try:
        names = sorted(
            entry.name
            for entry in root.iterdir()
            if entry.is_file() and entry.suffix.lower() == ".gguf"
        )
    except OSError:
        return {"available": False, "reason": "model_directory_unreadable", "models": []}
    return {
        "available": bool(names),
        "reason": None if names else "no_gguf_files",
        "models": names[:64],
        "directory": str(root),
    }


def _ollama(port: int) -> dict[str, Any]:
    service = "ollama_b" if port == 11435 else "ollama_a"
    try:
        with httpx.Client(timeout=1.5, trust_env=False, follow_redirects=False) as client:
            response = client.get(f"http://127.0.0.1:{port}/api/tags")
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        return {"available": False, "reason": "endpoint_unreachable", "models": [], "port": port, "id": service}
    models = [
        str(item.get("name"))
        for item in (payload.get("models") or [])
        if isinstance(item, dict) and item.get("name")
    ]
    return {
        "available": True,
        "reason": None,
        "models": models[:64],
        "port": port,
        "id": service,
    }


def _cloud() -> dict[str, Any]:
    base = (os.getenv(CLOUD_URL_ENV) or DEFAULT_CLOUD).strip().rstrip("/")
    try:
        with httpx.Client(timeout=2.0, trust_env=False, follow_redirects=False) as client:
            response = client.get(base + "/health")
            response.raise_for_status()
            payload = response.json()
    except (httpx.HTTPError, ValueError):
        return {"available": False, "reason": "cloud_unreachable", "models": []}
    ready = str(payload.get("status") or "").lower() in {"ready", "ok", "healthy"}
    return {
        "available": ready,
        "reason": None if ready else "cloud_not_ready",
        "models": [],
        "inference_ready": bool(payload.get("inference_ready", ready)),
    }


def _codex() -> dict[str, Any]:
    probe = probe_codex()
    model = str(probe.get("model") or "gpt-5.6-luna")
    available = bool(probe.get("available"))
    return {
        "available": available,
        "reason": None if available else (probe.get("reason") or "unavailable"),
        "kind": "external_subscription_harness",
        "models": ["codex/" + model] if available else [],
        "raw_models": [model] if available else [],
        "chat_model_id": "codex/" + model,
        "version": probe.get("version"),
        "login_status": probe.get("login_status"),
        "harness_backed": True,
        "raw_model_api": False,
        "note": "Subscription model runs through the official Codex CLI harness with the existing ChatGPT login; it is not a raw model API or a Cloud GGUF model.",
    }


def _antigravity() -> dict[str, Any]:
    probe = probe_antigravity()
    cli_ready = bool(probe.get("available"))
    runnable = bool(cli_ready and probe.get("mcp_tools_cached"))
    models = [str(m) for m in (probe.get("models") or []) if str(m).strip()] if cli_ready else []
    if not cli_ready:
        reason = probe.get("reason") or "unavailable"
    elif not runnable:
        reason = "antigravity_mcp_unavailable"
    else:
        reason = None
    return {
        "available": cli_ready,
        "runnable": runnable,
        "reason": reason,
        "kind": "external_subscription_harness",
        "identity": "antigravity.user",
        "models": ["antigravity/" + model for model in models],
        "raw_models": models,
        "chat_model_id": probe.get("chat_model_id"),
        "version": probe.get("version"),
        "login_status": probe.get("login_status"),
        "mcp_configured": probe.get("mcp_configured"),
        "mcp_tools_cached": bool(probe.get("mcp_tools_cached")),
        "harness_backed": True,
        "raw_model_api": False,
        "note": "Runs through the official Antigravity CLI harness in the shared workspace; requires the niblit MCP server to be connected in agy.",
    }


def _freebuff() -> dict[str, Any]:
    probe = probe_freebuff()
    return {
        "available": bool(probe.get("available")),
        "runnable": bool(probe.get("available") and probe.get("runnable")),
        "reason": None if probe.get("available") else (probe.get("reason") or "unavailable"),
        "kind": "external_subscription_harness",
        "identity": "freebuff.user",
        "models": [],
        "raw_models": [],
        "chat_model_id": probe.get("chat_model_id"),
        "desktop_running": bool(probe.get("desktop_running")),
        "cli_found": bool(probe.get("cli_found")),
        "harness_backed": True,
        "raw_model_api": False,
        "note": "Freebuff runs only while Freebuff Desktop is open and an official non-interactive CLI path is available; Core reports a clear refusal otherwise.",
    }


@router.get("/providers")
def model_providers(request: Request) -> dict[str, Any]:
    control.guard(request)
    ollama = [_ollama(port) for port in OLLAMA_PORTS]
    return {
        "schema": "niblit.model-providers/1",
        "providers": {
            "niblit": {
                "available": True,
                "reason": None,
                "kind": "composite_cognitive_runtime",
                "note": "Core-routed profile; executes through the resolved provider below.",
            },
            "local_gguf": _local_gguf(),
            "ollama": ollama,
            "cloud": _cloud(),
            "codex": _codex(),
            "antigravity": _antigravity(),
            "freebuff": _freebuff(),
        },
        "precedence": ["niblit", "local_gguf", "ollama_a", "ollama_b", "cloud", "codex",
                       "antigravity", "freebuff"],
    }
