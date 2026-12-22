"""One governed training run that leaves a record you can defend.

Order of events:

1. mint a run id, capture the code identity, write the record as ``running``,
2. read the dataset, split it, and write both halves to the run directory so the
   split is a file, not a promise,
3. build the base model, capture its fingerprint, save the baseline checkpoint,
4. run bounded adaptation steps through the existing guarded path,
5. save and verify the result checkpoint,
6. evaluate base against candidate on the held-out half,
7. close the record as ``completed`` or ``failed``.

A run never approves, registers, promotes or deploys. It produces evidence.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from modules.model_foundry.dataset import (
    dataset_identity,
    read_records,
    sha256_file,
    tokenise,
    sample_text,
)
from modules.model_foundry.evaluation import EVALUATION_PROTOCOL, evaluate_candidate
from modules.model_foundry.experiments import (
    ExperimentRecord,
    ExperimentStore,
    ExperimentStoreError,
)
from modules.model_foundry.gradients import describe_objective, next_token_objective
from modules.native_llm.model import build_parameters
from modules.native_llm.training import (
    MAX_STEPS_PER_CALL,
    TrainingConfig,
    run_adaptation_steps,
    verify_checkpoint,
)

RUN_CONTRACT = "niblit.foundry.run/2"
DEFAULT_CHECKPOINT_ROOT = str(Path(__file__).resolve().parents[2] / "runtime-state" / "foundry" / "checkpoints")
HELD_OUT_FRACTION = 0.2
REPO_ROOT = Path(__file__).resolve().parents[2]
SOURCE_FILES = (
    "modules/model_foundry/gradients.py",
    "modules/model_foundry/runner.py",
    "modules/model_foundry/evaluation.py",
    "modules/model_foundry/dataset.py",
    "modules/native_llm/model.py",
    "modules/native_llm/training.py",
)


class FoundryRunError(RuntimeError):
    """Raised when a run cannot start, or cannot be trusted when it stops."""


def _git(*args: str) -> str:
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=20,
        )
    except Exception as exc:  # git absent is not a run failure
        return f"git_unavailable:{type(exc).__name__}"
    if result.returncode != 0:
        return ""
    return result.stdout.strip()


def source_identity() -> Dict[str, Any]:
    """Which code produced this run, including uncommitted work.

    A commit alone is not enough on a dirty tree, so this also hashes the files
    that actually decide the result.
    """
    digests: Dict[str, str] = {}
    for relative in SOURCE_FILES:
        path = REPO_ROOT / relative
        if path.is_file():
            digests[relative] = sha256_file(path)
    combined = hashlib.sha256()
    for name in sorted(digests):
        combined.update(name.encode("utf-8"))
        combined.update(digests[name].encode("ascii"))
    dirty = _git("status", "--porcelain")
    return {
        "commit": _git("rev-parse", "--short", "HEAD"),
        "branch": _git("rev-parse", "--abbrev-ref", "HEAD"),
        "dirty": bool(dirty) if not dirty.startswith("git_unavailable") else None,
        "dirty_entries": len([line for line in dirty.splitlines() if line.strip()]) if dirty and not dirty.startswith("git_unavailable") else 0,
        "source_fingerprint": combined.hexdigest(),
        "source_files": digests,
    }


def _environment() -> Dict[str, Any]:
    try:
        import numpy

        numpy_version = numpy.__version__
    except Exception:  # pragma: no cover
        numpy_version = "unknown"
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": sys.version.split()[0],
        "numpy": numpy_version,
        "cpu_count": os.cpu_count(),
        "backend": "numpy-cpu",
        "note": "no GPU backend is used for training on this host",
    }


def _checkpoint_sha256(directory: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        digest.update(path.relative_to(directory).as_posix().encode("utf-8"))
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _split_records(records: List[Dict[str, Any]]) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Hold out the tail of the file, at least one record and at most one fifth."""
    if len(records) < 2:
        return records, records
    count = max(1, int(len(records) * HELD_OUT_FRACTION))
    count = min(count, len(records) - 1)
    return records[:-count], records[-count:]


def run_experiment(
    *,
    dataset_path: str | Path,
    steps: int = 8,
    seed: int = 7,
    domain: str = "general",
    config: Optional[TrainingConfig] = None,
    store: Optional[ExperimentStore] = None,
    dataset_manifest_path: str | Path | None = None,
    checkpoint_root: str | Path | None = None,
    model_id: str = "niblit-native",
    trainer: str = "model_foundry",
    held_out_path: str | Path | None = None,
    rounds: int = 1,
) -> ExperimentRecord:
    """Run one bounded experiment and return its persisted record."""
    started = time.time()
    dataset = Path(dataset_path)
    if not dataset.is_file():
        raise FoundryRunError(f"dataset not found: {dataset}")
    if not dataset.stat().st_size:
        raise FoundryRunError(f"dataset is empty: {dataset}")
    if steps <= 0:
        raise FoundryRunError("steps must be positive")
    if rounds <= 0:
        raise FoundryRunError("rounds must be positive")

    active_store = store or ExperimentStore()
    training_config = config or TrainingConfig.from_dict(
        {"learning_rate": 0.01, "max_steps_per_call": max(1, int(steps))}
    )
    parameters = build_parameters(seed=seed)
    records = read_records(dataset)
    external_held_out = Path(held_out_path) if held_out_path else None
    if external_held_out is not None:
        if not external_held_out.is_file():
            raise FoundryRunError(f"held-out file not found: {external_held_out}")
        if sha256_file(external_held_out) == sha256_file(dataset):
            raise FoundryRunError(
                "held-out file is the training file; that comparison would be leakage"
            )
        train_records = records
        held_records = read_records(external_held_out)
    else:
        train_records, held_records = _split_records(records)

    train_samples = [
        tokens
        for tokens in (tokenise(sample_text(record), parameters.config) for record in train_records)
        if len(tokens) >= 2
    ]
    if not train_samples:
        raise FoundryRunError("dataset has no usable training sample with two tokens or more")

    manifest_path = Path(dataset_manifest_path) if dataset_manifest_path else None
    if manifest_path is not None and not manifest_path.is_file():
        raise FoundryRunError(f"dataset manifest not found: {manifest_path}")

    run_id = f"foundry-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:8]}"
    root = Path(checkpoint_root or os.environ.get("NIBLIT_FOUNDRY_CHECKPOINTS", DEFAULT_CHECKPOINT_ROOT)) / run_id
    baseline_dir = root / "baseline"
    result_dir = root / "result"
    root.mkdir(parents=True, exist_ok=True)

    train_path = root / "train.jsonl"
    held_path = root / "heldout.jsonl"
    train_path.write_text(
        "\n".join(json.dumps(record, sort_keys=True) for record in train_records) + "\n",
        encoding="utf-8",
    )
    held_path.write_text(
        "\n".join(json.dumps(record, sort_keys=True) for record in held_records) + "\n",
        encoding="utf-8",
    )

    record = ExperimentRecord(
        run_id=run_id,
        state="running",
        created_at=started,
        base_model_id=model_id,
        base_fingerprint=parameters.fingerprint(),
        dataset_path=str(dataset),
        dataset_sha256=sha256_file(dataset),
        dataset_manifest_path=str(manifest_path) if manifest_path else "",
        dataset_manifest_sha256=sha256_file(manifest_path) if manifest_path else "",
        config={
            "contract": RUN_CONTRACT,
            "seed": int(seed),
            "domain": domain,
            "requested_steps": int(steps),
            "rounds": int(rounds),
            "step_ceiling_per_round": int(MAX_STEPS_PER_CALL),
            "trainer_config": training_config.to_dict(),
            "training_samples": len(train_samples),
            "held_out_samples": len(held_records),
            "split": {
                "held_out_fraction": HELD_OUT_FRACTION,
                "train_path": str(train_path),
                "held_out_path": str(held_path),
                "train_sha256": sha256_file(train_path),
                "held_out_sha256": sha256_file(held_path),
                "held_out_source": "external_file" if external_held_out else "internal_split",
                "external_held_out": str(external_held_out) if external_held_out else "",
            },
        },
        environment=_environment(),
        objective=describe_objective(),
        source=source_identity(),
        trainer=trainer,
    )
    active_store.create(record)

    try:
        parameters.save(baseline_dir)
        cursor = {"n": 0}

        def step_source(_: int) -> Any:
            tokens = train_samples[cursor["n"] % len(train_samples)]
            cursor["n"] += 1
            return next_token_objective(parameters, tokens, domain=domain)

        # One batch is capped by the training contract. A longer run is several
        # bounded batches over the same parameters, never one unbounded call.
        trajectory: list[float] = []
        completed = 0
        report = None
        for _round in range(rounds):
            report = run_adaptation_steps(
                parameters,
                step_source,
                steps=min(steps, MAX_STEPS_PER_CALL),
                config=training_config,
                checkpoint_dir=baseline_dir,
            )
            trajectory.extend(float(value) for value in report.loss_trajectory)
            completed += int(report.completed_steps)
            if not report.changed:
                break
        if report is None:  # pragma: no cover
            raise FoundryRunError("no training round ran")
        parameters.save(result_dir)
        verification = verify_checkpoint(result_dir)

        evaluation = evaluate_candidate(
            base_checkpoint=baseline_dir,
            candidate_checkpoint=result_dir,
            held_out_path=external_held_out or held_path,
            training_dataset_path=train_path,
            domain=domain,
        )
        # Backwards-compatible keys from the first protocol.
        evaluation["checkpoint_verified"] = bool(verification.get("intact"))
        evaluation["held_out_loss_before"] = evaluation.get("base_loss")
        evaluation["held_out_loss_after"] = evaluation.get("candidate_loss")
        evaluation["improved"] = evaluation.get("verdict") == "candidate_improved"
        evaluation["checkpoint_report"] = verification
        evaluation["protocol_version"] = EVALUATION_PROTOCOL

        artifact = {
            "checkpoint_dir": str(result_dir),
            "checkpoint_sha256": _checkpoint_sha256(result_dir),
            "baseline_dir": str(baseline_dir),
            "baseline_sha256": _checkpoint_sha256(baseline_dir),
            "retention": "local",
            "exists_at_record_time": result_dir.is_dir(),
        }

        return active_store.finish(
            run_id,
            state="completed",
            steps=int(completed),
            loss_trajectory=trajectory,
            fingerprint_after=report.final_fingerprint,
            checkpoint_dir=str(result_dir),
            checkpoint_sha256=artifact["checkpoint_sha256"],
            evaluation=evaluation,
            detail=f"{completed} steps in {rounds} bounded rounds, changed={report.changed}, verdict={evaluation.get('verdict')}",
            duration_seconds=time.time() - started,
            artifact=artifact,
        )
    except Exception as exc:
        try:
            active_store.finish(
                run_id,
                state="failed",
                steps=0,
                loss_trajectory=[],
                fingerprint_after="",
                checkpoint_dir=str(result_dir),
                checkpoint_sha256="",
                evaluation={"state": "not_run", "reason": type(exc).__name__},
                detail=str(exc)[:400],
                duration_seconds=time.time() - started,
                artifact={"checkpoint_dir": str(result_dir), "retention": "failed_run"},
            )
        except ExperimentStoreError:
            pass
        raise
