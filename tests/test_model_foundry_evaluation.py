"""Tests for the candidate-versus-base evaluation gate."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from modules.model_foundry import ExperimentStore, evaluate_candidate, run_experiment

TEXTS = (
    "a stop loss limits the damage of one bad trade",
    "the observer terminal only reads and never sends an order",
    "memory keeps provenance for every stored fact it writes",
    "one order a day is a hard limit on the live account",
    "the market desk shows a reviewed session before activation",
)


def _write(path: Path, texts=TEXTS) -> Path:
    path.write_text(
        "\n".join(json.dumps({"text": text}) for text in texts) + "\n",
        encoding="utf-8",
    )
    return path


def _run(tmp_path: Path, name: str, texts=TEXTS):
    dataset = _write(tmp_path / f"{name}.jsonl", texts)
    return run_experiment(
        dataset_path=dataset,
        steps=6,
        store=ExperimentStore(tmp_path / name / "experiments.db"),
        checkpoint_root=tmp_path / name / "ckpt",
    )


def test_run_records_a_real_split_and_a_verdict(tmp_path: Path):
    record = _run(tmp_path, "run1")
    evaluation = record.evaluation

    assert evaluation["protocol"].endswith("evaluation/1")
    assert evaluation["verdict"] in {
        "candidate_improved",
        "candidate_regressed",
        "inconclusive",
        "refused",
    }
    assert evaluation["samples"] == 1, "five records leave one held out"
    assert evaluation["preliminary"] is True
    assert evaluation["per_sample"] and "delta" in evaluation["per_sample"][0]
    assert evaluation["checkpoint_verified"] is True
    assert record.config["split"]["held_out_sha256"]
    assert Path(record.config["split"]["held_out_path"]).is_file()
    assert record.duration_seconds is not None and record.duration_seconds >= 0
    assert record.source["source_fingerprint"]
    assert record.artifact["checkpoint_sha256"].startswith(record.checkpoint_sha256[:16])


def test_evaluator_refuses_when_held_out_is_the_training_file(tmp_path: Path):
    record = _run(tmp_path, "run2")
    checkpoint = Path(record.checkpoint_dir)
    base = checkpoint.parent / "baseline"
    dataset = tmp_path / "run2.jsonl"

    result = evaluate_candidate(
        base_checkpoint=base,
        candidate_checkpoint=checkpoint,
        held_out_path=dataset,
        training_dataset_path=dataset,
    )
    assert result["verdict"] == "refused"
    assert result["reason"] == "held_out_overlaps_training"


def test_evaluator_refuses_an_empty_held_out_file(tmp_path: Path):
    record = _run(tmp_path, "run3")
    checkpoint = Path(record.checkpoint_dir)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")

    result = evaluate_candidate(
        base_checkpoint=checkpoint.parent / "baseline",
        candidate_checkpoint=checkpoint,
        held_out_path=empty,
    )
    assert result["verdict"] == "refused"
    assert result["reason"] == "held_out_empty"


def test_evaluator_refuses_a_missing_checkpoint(tmp_path: Path):
    record = _run(tmp_path, "run4")
    with pytest.raises(Exception):
        evaluate_candidate(
            base_checkpoint=tmp_path / "nowhere",
            candidate_checkpoint=record.checkpoint_dir,
            held_out_path=tmp_path / "run4.jsonl",
        )


def test_evaluator_is_deterministic(tmp_path: Path):
    record = _run(tmp_path, "run5")
    checkpoint = Path(record.checkpoint_dir)
    kwargs = {
        "base_checkpoint": checkpoint.parent / "baseline",
        "candidate_checkpoint": checkpoint,
        "held_out_path": tmp_path / "run5.jsonl",
    }
    first = evaluate_candidate(**kwargs)
    second = evaluate_candidate(**kwargs)
    assert first["delta"] == second["delta"]
    assert first["per_sample"] == second["per_sample"]


def test_verdict_is_inconclusive_below_the_credible_sample_count(tmp_path: Path):
    record = _run(tmp_path, "run6")
    evaluation = record.evaluation
    assert evaluation["preliminary"] is True
    assert "below" in evaluation["reason"] or evaluation["samples"] >= 30

def test_external_held_out_file_is_used_and_reported(tmp_path: Path):
    dataset = _write(tmp_path / "train.jsonl")
    held_out = _write(
        tmp_path / "heldout.jsonl",
        (
            "a governed approval is single use and bound to one action",
            "the queue on disk is what every agent reads first",
            "a refused comparison is neither a pass nor a fail",
        ),
    )
    record = run_experiment(
        dataset_path=dataset,
        steps=4,
        store=ExperimentStore(tmp_path / "ext" / "experiments.db"),
        checkpoint_root=tmp_path / "ext" / "ckpt",
        held_out_path=held_out,
    )
    evaluation = record.evaluation
    assert record.config["split"]["held_out_source"] == "external_file"
    assert evaluation["samples"] == 3
    assert evaluation["held_out"]["bytes_sha256"]
    assert evaluation["verdict"] != "refused"


def test_external_held_out_cannot_be_the_training_file(tmp_path: Path):
    dataset = _write(tmp_path / "same.jsonl")
    with pytest.raises(Exception):
        run_experiment(
            dataset_path=dataset,
            steps=2,
            store=ExperimentStore(tmp_path / "same" / "experiments.db"),
            checkpoint_root=tmp_path / "same" / "ckpt",
            held_out_path=dataset,
        )