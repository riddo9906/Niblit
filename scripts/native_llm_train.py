#!/usr/bin/env python3
"""SFT/DPO driver for ``niblit-native-v0`` — dry-run by default.

The approved plan gates training on compute: this machine has no NVIDIA GPU and
a CPU-only ``torch``, so a 3–8B LoRA here would take days. This script therefore
*describes* the run, checks the dependencies, and only executes with
``--execute`` in an environment that actually has them.

Install the training stack in a separate venv, never the runtime venv::

    python -m venv D:/NiblitAIOS/toolchains/train-venv
    D:/NiblitAIOS/toolchains/train-venv/Scripts/python -m pip install \\
        torch transformers trl peft datasets accelerate

Then::

    python scripts/native_llm_train.py --stage sft --dataset curated/train.jsonl \\
        --base Qwen/Qwen3-4B --output D:/NiblitAIOS/training/niblit-native-v0
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

REQUIRED = ("torch", "transformers", "trl", "peft", "datasets", "accelerate")


def missing_dependencies() -> list[str]:
    return [name for name in REQUIRED if importlib.util.find_spec(name) is None]


def cuda_available() -> bool:
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception:
        return False


def plan(args: argparse.Namespace, missing: list[str], cuda: bool) -> dict:
    stage = args.stage
    common = {
        "stage": stage,
        "base_model": args.base,
        "dataset": str(Path(args.dataset)),
        "output_dir": str(Path(args.output)),
        "assistant_only_loss": True,
        "lora": {"r": 16, "lora_alpha": 32, "lora_dropout": 0.05,
                 "task_type": "CAUSAL_LM"},
        "epochs": args.epochs,
        "learning_rate": args.learning_rate,
    }
    if stage == "dpo":
        common["reference_checkpoint"] = str(Path(args.reference)) if args.reference else ""
        common["beta"] = 0.1
    return {
        "contract": "niblit.training-plan/1",
        "execute": bool(args.execute),
        "run": common,
        "missing_dependencies": missing,
        "cuda_available": cuda,
        "blockers": _blockers(args, missing, cuda),
    }


def _blockers(args: argparse.Namespace, missing: list[str], cuda: bool) -> list[str]:
    blockers: list[str] = []
    if missing:
        blockers.append("missing training dependencies: " + ", ".join(missing))
    if not Path(args.dataset).is_file():
        blockers.append(f"dataset not found: {args.dataset}")
    if not cuda and not args.allow_cpu:
        blockers.append("no CUDA device; pass --allow-cpu only for a small model")
    if args.stage == "dpo" and not args.reference:
        blockers.append("DPO needs --reference pointing at the SFT checkpoint")
    return blockers


def run(args: argparse.Namespace) -> None:
    """Execute the plan; only reachable when every blocker is cleared."""
    from datasets import load_dataset
    from peft import LoraConfig
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from trl import DPOConfig, DPOTrainer, SFTConfig, SFTTrainer

    dataset = load_dataset("json", data_files=args.dataset, split="train")
    tokenizer = AutoTokenizer.from_pretrained(args.base)
    model = AutoModelForCausalLM.from_pretrained(args.base, device_map="auto")
    peft_config = LoraConfig(r=16, lora_alpha=32, lora_dropout=0.05,
                             task_type="CAUSAL_LM")

    if args.stage == "sft":
        config = SFTConfig(output_dir=args.output, num_train_epochs=args.epochs,
                           learning_rate=args.learning_rate,
                           assistant_only_loss=True, max_length=4096)
        trainer = SFTTrainer(model=model, args=config, train_dataset=dataset,
                             peft_config=peft_config, processing_class=tokenizer)
    else:
        config = DPOConfig(output_dir=args.output, num_train_epochs=args.epochs,
                           learning_rate=args.learning_rate, beta=0.1)
        trainer = DPOTrainer(model=model, ref_model=None, args=config,
                             train_dataset=dataset, peft_config=peft_config,
                             processing_class=tokenizer)
    trainer.train()
    trainer.save_model(args.output)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SFT/DPO driver (dry-run by default)")
    parser.add_argument("--stage", choices=("sft", "dpo"), default="sft")
    parser.add_argument("--dataset", required=True)
    parser.add_argument("--base", default="Qwen/Qwen3-4B")
    parser.add_argument("--reference", default="")
    parser.add_argument("--output", required=True)
    parser.add_argument("--epochs", type=float, default=2.0)
    parser.add_argument("--learning-rate", type=float, default=1e-4)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--allow-cpu", action="store_true")
    args = parser.parse_args(argv)

    missing = missing_dependencies()
    cuda = cuda_available()
    report = plan(args, missing, cuda)
    print(json.dumps(report, indent=2))

    if not args.execute:
        return 0
    if report["blockers"]:
        print("refusing to train: " + "; ".join(report["blockers"]), file=sys.stderr)
        return 2
    run(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
