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
