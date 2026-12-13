"""Generate the two VPS MCP edge runtime files from the canonical descriptor.

config/runtime.r23.json is the single declaration. Its ``vps_mcp`` section
holds the complete primary and backup payloads for ports 8802-8805. This
generator writes those payloads to:

    D:/NiblitAIOS/config/vps-mcp-primary.runtime.json
    D:/NiblitAIOS/config/vps-mcp-backup.runtime.json

Never edit the generated files by hand. Edit the descriptor, then run:

    python scripts/generate-vps-mcp-runtime.py

``--check`` writes nothing and exits 1 when a generated file is stale.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.runtime_descriptor import (  # noqa: E402
    RuntimeDescriptorError,
    descriptor_path,
    load,
)

DEFAULT_OUTPUT = Path(r"D:\NiblitAIOS\config")
PROFILES = (
    ("primary", "vps-mcp-primary.runtime.json"),
    ("backup", "vps-mcp-backup.runtime.json"),
)
HEADER = "GENERATED FILE. Source: {source} (revision {revision}), section vps_mcp.{profile}.\n"


def render(payload: dict) -> str:
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def targets(output_dir: Path) -> list[tuple[str, Path, str]]:
    data = load()
    section = data.get("vps_mcp")
    if not isinstance(section, dict):
        raise RuntimeDescriptorError(
            f"vps_mcp section is missing from {descriptor_path()}"
        )
    source = str(descriptor_path())
    revision = str(data.get("revision", ""))
    rows = []
    for profile, filename in PROFILES:
        payload = section.get(profile)
        if not isinstance(payload, dict):
            raise RuntimeDescriptorError(f"vps_mcp.{profile} is missing from {descriptor_path()}")
        payload = dict(payload)
        payload["generated_from"] = {
            "descriptor": source,
            "revision": revision,
            "section": f"vps_mcp.{profile}",
            "generator": "scripts/generate-vps-mcp-runtime.py",
        }
        rows.append((profile, output_dir / filename, render(payload)))
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="report stale files; write nothing")
    parser.add_argument(
        "--output-dir",
        default=os.getenv("NIBLIT_VPS_CONFIG_DIR", str(DEFAULT_OUTPUT)),
        help="directory that holds the generated VPS runtime files",
    )
    args = parser.parse_args(argv)

    output_dir = Path(args.output_dir)
    if not args.check:
        output_dir.mkdir(parents=True, exist_ok=True)

    stale = []
    for profile, path, text in targets(output_dir):
        current = path.read_text(encoding="utf-8-sig") if path.is_file() else None
        if current == text:
            print(f"{profile}: up to date -> {path}")
            continue
        stale.append(str(path))
        if args.check:
            print(f"{profile}: STALE -> {path}")
            continue
        path.write_text(text, encoding="utf-8", newline="\n")
        print(f"{profile}: written -> {path}")

    if args.check and stale:
        print("Regenerate with: python scripts/generate-vps-mcp-runtime.py")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
