"""Shared runtime data-directory resolution.

Keep this dependency leaf free of Core service imports so transport sidecars
can resolve persistent state without bundling the entire Core runtime.
"""
from __future__ import annotations

import os
from pathlib import Path


def data_directory() -> Path:
    """Return the configured Niblit data directory or the repository default."""
    configured = (os.environ.get("NIBLIT_DATA_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "data"


def native_directory() -> Path:
    """Return the root for native-model datasets, checkpoints and test output.

    Training artifacts are large and must never be written into the current
    working directory, the user's home directory or the system temp directory.
    ``NIBLIT_NATIVE_DIR`` overrides the default; otherwise the workspace root
    is used, keeping every artifact under ``D:\\NiblitAIOS``.
    """
    configured = (os.environ.get("NIBLIT_NATIVE_DIR") or "").strip()
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[1] / "native-model"
