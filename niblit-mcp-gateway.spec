# -*- mode: python ; coding: utf-8 -*-
"""One-folder PyInstaller build for Niblit's inbound MCP gateway sidecar."""

import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_submodules, copy_metadata

REPO_ROOT = Path(SPECPATH).resolve()
root_text = str(REPO_ROOT)
if root_text in sys.path:
    sys.path.remove(root_text)
sys.path.insert(0, root_text)

datas = []
for name in ("external_principals.json", "external_exposure.json", "repositories.json"):
    source = REPO_ROOT / "config" / name
    if not source.is_file():
        raise SystemExit(f"Required MCP policy/config file missing: {source}")
    datas.append((str(source), "config"))

# The gateway is a transport adapter. Bundle only its actual runtime
# dependency graph; collecting every Core module pulls in unrelated ML stacks
# (Torch, Transformers, SciPy, scikit-learn) and bloats the sidecar.
hiddenimports = [
    "modules.mcp_gateway_app",
    "modules.mcp_servers.niblit_gateway_server",
    "modules.external_identity",
    "modules.external_oauth",
    "modules.data_paths",
]
for package in (
    "mcp",
    "uvicorn",
    "fastapi",
    "starlette",
    "httpx",
    "jwt",
    "cryptography",
    "pydantic",
    "anyio",
    "httpcore",
):
    hiddenimports += collect_submodules(package)

metadata = []
for distribution in ("mcp", "uvicorn", "fastapi", "starlette", "httpx", "PyJWT"):
    try:
        metadata += copy_metadata(distribution)
    except Exception:
        # Optional metadata is not an authentication or runtime dependency.
        pass

a = Analysis(
    [str(REPO_ROOT / "scripts" / "run_mcp_gateway.py")],
    pathex=[str(REPO_ROOT)],
    binaries=[],
    datas=datas + metadata,
    hiddenimports=sorted(set(hiddenimports)),
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "_pytest", "IPython", "jupyter", "notebook", "tkinter"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="niblit-mcp-gateway",
    contents_directory=".",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.zipfiles,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="niblit-mcp-gateway",
)
