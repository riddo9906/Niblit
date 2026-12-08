#!/usr/bin/env python3
"""Write RELEASE-MANIFEST.json for the native LLM packaging inputs.

Fingerprints the staged/llama-server runtime, its sidecar DLLs (Vulkan + CPU)
and ``config/native_llm_architecture.json``, checks every hash against the
recorded value in the cloud runtime build manifest, and records whether each
file is already present under ``dist/_staged``.

Read-only: it never builds, installs, activates or launches anything.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
# REPO is <workspace>/repositories/Niblit, so the workspace is two levels up.
WORKSPACE = REPO.parents[1]
DEFAULT_CLOUD_MANIFEST = (
    WORKSPACE / "repositories" / "niblit-cloud-server" / "config"
    / "llama-runtime.windows.json"
)
DEFAULT_OUT = WORKSPACE / "releases" / "native-llm" / "RELEASE-MANIFEST.json"
NATIVE_CONFIG = REPO / "config" / "native_llm_architecture.json"
SPEC = REPO / "niblit.spec"
BUILD_SCRIPT = REPO / "scripts" / "niblit-build.js"
STAGED_CLOUD = REPO / "dist" / "_staged" / "cloud"
RUNTIME_SUBDIR = "cloud/_internal/llama-runtime"
SCHEMA = "niblit.native-llm-release-manifest/1"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def entry(source: Path, *, role: str, destination: str, expected: str | None) -> dict:
    staged = STAGED_CLOUD / destination.split("cloud/", 1)[1] if destination.startswith("cloud/") else None
    record: dict = {
        "role": role,
        "source_path": str(source),
        "intended_destination": destination,
        "present_at_source": source.is_file(),
        "size_bytes": source.stat().st_size if source.is_file() else None,
        "sha256": sha256_file(source) if source.is_file() else None,
        "recorded_sha256": expected,
        "matches_record": (sha256_file(source) == expected) if (expected and source.is_file()) else None,
        "staged": bool(staged and staged.is_file()),
        "staged_path": str(staged) if staged and staged.is_file() else None,
        "staged_sha256": sha256_file(staged) if staged and staged.is_file() else None,
    }
    if record["staged_sha256"] and record["sha256"]:
        record["staged_matches_source"] = record["staged_sha256"] == record["sha256"]
    return record


def _js_artifact_paths(build: str) -> set[str]:
    """String literals of the ``const artifactPaths = [...]`` array."""
    match = re.search(r"const\s+artifactPaths\s*=\s*\[(.*?)\];", build, re.S)
    if not match:
        return set()
    return {
        single or double
        for single, double in re.findall(r"'([^']*)'|\"([^\"]*)\"", match.group(1))
    }


def _spec_ast(text: str) -> ast.Module | None:
    try:
        return ast.parse(text)
    except SyntaxError:
        return None


def _module_assignments(tree: ast.Module) -> dict[str, str]:
    """Module-level ``NAME = <expression>`` sources, for resolving references."""
    assignments: dict[str, str] = {}
    for node in tree.body:
        if (isinstance(node, ast.Assign) and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)):
            assignments[node.targets[0].id] = ast.unparse(node.value)
    return assignments


def _spec_required_artifacts(tree: ast.Module) -> list[str]:
    """Expressions inside the spec's ``for _required in (...)`` build guard."""
    for node in tree.body:
        if not isinstance(node, ast.For):
            continue
        if not (isinstance(node.target, ast.Name) and node.target.id == "_required"):
            continue
        if isinstance(node.iter, ast.Tuple):
            return [ast.unparse(item) for item in node.iter.elts]
    return []


def _spec_runtime_dlls(assignments: dict[str, str]) -> set[str]:
    """DLL names declared by the spec's ``_LLAMA_RUNTIME_DLLS`` tuple."""
    source = assignments.get("_LLAMA_RUNTIME_DLLS")
    if not source:
        return set()
    try:
        expr = ast.parse(source, mode="eval").body
    except SyntaxError:
        return set()
    if isinstance(expr, ast.IfExp):  # the ``... if os.name == "nt" else ()`` form
        expr = expr.body
    if not isinstance(expr, ast.Tuple):
        return set()
    return {item.value for item in expr.elts
            if isinstance(item, ast.Constant) and isinstance(item.value, str)}


def _spec_native_config_entries(tree: ast.Module, assignments: dict[str, str]) -> list[str]:
    """``datas += [(<source>, "config")]`` entries that resolve to the config file."""
    found: list[str] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.AugAssign) and isinstance(node.op, ast.Add)
                and isinstance(node.target, ast.Name) and node.target.id == "datas"):
            continue
        pairs = node.value.elts if isinstance(node.value, ast.List) else []
        for pair in pairs:
            if not (isinstance(pair, ast.Tuple) and len(pair.elts) == 2):
                continue
            destination = pair.elts[1]
            if not (isinstance(destination, ast.Constant) and destination.value == "config"):
                continue
            source = pair.elts[0]
            resolved = [assignments.get(name.id, "")
                        for name in ast.walk(source) if isinstance(name, ast.Name)]
            text = " ".join([ast.unparse(source), *resolved])
            if "native_llm_architecture.json" in text:
                found.append(text)
    return found


def spec_coverage(dlls: list[str]) -> dict:
    """Verify the spec's required-artifact tuple and datas entry by structure."""
    text = SPEC.read_text(encoding="utf-8") if SPEC.is_file() else ""
    build = BUILD_SCRIPT.read_text(encoding="utf-8") if BUILD_SCRIPT.is_file() else ""
    tree = _spec_ast(text)
    assignments = _module_assignments(tree) if tree else {}
    required = _spec_required_artifacts(tree) if tree else []
    spec_dlls = _spec_runtime_dlls(assignments)
    expected = {name for name in dlls}
    missing = sorted(expected - spec_dlls)
    config_entries = _spec_native_config_entries(tree, assignments) if tree else []
    artifact_paths = _js_artifact_paths(build)
    runtime_dir = "cloud/_internal/llama-runtime"
    return {
        "spec_path": str(SPEC),
        "spec_requires_runtime_binary": any("llama-server" in item for item in required),
        "spec_requires_runtime_dlls": bool(spec_dlls)
        and not missing
        and any("_LLAMA_RUNTIME_DLLS" in item for item in required),
        "spec_runtime_dlls": sorted(spec_dlls),
        "spec_missing_runtime_dlls": missing,
        "spec_stages_native_config": bool(config_entries),
        "spec_native_config_datas_entries": config_entries,
        "build_manifest_fingerprints_dlls": {
            f"{runtime_dir}/{name}" for name in expected
        } <= artifact_paths,
        "build_manifest_fingerprints_native_config":
            "config/native_llm_architecture.json" in artifact_paths,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloud-manifest", default=str(DEFAULT_CLOUD_MANIFEST))
    parser.add_argument("--out", default=str(DEFAULT_OUT))
    args = parser.parse_args()

    cloud_manifest_path = Path(args.cloud_manifest)
    cloud = json.loads(cloud_manifest_path.read_text(encoding="utf-8-sig"))
    binary = Path(cloud["binary_path"])
    dependencies = [
        (item["file"], item["sha256"]) for item in cloud.get("runtime_dependencies", [])
    ]

    files = [
        entry(
            binary,
            role="runtime_binary",
            destination=f"{RUNTIME_SUBDIR}/{binary.name}",
            expected=cloud.get("binary_sha256"),
        )
    ]
    for name, expected in dependencies:
        files.append(
            entry(
                binary.parent / name,
                role="runtime_dependency",
                destination=f"{RUNTIME_SUBDIR}/{name}",
                expected=expected,
            )
        )

    config_entry = entry(
        NATIVE_CONFIG,
        role="native_llm_config",
        destination="config/native_llm_architecture.json",
        expected=None,
    )

    dll_names = [name for name, _ in dependencies]
    coverage = spec_coverage(dll_names)

    runtime_files = files
    staged_all = all(item["staged"] for item in runtime_files) and config_entry["staged"]
    hashes_ok = all(item["matches_record"] for item in runtime_files)

    manifest = {
        "schema": SCHEMA,
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "generated_by": "scripts/native_llm_release_manifest.py",
        "status": "staged" if staged_all else "source_verified_not_built",
        "build_performed": False,
        "install_performed": False,
        "activation_performed": False,
        "launch_performed": False,
        "source_tree": {
            "repository": str(REPO),
            "config": config_entry["source_path"],
            "runtime_manifest": str(cloud_manifest_path),
        },
        "runtime": {
            "version": cloud.get("runtime_version"),
            "backend": cloud.get("build_backend"),
            "compiled_backends": cloud.get("compiled_backends"),
            "platform": cloud.get("platform"),
            "compiler": cloud.get("compiler"),
            "source_root": cloud.get("source_root"),
            "source_revision": cloud.get("source_revision"),
            "source_dirty": cloud.get("source_dirty"),
            "trust_status": cloud.get("trust_status"),
            "reproducibility_status": cloud.get("reproducibility_status"),
            "all_source_hashes_match_record": hashes_ok,
            "all_files_staged": staged_all,
        },
        "staged_root": str(STAGED_CLOUD),
        "files": runtime_files + [config_entry],
        "packaging_checks": coverage,
        "still_requires_build": [
            "niblit-build.js Step 4 (cloud bundle) must copy the runtime + DLLs into "
            f"{RUNTIME_SUBDIR}",
            "the built bundle's own release-manifest.json must fingerprint the runtime, "
            "DLLs and config (niblit-build.js artifactPaths)",
            "install/activation/launch are out of scope and were not performed",
        ],
    }

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")

    print(f"status={manifest['status']} runtime={manifest['runtime']['version']} "
          f"backend={manifest['runtime']['backend']}")
    print(f"{'file':26} {'size':>10}  hash-ok  staged")
    for item in manifest["files"]:
        print(f"{Path(item['source_path']).name:26} {str(item['size_bytes']):>10}  "
              f"{str(item['matches_record']):7}  {item['staged']}")
    print(f"\nspec/build coverage: {json.dumps(coverage)}")
    print(f"manifest: {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
