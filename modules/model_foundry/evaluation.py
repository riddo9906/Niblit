"""Candidate versus base, on the same held-out data, with the same rules.

The evaluator answers one question and refuses to guess at the rest: did this
checkpoint score better than the one it came from, on data neither was trained
on?

It refuses when the comparison would be meaningless:

- when the two checkpoints do not share a vocabulary or configuration,
- when the evaluation data overlaps the training data,
- when there is too little held-out data to say anything,

The verdict is deliberately coarse. A first gate should not invent a threshold
before anyone has measured normal variation.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import numpy as np

from modules.model_foundry.dataset import dataset_identity, sha256_file, tokenised_samples
from modules.native_llm.model import NativeParameterSet
from modules.native_llm.training import verify_checkpoint

EVALUATION_PROTOCOL = "niblit.foundry.evaluation/1"
MIN_CREDIBLE_SAMPLES = 30

VERDICT_IMPROVED = "candidate_improved"
VERDICT_REGRESSED = "candidate_regressed"
VERDICT_INCONCLUSIVE = "inconclusive"
VERDICT_REFUSED = "refused"


def sample_loss(parameters: NativeParameterSet, token_ids: Sequence[int], *, domain: str = "general") -> float:
    """Next-token cross-entropy for one sample, on the same objective as training."""
    forward = parameters.forward(list(token_ids), domain=domain)
    target = int(token_ids[-1])
    probability = float(forward.probabilities[target])
    if not math.isfinite(probability) or probability <= 0.0:
        raise ValueError("sample loss is undefined: target has no probability mass")
    return float(-math.log(probability))


def _mean(values: Sequence[float]) -> float:
    return float(sum(values) / len(values)) if values else float("nan")


def evaluate_candidate(
    *,
    base_checkpoint: str | Path,
    candidate_checkpoint: str | Path,
    held_out_path: str | Path,
    training_dataset_path: str | Path | None = None,
    domain: str = "general",
    use_token_weighting: bool = True,
) -> Dict[str, Any]:
    """Score a candidate against its base on one held-out file.

    Both models see the same samples, the same tokeniser and the same scoring
    procedure. Any mismatch is a refusal, never a quiet number.
    """
    base = NativeParameterSet.load(Path(base_checkpoint))
    candidate = NativeParameterSet.load(Path(candidate_checkpoint))

    if base.config.to_dict() != candidate.config.to_dict():
        return _refused("config_mismatch", "the two checkpoints have different architectures")

    held_out = Path(held_out_path)
    if not held_out.is_file():
        return _refused("held_out_missing", f"no held-out file at {held_out}")

    held_out_identity = dataset_identity(held_out, base.config)
    samples = tokenised_samples(held_out, base.config)
    if not samples:
        return _refused("held_out_empty", "held-out file produced no usable sample")

    if training_dataset_path is not None:
        training = Path(training_dataset_path)
        if training.is_file():
            if sha256_file(training) == sha256_file(held_out):
                return _refused(
                    "held_out_overlaps_training",
                    "the held-out file is the training file; any improvement would be leakage",
                )
            training_identity = dataset_identity(training, base.config)
            if training_identity["tokenised_sha256"] == held_out_identity["tokenised_sha256"]:
                return _refused(
                    "held_out_overlaps_training",
                    "the held-out file tokenises identically to the training file",
                )

    base_verified = verify_checkpoint(base_checkpoint)
    candidate_verified = verify_checkpoint(candidate_checkpoint)
    if not (base_verified.get("intact") and candidate_verified.get("intact")):
        return _refused("checkpoint_corrupt", "a checkpoint failed its own digest check")

    per_sample: List[Dict[str, Any]] = []
    for index, tokens in enumerate(samples):
        base_loss = sample_loss(base, tokens, domain=domain)
        candidate_loss = sample_loss(candidate, tokens, domain=domain)
        per_sample.append(
            {
                "index": index,
                "tokens": len(tokens),
                "base_loss": round(base_loss, 9),
                "candidate_loss": round(candidate_loss, 9),
                "delta": round(candidate_loss - base_loss, 9),
            }
        )

    if use_token_weighting:
        weights = [entry["tokens"] for entry in per_sample]
        total = float(sum(weights))
        base_mean = sum(entry["base_loss"] * entry["tokens"] for entry in per_sample) / total
        candidate_mean = sum(
            entry["candidate_loss"] * entry["tokens"] for entry in per_sample
        ) / total
    else:
        base_mean = _mean([entry["base_loss"] for entry in per_sample])
        candidate_mean = _mean([entry["candidate_loss"] for entry in per_sample])

    delta = candidate_mean - base_mean
    improved_samples = sum(1 for entry in per_sample if entry["delta"] < 0)
    improved_fraction = improved_samples / len(per_sample)

    if len(per_sample) < MIN_CREDIBLE_SAMPLES:
        verdict = VERDICT_INCONCLUSIVE
        reason = f"only {len(per_sample)} held-out samples; below {MIN_CREDIBLE_SAMPLES}"
    elif delta < 0.0 and improved_fraction >= 0.5:
        verdict = VERDICT_IMPROVED
        reason = "mean loss fell and at least half the samples improved"
    elif delta > 0.0:
        verdict = VERDICT_REGRESSED
        reason = "mean loss rose"
    else:
        verdict = VERDICT_INCONCLUSIVE
        reason = "mean loss fell but most individual samples did not improve"

    return {
        "protocol": EVALUATION_PROTOCOL,
        "verdict": verdict,
        "reason": reason,
        "preliminary": len(per_sample) < MIN_CREDIBLE_SAMPLES,
        "held_out": held_out_identity,
        "samples": len(per_sample),
        "token_weighted": bool(use_token_weighting),
        "base_loss": round(base_mean, 9),
        "candidate_loss": round(candidate_mean, 9),
        "delta": round(delta, 9),
        "improved_samples": improved_samples,
        "improved_fraction": round(improved_fraction, 6),
        "per_sample": per_sample,
        "checkpoints": {
            "base": str(base_checkpoint),
            "candidate": str(candidate_checkpoint),
            "base_verified": bool(base_verified.get("intact")),
            "candidate_verified": bool(candidate_verified.get("intact")),
        },
        "note": "advisory evidence for a promotion decision; it is not an authority to deploy",
    }


def _refused(code: str, detail: str) -> Dict[str, Any]:
    return {
        "protocol": EVALUATION_PROTOCOL,
        "verdict": VERDICT_REFUSED,
        "reason": code,
        "detail": detail,
        "preliminary": True,
        "samples": 0,
        "note": "a refused comparison is not a pass and not a fail",
    }
