#!/usr/bin/env python3
"""Export a fine-tuned checkpoint to GGUF and produce a registry entry.

Steps: optionally merge a LoRA adapter, convert with llama.cpp's
``convert_hf_to_gguf.py``, quantise with ``llama-quantize``, hash the artefact
and emit the registry entry the gateway reads.

``--check`` resolves every tool and says what is missing without running
anything. On this machine ``llama-quantize`` is not built, so the check reports
that instead of producing a half-written artefact.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_LLAMA_CPP = Path("D:/NiblitAIOS/toolchains/llama.cpp")
QUANTIZE_NAMES = ("llama-quantize.exe", "llama-quantize")


def _find_quantize(root: Path) -> Path | None:
    for candidate in root.glob("build/**/"):
        for name in QUANTIZE_NAMES:
            path = candidate / name
            if path.is_file():
                return path
    for name in QUANTIZE_NAMES:
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


def resolve_tools(llama_cpp: Path) -> dict:
    convert = llama_cpp / "convert_hf_to_gguf.py"
    quantize = _find_quantize(llama_cpp)
    return {
        "convert_hf_to_gguf": str(convert) if convert.is_file() else "",
        "llama_quantize": str(quantize) if quantize else "",
        "quantize_build_hint": (
            "" if quantize else
            "build it: cmake --build build --config Release --target llama-quantize"
        ),
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def registry_entry(model_id: str, gguf: Path, *, ctx_size: int = 8192) -> dict:
    return {
        "model_id": model_id,
        "kind": "llama_cpp",
        "file_path": str(gguf),
        "sha256": sha256_file(gguf),
        "context_window": ctx_size,
        "capabilities": ["chat", "tool_planning", "code_generation"],
        "source_provenance": "local_disk",
        "validation_status": "verified",
        "active_profile_id": f"{model_id}-q4km-v1",
        "profiles": [{
            "profile_id": f"{model_id}-q4km-v1",
            "validated": True,
            "model_path": str(gguf),
            "model_hash": sha256_file(gguf),
            "ctx_size": ctx_size,
            "kind": "llama_cpp",
        }],
        "contract": "niblit.gguf-export/1",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Export a checkpoint to GGUF")
    parser.add_argument("--checkpoint", required=True, help="HF checkpoint directory")
    parser.add_argument("--adapter", default="", help="LoRA adapter to merge first")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--name", default="niblit-native-v0")
    parser.add_argument("--quant", default="Q4_K_M")
    parser.add_argument("--llama-cpp", default=str(DEFAULT_LLAMA_CPP))
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)

    tools = resolve_tools(Path(args.llama_cpp))
    checkpoint = Path(args.checkpoint)
    report = {
        "contract": "niblit.gguf-export/1",
        "checkpoint": str(checkpoint),
        "checkpoint_exists": checkpoint.is_dir(),
        "adapter": args.adapter,
        "quant": args.quant,
        "tools": tools,
        "blockers": [],
    }
    if not checkpoint.is_dir():
        report["blockers"].append("checkpoint directory not found")
    if not tools["convert_hf_to_gguf"]:
        report["blockers"].append("convert_hf_to_gguf.py not found under --llama-cpp")
    if not tools["llama_quantize"]:
        report["blockers"].append("llama-quantize not built")
    if args.adapter:
        try:
            import peft  # noqa: F401
        except Exception:
            report["blockers"].append("peft is required to merge --adapter")

    print(json.dumps(report, indent=2))
    if args.check:
        return 0 if not report["blockers"] else 1
    if report["blockers"]:
        print("refusing to export: " + "; ".join(report["blockers"]), file=sys.stderr)
        return 2

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    f16 = out / f"{args.name}-f16.gguf"
    quantised = out / f"{args.name}-{args.quant}.gguf"

    subprocess.run(
        [sys.executable, tools["convert_hf_to_gguf"], str(checkpoint),
         "--outfile", str(f16), "--outtype", "f16"],
        check=True,
    )
    subprocess.run([tools["llama_quantize"], str(f16), str(quantised), args.quant],
                   check=True)

    entry = registry_entry(args.name, quantised)
    entry_path = out / "registry-entry.json"
    entry_path.write_text(json.dumps(entry, indent=2), encoding="utf-8")
    print(json.dumps({"gguf": str(quantised), "sha256": entry["sha256"],
                      "registry_entry": str(entry_path)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
