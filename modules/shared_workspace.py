"""One shared workspace, roadmap and memory scope for every Niblit agent harness.

All harnesses (local GGUF models, Freebuff, Antigravity, Codex/OpenAI, Claude
Code) and external collaboration clients use this single definition:

* shared workspace root: the existing ``niblit-workspace`` root from
  ``modules.workspace_selection`` (``NIBLIT_WORKSPACE_ROOT``), reached through
  the governed workspace tools under workspace id ``chat``;
* shared roadmap doc: ``ROADMAP.md`` inside that root, seeded from
  ``docs/SHARED_AGENT_ROADMAP.md`` and never overwritten once present;
* shared memory scope: the existing desktop memory-laboratory namespace and
  principal (``NIBLIT_MEMORY_LAB_NAMESPACE`` / ``NIBLIT_MEMORY_LAB_PRINCIPAL``),
  read and written through the one memory API with provenance;
* shared collaboration room: ``agent-collab`` owned by Core.

This module resolves configuration only. It does not execute anything and
owns no second store, workspace or message authority.

Contract: ``niblit.shared-workspace/1``.
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any

CONTRACT = "niblit.shared-workspace/1"
WORKSPACE_ID = "chat"
ROOT_ID = "niblit-workspace"
ROADMAP_FILENAME = "ROADMAP.md"
ROADMAP_SOURCE = Path(__file__).resolve().parents[1] / "docs" / "SHARED_AGENT_ROADMAP.md"
COLLAB_ROOM_ID = "agent-collab"
COLLAB_SCOPE = "niblit.collab"
DEFAULT_MEMORY_NAMESPACE = "desktop"
DEFAULT_MEMORY_PRINCIPAL = "desktop_operator"


def _roots() -> dict[str, Path]:
    from modules.workspace_selection import ROOTS

    return ROOTS


def shared_workspace_root() -> Path:
    """The one shared workspace root, resolved from the existing registry."""
    return Path(_roots()[ROOT_ID]).resolve()


def roadmap_path() -> Path:
    return shared_workspace_root() / ROADMAP_FILENAME


def memory_scope() -> dict[str, str]:
    """The one shared memory scope, reusing the existing memory-lab settings."""
    namespace = (os.environ.get("NIBLIT_MEMORY_LAB_NAMESPACE") or "").strip()
    principal = (os.environ.get("NIBLIT_MEMORY_LAB_PRINCIPAL") or "").strip()
    return {
        "namespace": namespace or DEFAULT_MEMORY_NAMESPACE,
        "principal": principal or DEFAULT_MEMORY_PRINCIPAL,
    }


def ensure_roadmap() -> dict[str, Any]:
    """Seed ROADMAP.md in the shared workspace when it is absent.

    An existing roadmap is never overwritten: it is the living document every
    harness reads and edits.
    """
    target = roadmap_path()
    created = False
    if not target.exists():
        if not ROADMAP_SOURCE.is_file():
            raise FileNotFoundError(f"roadmap source is unavailable: {ROADMAP_SOURCE.name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.with_suffix(target.suffix + ".tmp")
        shutil.copyfile(ROADMAP_SOURCE, temp)
        temp.replace(target)
        created = True
    return {
        "relative_path": ROADMAP_FILENAME,
        "path": str(target),
        "exists": target.is_file(),
        "created": created,
    }


def describe(*, ensure: bool = False) -> dict[str, Any]:
    """Return the shared definition every harness and client references."""
    root = shared_workspace_root()
    if ensure:
        roadmap = ensure_roadmap()
    else:
        target = roadmap_path()
        roadmap = {
            "relative_path": ROADMAP_FILENAME,
            "path": str(target),
            "exists": target.is_file(),
        }
    return {
        "contract": CONTRACT,
        "workspace_id": WORKSPACE_ID,
        "root_id": ROOT_ID,
        "workspace_root": str(root),
        "roadmap": roadmap,
        "memory": {
            "api": "modules.memory_api.MemoryStoreAPI",
            "scope": memory_scope(),
            "provenance_required": True,
            "tools": ["memory_map", "memory_remember"],
            "retrieval": "modules.memory_laboratory.context.retrieve_memory",
        },
        "collab": {
            "room_id": COLLAB_ROOM_ID,
            "scope": COLLAB_SCOPE,
            "authority": "core",
            "note": "Identities are derived from the authenticated principal; every room call goes through the governed loop.",
        },
        "governance": {
            "executor": "modules.core_tool_runtime.LlmToolLoop",
            "approval_store": "modules.approval_authority",
            "policy": "contracts/governance/layer8-policy.v1.json",
            "prompt_assembler": "modules.chat_prompt.build_chat_prompt",
        },
        "docs": {
            "architecture": "docs/AGENT_HARNESS_ARCHITECTURE.md",
            "collab_room": "docs/AGENT_COLLAB_ROOM.md",
            "local_inference": "docs/LOCAL_INFERENCE_LAYER.md",
        },
    }


__all__ = [
    "CONTRACT", "WORKSPACE_ID", "ROOT_ID", "ROADMAP_FILENAME", "ROADMAP_SOURCE",
    "COLLAB_ROOM_ID", "COLLAB_SCOPE", "shared_workspace_root", "roadmap_path",
    "memory_scope", "ensure_roadmap", "describe",
]
