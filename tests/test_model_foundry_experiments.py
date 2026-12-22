"""Tests for the Model Foundry: the objective, the record, and one full run."""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from modules.model_foundry import (
    ExperimentRecord,
    ExperimentStore,
    ExperimentStoreError,
    describe_objective,
    next_token_objective,
    run_experiment,
)
from modules.native_llm.model import build_parameters
from modules.native_llm.training import apply_update

TOKENS = [11, 42, 7, 300, 5]


def _record(run_id: str = "foundry-test-1") -> ExperimentRecord:
    return ExperimentRecord(
        run_id=run_id,
        state="running",
        created_at=1.0,
        base_model_id="niblit-native",
        base_fingerprint="a" * 64,
        dataset_path="dataset.jsonl",
        dataset_sha256="b" * 64,
        config={"requested_steps": 4},
        environment={"backend": "numpy-cpu"},
        objective=describe_objective(),
    )


# ── the objective ────────────────────────────────────────────────────────────
def test_objective_gradient_matches_finite_difference():
    parameters = build_parameters(seed=11)
    loss, gradients = next_token_objective(parameters, TOKENS)
    assert np.isfinite(loss) and loss > 0.0

    weight = parameters.weights.get("lm_head.weight")
    analytic = gradients["lm_head.weight"]
    assert analytic.shape == weight.shape

    epsilon = 1e-6
    for row, column in ((3, 0), (900, 17)):
        original = float(weight[row, column])

        perturbed = weight.copy()
        perturbed[row, column] = original + epsilon
        parameters.weights.put("lm_head.weight", perturbed, dtype="float32")
        plus, _ = next_token_objective(parameters, TOKENS)

        perturbed = weight.copy()
        perturbed[row, column] = original - epsilon
        parameters.weights.put("lm_head.weight", perturbed, dtype="float32")
        minus, _ = next_token_objective(parameters, TOKENS)

        parameters.weights.put("lm_head.weight", weight, dtype="float32")
        numeric = (plus - minus) / (2 * epsilon)
        assert numeric == pytest.approx(float(analytic[row, column]), rel=2e-4, abs=2e-5)


def test_objective_step_lowers_loss_on_the_same_sample():
    parameters = build_parameters(seed=5)
    before, gradients = next_token_objective(parameters, TOKENS)
    update = apply_update(parameters, gradients, learning_rate=0.05)
    assert update.applied, "no tensor was updated"
    after, _ = next_token_objective(parameters, TOKENS)
    assert after < before


def test_objective_refuses_a_single_token_sample():
    parameters = build_parameters(seed=3)
    with pytest.raises(ValueError):
        next_token_objective(parameters, [7])


def test_objective_states_its_own_scope():
    described = describe_objective()
    assert "lm_head.weight" in described["differentiated"]
    assert described["not_differentiated"]
    assert "not a full fine-tune" in described["honest_scope"]


# ── the record ───────────────────────────────────────────────────────────────
def test_store_round_trip(tmp_path: Path):
    store = ExperimentStore(tmp_path / "experiments.db")
    store.create(_record())
    finished = store.finish(
        "foundry-test-1",
        state="completed",
        steps=4,
        loss_trajectory=[9.0, 8.5, 8.0, 7.5],
        fingerprint_after="c" * 64,
        checkpoint_dir="ckpt",
        checkpoint_sha256="d" * 64,
        evaluation={"improved": True},
        detail="4 steps",
    )
    assert finished.state == "completed"
    assert finished.steps == 4
    assert finished.loss_first == 9.0 and finished.loss_last == 7.5
    assert finished.approval_state == "not_requested"
    assert finished.deploy_state == "not_deployed"
    assert store.get("foundry-test-1").checkpoint_sha256 == "d" * 64
    assert [event["event"] for event in store.events("foundry-test-1")] == [
        "created",
        "completed",
    ]


def test_store_refuses_a_second_write_for_one_run(tmp_path: Path):
    store = ExperimentStore(tmp_path / "experiments.db")
    store.create(_record())
    with pytest.raises(ExperimentStoreError):
        store.create(_record())
    store.finish(
        "foundry-test-1",
        state="completed",
        steps=1,
        loss_trajectory=[1.0],
        fingerprint_after="c" * 64,
        checkpoint_dir="ckpt",
        checkpoint_sha256="d" * 64,
        evaluation={},
    )
    with pytest.raises(ExperimentStoreError):
        store.finish(
            "foundry-test-1",
            state="failed",
            steps=0,
            loss_trajectory=[],
            fingerprint_after="",
            checkpoint_dir="ckpt",
            checkpoint_sha256="",
            evaluation={},
        )


def test_store_refuses_a_run_created_already_approved(tmp_path: Path):
    store = ExperimentStore(tmp_path / "experiments.db")
    record = _record()
    record.approval_state = "approved"
    with pytest.raises(ExperimentStoreError):
        store.create(record)


def test_trainer_cannot_approve_its_own_run(tmp_path: Path):
    store = ExperimentStore(tmp_path / "experiments.db")
    store.create(_record())
    store.finish(
        "foundry-test-1",
        state="completed",
        steps=1,
        loss_trajectory=[1.0],
        fingerprint_after="c" * 64,
        checkpoint_dir="ckpt",
        checkpoint_sha256="d" * 64,
        evaluation={},
    )
    with pytest.raises(ExperimentStoreError):
        store.approve("foundry-test-1", approver="model_foundry", decision="approved")
    approved = store.approve("foundry-test-1", approver="riyaad", decision="approved")
    assert approved.approval_state == "approved"
    assert approved.deploy_state == "not_deployed", "approval must not deploy anything"


def test_only_a_completed_run_can_be_approved(tmp_path: Path):
    store = ExperimentStore(tmp_path / "experiments.db")
    store.create(_record())
    with pytest.raises(ExperimentStoreError):
        store.approve("foundry-test-1", approver="riyaad", decision="approved")


# ── one full run ─────────────────────────────────────────────────────────────
def test_full_run_writes_a_verifiable_record(tmp_path: Path):
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(
        "\n".join(
            json.dumps({"text": text})
            for text in (
                "the observer terminal never sends an order",
                "a stop loss limits the damage of one bad trade",
                "memory keeps provenance for every stored fact",
            )
        ),
        encoding="utf-8",
    )
    store = ExperimentStore(tmp_path / "experiments.db")
    record = run_experiment(
        dataset_path=dataset,
        steps=4,
        store=store,
        checkpoint_root=tmp_path / "checkpoints",
    )

    assert record.state == "completed"
    assert record.steps == 4
    assert record.loss_trajectory and record.loss_first is not None
    assert record.base_fingerprint and record.fingerprint_after
    assert record.base_fingerprint != record.fingerprint_after
    assert record.dataset_sha256
    assert record.checkpoint_sha256
    assert Path(record.checkpoint_dir).is_dir()
    assert record.evaluation["checkpoint_verified"] is True
    assert "held_out_loss_before" in record.evaluation
    assert "held_out_loss_after" in record.evaluation
    assert record.objective["differentiated"] == ["lm_head.weight", "lm_head.bias"]
    assert record.environment["backend"] == "numpy-cpu"
    assert record.approval_state == "not_requested"
    assert record.deploy_state == "not_deployed"
    assert record.config["training_samples"] == 2


def test_full_run_is_reproducible(tmp_path: Path):
    dataset = tmp_path / "dataset.jsonl"
    dataset.write_text(
        "\n".join(
            json.dumps({"text": text})
            for text in ("alpha beta gamma", "delta epsilon zeta")
        ),
        encoding="utf-8",
    )
    first = run_experiment(
        dataset_path=dataset,
        steps=3,
        seed=21,
        store=ExperimentStore(tmp_path / "a" / "experiments.db"),
        checkpoint_root=tmp_path / "a" / "ckpt",
    )
    second = run_experiment(
        dataset_path=dataset,
        steps=3,
        seed=21,
        store=ExperimentStore(tmp_path / "b" / "experiments.db"),
        checkpoint_root=tmp_path / "b" / "ckpt",
    )
    assert first.base_fingerprint == second.base_fingerprint
    assert first.fingerprint_after == second.fingerprint_after
    assert first.loss_trajectory == second.loss_trajectory


def test_run_refuses_an_empty_dataset(tmp_path: Path):
    dataset = tmp_path / "empty.jsonl"
    dataset.write_text("", encoding="utf-8")
    with pytest.raises(Exception):
        run_experiment(
            dataset_path=dataset,
            steps=2,
            store=ExperimentStore(tmp_path / "experiments.db"),
            checkpoint_root=tmp_path / "ckpt",
        )

def test_abandon_closes_a_run_that_never_finished(tmp_path: Path):
    store = ExperimentStore(tmp_path / "abandon.db")
    store.create(_record("foundry-abandon-1"))
    closed = store.abandon("foundry-abandon-1", reason="the process was stopped")
    assert closed.state == "failed"
    assert closed.steps == 0
    assert closed.evaluation["verdict"] == "unavailable"
    assert "stopped" in closed.detail
    assert [event["event"] for event in store.events("foundry-abandon-1")] == [
        "created",
        "failed",
    ]


def test_a_finished_run_cannot_be_abandoned(tmp_path: Path):
    store = ExperimentStore(tmp_path / "abandon2.db")
    store.create(_record("foundry-abandon-2"))
    store.finish(
        "foundry-abandon-2",
        state="completed",
        steps=2,
        loss_trajectory=[3.0, 2.0],
        fingerprint_after="c" * 64,
        checkpoint_dir="ckpt",
        checkpoint_sha256="d" * 64,
        evaluation={"verdict": "candidate_improved"},
    )
    with pytest.raises(ExperimentStoreError):
        store.abandon("foundry-abandon-2")
