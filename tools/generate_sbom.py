"""Generate a CycloneDX 1.6 JSON SBOM for a Niblit deliverable.

What this inventories, and what it does not:

* Python distributions installed in the interpreter it runs under, read from
  ``importlib.metadata``. That is the *actual* resolved environment, not the
  declared requirements, so it cannot drift from what runs.
* Optional native binaries and model assets (``--binary`` / ``--asset``), each
  with size and — when small enough — a SHA-256.
* Optional Node dependencies from a ``package-lock.json`` (``--npm-lock``),
  which is the lockfile the Desktop build actually resolves.

It is not a substitute for ``cyclonedx-py`` on a locked environment: it reports
installed distributions, so two machines with the same requirements but
different resolutions produce different SBOMs. That is the honest behaviour —
the SBOM describes this environment.

Usage::

    python tools/generate_sbom.py --name niblit-core --out artifacts/niblit-core-sbom.json \
        --binary "D:/NiblitAIOS/.../llama-server.exe"

Exit codes: 0 written, 2 invalid input.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import uuid
from importlib import metadata
from pathlib import Path
from typing import Any

SPEC_VERSION = "1.6"
MAX_HASH_BYTES = 256 * 1024 * 1024


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _purl(name: str, version: str) -> str:
    normalised = name.lower().replace("_", "-")
    return f"pkg:pypi/{normalised}@{version}"


def python_components() -> list[dict[str, Any]]:
    components: list[dict[str, Any]] = []
    for distribution in metadata.distributions():
        name = (distribution.metadata.get("Name") or "").strip()
        version = (distribution.version or "").strip()
        if not name or not version:
            continue
        components.append({
            "type": "library",
            "bom-ref": _purl(name, version),
            "name": name,
            "version": version,
            "purl": _purl(name, version),
            "properties": [{"name": "niblit:origin", "value": "python-environment"}],
        })
    return components


def binary_component(path: Path) -> dict[str, Any]:
    component: dict[str, Any] = {
        "type": "application",
        "bom-ref": f"file:{path.name}",
        "name": path.name,
        "version": "unversioned",
        "properties": [
            {"name": "niblit:origin", "value": "native-binary"},
            {"name": "niblit:path", "value": str(path)},
            {"name": "niblit:size_bytes", "value": str(path.stat().st_size)},
        ],
    }
    if path.stat().st_size <= MAX_HASH_BYTES:
        component["hashes"] = [{"alg": "SHA-256", "content": _sha256(path)}]
    else:
        component["properties"].append(
            {"name": "niblit:digest", "value": "not computed: above the size threshold"}
        )
    return component


def asset_component(path: Path) -> dict[str, Any]:
    size = path.stat().st_size
    return {
        "type": "data",
        "bom-ref": f"file:{path.name}",
        "name": path.name,
        "properties": [
            {"name": "niblit:origin", "value": "model-asset"},
            {"name": "niblit:path", "value": str(path)},
            {"name": "niblit:size_bytes", "value": str(size)},
            {"name": "niblit:digest",
             "value": _sha256(path) if size <= MAX_HASH_BYTES
                      else "not computed: above the size threshold"},
        ],
    }


def npm_components(lock_path: Path) -> list[dict[str, Any]]:
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"unreadable package-lock.json: {exc}")
    packages = lock.get("packages") or {}
    components: list[dict[str, Any]] = []
    for key, entry in packages.items():
        if not key or "node_modules" not in key or not isinstance(entry, dict):
            continue
        name = entry.get("name") or key.rsplit("node_modules/", 1)[-1]
        version = entry.get("version")
        if not name or not version:
            continue
        components.append({
            "type": "library",
            "bom-ref": f"pkg:npm/{name}@{version}",
            "name": name,
            "version": version,
            "purl": f"pkg:npm/{name}@{version}".replace("@", "%40", 1)
                    if name.startswith("@") else f"pkg:npm/{name}@{version}",
            "properties": [{"name": "niblit:origin", "value": "npm-lock"}],
            "scope": "optional" if entry.get("optional") else "required",
        })
    return components


def build(name: str, version: str, components: list[dict[str, Any]],
          root: Path | None) -> dict[str, Any]:
    return {
        "bomFormat": "CycloneDX",
        "specVersion": SPEC_VERSION,
        "serialNumber": f"urn:uuid:{uuid.uuid4()}",
        "version": 1,
        "metadata": {
            "component": {
                "type": "application",
                "bom-ref": f"niblit:{name}",
                "name": name,
                "version": version,
                "properties": ([{"name": "niblit:repository_path", "value": str(root)}]
                               if root else []),
            },
            "tools": [{"vendor": "Niblit", "name": "tools/generate_sbom.py", "version": "1"}],
            "properties": [
                {"name": "niblit:sbom_method",
                 "value": "installed distributions from importlib.metadata, plus explicit native, "
                          "asset and lockfile inventories"},
                {"name": "niblit:sbom_limitation",
                 "value": "describes this resolved environment; it is not a reproducible lock file"},
            ],
        },
        "components": sorted(components, key=lambda item: (item["type"], item["name"])),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CycloneDX 1.6 SBOM for a Niblit deliverable")
    parser.add_argument("--name", required=True)
    parser.add_argument("--version", default="r19")
    parser.add_argument("--root", default=".")
    parser.add_argument("--out", required=True)
    parser.add_argument("--binary", action="append", default=[])
    parser.add_argument("--asset", action="append", default=[])
    parser.add_argument("--npm-lock", default=None)
    parser.add_argument("--no-python", action="store_true")
    arguments = parser.parse_args(argv)

    root = Path(arguments.root)
    components: list[dict[str, Any]] = []
    if not arguments.no_python:
        components.extend(python_components())
    for entry in arguments.binary:
        path = Path(entry)
        if not path.is_file():
            print(f"missing binary: {path}", file=sys.stderr)
            return 2
        components.append(binary_component(path))
    for entry in arguments.asset:
        path = Path(entry)
        if not path.is_file():
            print(f"missing asset: {path}", file=sys.stderr)
            return 2
        components.append(asset_component(path))
    if arguments.npm_lock:
        components.extend(npm_components(Path(arguments.npm_lock)))

    document = build(arguments.name, arguments.version, components, root)
    out = Path(arguments.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(document, indent=2, sort_keys=False), encoding="utf-8")
    print(f"{out} components={len(components)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
