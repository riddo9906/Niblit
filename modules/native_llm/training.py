"""Bounded loss, gradient and adaptation diagnostics for the native LLM.

This module is a diagnostics and adaptation layer, not a training framework:

* every loss is length-validated and finite-checked before it is reported;
* the gradient helpers are pure functions over arrays, so the caller decides
  what a "gradient" means and where it came from;
* :func:`apply_update` is the only mutating entry point. It refuses bias and
  norm blocks (they are immutable, separately audited calibration state),
  clips the global gradient norm, and re-records each tensor's SHA-256 through
  :meth:`WeightStore.put` so integrity metadata cannot drift from the values it
  describes.

Nothing here touches ``niblit_memory.json``, ``memory_intel`` or broker state;
adaptation is local to one :class:`NativeParameterSet`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .model import NativeParameterSet, build_parameter_specs, default_config_path
from .parameters import PARTITION_CONTRACT, partition_parameter_counts, summarize_parameter_counts

TRAINING_CONTRACT = "niblit.native-training/1"
DEFAULT_LEARNING_RATE = 0.01
MAX_GRADIENT_NORM = 5.0
DEFAULT_TEMPERATURE = 0.07
# Hard ceiling for one adaptation call. ``steps_per_call`` is the caller's
# default budget and ``max_steps_per_call`` the configured ceiling; neither may
# exceed this constant, so a single request can never become an unbounded loop.
MAX_STEPS_PER_CALL = 16


@dataclass(frozen=True)
class TrainingConfig:
    """Bounded adaptation settings, mirrored in the architecture config file."""

    contract: str = TRAINING_CONTRACT
    learning_rate: float = DEFAULT_LEARNING_RATE
    max_gradient_norm: float = MAX_GRADIENT_NORM
    steps_per_call: int = 1
    max_steps_per_call: int = MAX_STEPS_PER_CALL
    temperature: float = DEFAULT_TEMPERATURE
    frozen_roles: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not math.isfinite(self.learning_rate) or self.learning_rate <= 0.0:
            raise ValueError("learning_rate must be a finite positive number")
        if not math.isfinite(self.max_gradient_norm) or self.max_gradient_norm <= 0.0:
            raise ValueError("max_gradient_norm must be a finite positive number")
        if (
            not isinstance(self.steps_per_call, int)
            or isinstance(self.steps_per_call, bool)
            or self.steps_per_call < 1
        ):
            raise ValueError("steps_per_call must be a positive integer")
        if (
            not isinstance(self.max_steps_per_call, int)
            or isinstance(self.max_steps_per_call, bool)
            or self.max_steps_per_call < 1
        ):
            raise ValueError("max_steps_per_call must be a positive integer")
        if self.steps_per_call > self.max_steps_per_call:
            raise ValueError("steps_per_call must not exceed max_steps_per_call")
        if not math.isfinite(self.temperature) or self.temperature <= 0.0:
            raise ValueError("temperature must be a finite positive number")

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "TrainingConfig":
        block: Mapping[str, Any] = payload
        if isinstance(payload, Mapping) and isinstance(payload.get("training"), Mapping):
            block = payload["training"]
        return cls(
            learning_rate=float(block.get("learning_rate", DEFAULT_LEARNING_RATE)),
            max_gradient_norm=float(block.get("max_gradient_norm", MAX_GRADIENT_NORM)),
            steps_per_call=int(block.get("steps_per_call", 1)),
            max_steps_per_call=int(block.get("max_steps_per_call", MAX_STEPS_PER_CALL)),
            temperature=float(block.get("temperature", DEFAULT_TEMPERATURE)),
            frozen_roles=tuple(str(role) for role in (block.get("frozen_roles") or ())),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract": self.contract,
            "learning_rate": self.learning_rate,
            "max_gradient_norm": self.max_gradient_norm,
            "steps_per_call": self.steps_per_call,
            "max_steps_per_call": self.max_steps_per_call,
            "temperature": self.temperature,
            "frozen_roles": list(self.frozen_roles),
        }


def default_training_config(path: str | Path | None = None) -> TrainingConfig:
    """Load the ``training`` block; fall back to defaults when unreadable.

    Adaptation must not become unavailable because an optional config file is
    missing or malformed; the fallback is deterministic and reported as such by
    the caller comparing against :class:`TrainingConfig` defaults.
    """
    target = Path(path) if path is not None else Path(default_config_path())
    if not target.is_file():
        return TrainingConfig()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return TrainingConfig()
    if not isinstance(payload, Mapping):
        return TrainingConfig()
    return TrainingConfig.from_dict(payload)


@dataclass(frozen=True)
class LossReport:
    """One finite, length-validated loss value."""

    kind: str
    value: float
    samples: int
    finite: bool = True

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "value": round(self.value, 9),
            "samples": self.samples,
            "finite": self.finite,
        }


@dataclass(frozen=True)
class ClipReport:
    """Outcome of global-norm gradient clipping."""

    original_norm: float
    applied_norm: float
    scale: float
    clipped: bool
    tensors: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "original_norm": round(self.original_norm, 9),
            "applied_norm": round(self.applied_norm, 9),
            "scale": round(self.scale, 9),
            "clipped": self.clipped,
            "tensors": self.tensors,
        }


@dataclass(frozen=True)
class UpdateReport:
    """What one bounded SGD step actually changed."""

    contract: str
    applied: Tuple[str, ...]
    skipped_frozen: Tuple[str, ...]
    skipped_non_weight: Tuple[str, ...]
    skipped_unknown: Tuple[str, ...]
    learning_rate: float
    clip: ClipReport
    before_fingerprint: str
    after_fingerprint: str

    @property
    def changed(self) -> bool:
        return self.before_fingerprint != self.after_fingerprint

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract": self.contract,
            "applied": list(self.applied),
            "skipped_frozen": list(self.skipped_frozen),
            "skipped_non_weight": list(self.skipped_non_weight),
            "skipped_unknown": list(self.skipped_unknown),
            "learning_rate": self.learning_rate,
            "clip": self.clip.to_dict(),
            "before_fingerprint": self.before_fingerprint,
            "after_fingerprint": self.after_fingerprint,
            "changed": self.changed,
        }


def _finite_array(values: Any, label: str) -> np.ndarray:
    array = np.asarray(values, dtype="float64")
    if array.size == 0:
        raise ValueError(f"{label} must not be empty")
    if not np.all(np.isfinite(array)):
        raise ValueError(f"non-finite value in {label}")
    return array


def _unit(vector: Any, label: str) -> np.ndarray:
    array = _finite_array(vector, label).reshape(-1)
    norm = float(np.linalg.norm(array))
    if not math.isfinite(norm) or norm <= 0.0:
        raise ValueError(f"{label} must have a non-zero finite norm")
    return array / norm


def mse_loss(predictions: Any, targets: Any) -> LossReport:
    """Mean-squared error over two equal-shaped finite arrays."""
    predicted = _finite_array(predictions, "predictions")
    expected = _finite_array(targets, "targets")
    if predicted.shape != expected.shape:
        raise ValueError("predictions and targets must have the same shape")
    loss = float(np.mean(np.square(predicted - expected)))
    if not math.isfinite(loss):
        raise FloatingPointError("non-finite MSE")
    return LossReport(kind="mse", value=loss, samples=int(predicted.size))


def cross_entropy_loss(logits: Any, target_index: int) -> LossReport:
    """Numerically stable softmax cross-entropy for one target class."""
    values = _finite_array(logits, "logits").reshape(-1)
    index = int(target_index)
    if index < 0 or index >= values.size:
        raise ValueError("target_index outside the logit range")
    shifted = values - float(np.max(values))
    log_sum_exp = float(np.log(np.sum(np.exp(shifted))))
    loss = float(log_sum_exp - shifted[index])
    if not math.isfinite(loss):
        raise FloatingPointError("non-finite cross-entropy")
    return LossReport(kind="cross_entropy", value=loss, samples=1)


def contrastive_loss(
    anchor: Any,
    candidates: Any,
    *,
    target_index: int = 0,
    temperature: float = DEFAULT_TEMPERATURE,
) -> LossReport:
    """InfoNCE-style loss over L2-normalised candidates with a bounded temperature.

    ``candidates`` is one vector or a stack of vectors; ``target_index`` selects
    the positive. A zero-norm vector is refused rather than silently producing a
    meaningless cosine similarity.
    """
    if not math.isfinite(temperature) or temperature <= 0.0:
        raise ValueError("temperature must be a finite positive number")
    rows = np.atleast_2d(_finite_array(candidates, "candidates"))
    query = _unit(anchor, "anchor")
    if rows.shape[1] != query.size:
        raise ValueError("anchor and candidates must share a dimension")
    index = int(target_index)
    if index < 0 or index >= rows.shape[0]:
        raise ValueError("target_index outside the candidate range")
    norms = np.linalg.norm(rows, axis=1)
    if not np.all(np.isfinite(norms)) or np.any(norms <= 0.0):
        raise ValueError("every candidate must have a non-zero finite norm")
    logits = ((rows / norms[:, None]) @ query) / float(temperature)
    shifted = logits - float(np.max(logits))
    log_sum_exp = float(np.log(np.sum(np.exp(shifted))))
    loss = float(log_sum_exp - shifted[index])
    if not math.isfinite(loss):
        raise FloatingPointError("non-finite contrastive loss")
    return LossReport(kind="contrastive", value=loss, samples=int(rows.shape[0]))


def gradient_norm(gradients: Mapping[str, Any]) -> float:
    """Global L2 norm across every tensor in *gradients*."""
    total = 0.0
    for name, value in gradients.items():
        array = _finite_array(value, f"gradient {name!r}")
        total += float(np.sum(np.square(array)))
    norm = math.sqrt(total)
    if not math.isfinite(norm):
        raise FloatingPointError("non-finite gradient norm")
    return norm


def clip_gradients(
    gradients: Mapping[str, Any],
    max_norm: float = MAX_GRADIENT_NORM,
) -> Tuple[Dict[str, np.ndarray], ClipReport]:
    """Scale gradients so the global L2 norm does not exceed ``max_norm``."""
    if not math.isfinite(max_norm) or max_norm <= 0.0:
        raise ValueError("max_norm must be a finite positive number")
    cleaned = {
        name: _finite_array(value, f"gradient {name!r}")
        for name, value in gradients.items()
    }
    total = math.sqrt(sum(float(np.sum(np.square(array))) for array in cleaned.values()))
    scale = 1.0 if total == 0.0 or total <= float(max_norm) else float(max_norm) / total
    clipped = {name: (array * scale).astype("float64") for name, array in cleaned.items()}
    return clipped, ClipReport(
        original_norm=total,
        applied_norm=total * scale,
        scale=scale,
        clipped=scale < 1.0,
        tensors=len(clipped),
    )


def frozen_parameter_names(
    parameters: NativeParameterSet,
    roles: Sequence[str] = (),
) -> Tuple[str, ...]:
    """Resolve role names (``"embedding"``, ``"lm_head"`` …) to parameter names."""
    if not roles:
        return ()
    wanted = frozenset(str(role) for role in roles)
    specs = build_parameter_specs(parameters.config)
    return tuple(spec.name for spec in specs if spec.role in wanted)


def parameter_norm_audit(parameters: NativeParameterSet) -> Dict[str, Any]:
    """Per-role weight norms, parameter counts and the checkpoint identity."""
    specs = build_parameter_specs(parameters.config)
    role_of = {spec.name: spec.role or "unassigned" for spec in specs}
    store = parameters.weights
    by_role_sq: Dict[str, float] = {}
    total_sq = 0.0
    largest_name = ""
    largest_norm = 0.0
    for name in store.records():
        tensor = np.asarray(store.get(name), dtype="float64")
        norm = float(np.linalg.norm(tensor))
        if not math.isfinite(norm):
            raise FloatingPointError(f"non-finite norm for {name!r}")
        total_sq += norm * norm
        role = role_of.get(name, "unassigned")
        by_role_sq[role] = by_role_sq.get(role, 0.0) + norm * norm
        if norm > largest_norm:
            largest_name, largest_norm = name, norm
    return {
        "contract": TRAINING_CONTRACT,
        "model_id": parameters.config.model_id,
        "fingerprint": parameters.fingerprint(),
        "weight_digest": store.digest(),
        "total_norm": round(math.sqrt(total_sq), 9),
        "by_role": {
            role: round(math.sqrt(value), 9) for role, value in sorted(by_role_sq.items())
        },
        "largest_tensor": {"name": largest_name, "l2_norm": round(largest_norm, 9)},
        "parameters": summarize_parameter_counts(specs),
        "bias_blocks": len(parameters.biases),
        "routing": parameters.routing.inspect(),
    }


def apply_update(
    parameters: NativeParameterSet,
    gradients: Mapping[str, Any],
    *,
    learning_rate: float = DEFAULT_LEARNING_RATE,
    max_norm: float = MAX_GRADIENT_NORM,
    frozen: Sequence[str] = (),
) -> UpdateReport:
    """One bounded SGD step over weight tensors only.

    Bias and norm blocks are intentionally out of reach: they are immutable,
    separately audited calibration state (``RoutingBiasTable.set`` is the one
    path that can change a routing offset). Every applied tensor is written back
    through :meth:`WeightStore.put`, which recomputes its SHA-256 and rejects a
    non-finite result, so a step can never leave the store self-inconsistent.
    """
    if not math.isfinite(learning_rate) or learning_rate <= 0.0:
        raise ValueError("learning_rate must be a finite positive number")
    specs = build_parameter_specs(parameters.config)
    spec_by_name = {spec.name: spec for spec in specs}
    store = parameters.weights
    known = set(store.records())
    frozen_names = frozenset(str(name) for name in frozen)

    eligible: Dict[str, Any] = {}
    skipped_frozen: list[str] = []
    skipped_non_weight: list[str] = []
    skipped_unknown: list[str] = []
    for name, gradient in gradients.items():
        if name not in known:
            spec = spec_by_name.get(name)
            if spec is None:
                skipped_unknown.append(name)
            else:
                skipped_non_weight.append(name)
            continue
        if name in frozen_names or not spec_by_name[name].trainable:
            skipped_frozen.append(name)
            continue
        eligible[name] = gradient

    clipped, clip_report = clip_gradients(eligible, max_norm)
    before = parameters.fingerprint()
    applied: list[str] = []
    for name in sorted(clipped):
        current = store.get(name)
        gradient = np.asarray(clipped[name], dtype="float64")
        if gradient.shape != current.shape:
            raise ValueError(
                f"gradient shape {gradient.shape} does not match weight "
                f"{current.shape} for {name!r}"
            )
        updated = np.asarray(current, dtype="float64") - float(learning_rate) * gradient
        store.put(name, updated.astype("float32"), dtype="float32")
        applied.append(name)
    after = parameters.fingerprint()
    return UpdateReport(
        contract=TRAINING_CONTRACT,
        applied=tuple(applied),
        skipped_frozen=tuple(sorted(skipped_frozen)),
        skipped_non_weight=tuple(sorted(skipped_non_weight)),
        skipped_unknown=tuple(sorted(skipped_unknown)),
        learning_rate=float(learning_rate),
        clip=clip_report,
        before_fingerprint=before,
        after_fingerprint=after,
    )


@dataclass(frozen=True)
class StepGradients:
    """One caller-supplied adaptation sample: a loss and its gradients."""

    loss: Any
    gradients: Mapping[str, Any]


@dataclass(frozen=True)
class AdaptationStepSummary:
    """Audit record for one completed step inside :func:`run_adaptation_steps`."""

    step: int
    loss: float
    grad_norm_before: float
    grad_norm_after: float
    before_fingerprint: str
    after_fingerprint: str
    applied: Tuple[str, ...]

    @property
    def changed(self) -> bool:
        return self.before_fingerprint != self.after_fingerprint

    def to_dict(self) -> Dict[str, Any]:
        return {
            "step": self.step,
            "loss": round(self.loss, 9),
            "grad_norm_before": round(self.grad_norm_before, 9),
            "grad_norm_after": round(self.grad_norm_after, 9),
            "before_fingerprint": self.before_fingerprint,
            "after_fingerprint": self.after_fingerprint,
            "applied": list(self.applied),
            "changed": self.changed,
        }


@dataclass(frozen=True)
class AdaptationReport:
    """Bounded trajectory of one adaptation call, plus an optional checkpoint audit."""

    contract: str
    requested_steps: int
    completed_steps: int
    history: Tuple[AdaptationStepSummary, ...]
    initial_fingerprint: str
    final_fingerprint: str
    initial_partition: Optional[Dict[str, int]] = None
    final_partition: Optional[Dict[str, int]] = None
    rollback_policy: str = "restore_initial_parameters_on_error"
    rollback_applied: bool = False
    checkpoint: Optional[Dict[str, Any]] = None

    @property
    def changed(self) -> bool:
        return self.initial_fingerprint != self.final_fingerprint

    @property
    def loss_trajectory(self) -> Tuple[float, ...]:
        return tuple(step.loss for step in self.history)

    @property
    def initial_loss(self) -> Optional[float]:
        return self.history[0].loss if self.history else None

    @property
    def final_loss(self) -> Optional[float]:
        return self.history[-1].loss if self.history else None

    @property
    def mean_loss(self) -> Optional[float]:
        if not self.history:
            return None
        return sum(step.loss for step in self.history) / len(self.history)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract": self.contract,
            "requested_steps": self.requested_steps,
            "completed_steps": self.completed_steps,
            "loss_trajectory": [round(value, 9) for value in self.loss_trajectory],
            "initial_loss": None if self.initial_loss is None else round(self.initial_loss, 9),
            "final_loss": None if self.final_loss is None else round(self.final_loss, 9),
            "mean_loss": None if self.mean_loss is None else round(self.mean_loss, 9),
            "initial_fingerprint": self.initial_fingerprint,
            "final_fingerprint": self.final_fingerprint,
            "changed": self.changed,
            "steps": [step.to_dict() for step in self.history],
            "parameter_partition": {
                "contract": PARTITION_CONTRACT,
                "before": dict(self.initial_partition or {}),
                "after": dict(self.final_partition or {}),
            },
            "rollback": {
                "policy": self.rollback_policy,
                "applied": self.rollback_applied,
            },
            "checkpoint": dict(self.checkpoint) if self.checkpoint else None,
        }


def _step_result(raw: Any, index: int) -> StepGradients:
    """Normalise the accepted ``step_fn`` return shapes."""
    if isinstance(raw, StepGradients):
        return raw
    if isinstance(raw, tuple) and len(raw) == 2:
        return StepGradients(loss=raw[0], gradients=raw[1])
    if isinstance(raw, Mapping) and "loss" in raw and "gradients" in raw:
        return StepGradients(loss=raw["loss"], gradients=raw["gradients"])
    raise TypeError(
        f"step_fn({index}) must return (loss, gradients), a StepGradients or a "
        "mapping with 'loss' and 'gradients'"
    )


def _loss_value(raw: Any, index: int) -> float:
    if isinstance(raw, LossReport):
        value = float(raw.value)
    else:
        try:
            value = float(raw)
        except (TypeError, ValueError):
            raise TypeError(f"step {index} loss must be numeric") from None
    if not math.isfinite(value):
        raise FloatingPointError(f"non-finite loss at step {index}")
    return value


def run_adaptation_steps(
    parameters: NativeParameterSet,
    step_fn: Callable[[int], Any],
    *,
    steps: Optional[int] = None,
    config: Optional[TrainingConfig] = None,
    frozen: Sequence[str] = (),
    checkpoint_dir: str | Path | None = None,
) -> AdaptationReport:
    """Run at most ``config.max_steps_per_call`` bounded SGD steps.

    ``step_fn(index)`` supplies one sample per step as ``(loss, gradients)``, a
    :class:`StepGradients`, or a mapping with those keys. Gradients go through
    :func:`apply_update`, so the configured norm clip and the immutable
    bias/norm boundary apply to every step, not just the first.

    ``steps`` defaults to ``config.steps_per_call`` and is refused above the
    hard ceiling, so one call cannot become an unbounded training loop.

    Any exception, invalid checkpoint, or out-of-contract mutation restores
    the complete pre-call weight and routing snapshots before the exception is
    re-raised. Parameter partitions are captured before and after each successful
    batch so telemetry can prove the declared architecture stayed constant. When a checkpoint directory is given, tensors are re-verified after the trajectory and the audit is attached to the report.
    """
    active = config or TrainingConfig()
    requested = active.steps_per_call if steps is None else steps
    if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
        raise ValueError("steps must be a positive integer")
    ceiling = min(int(active.max_steps_per_call), MAX_STEPS_PER_CALL)
    if requested > ceiling:
        raise ValueError(f"steps ({requested}) exceeds the bounded maximum ({ceiling})")

    blocked = tuple(
        dict.fromkeys(
            frozen_parameter_names(parameters, active.frozen_roles)
            + tuple(str(name) for name in frozen)
        )
    )
    parameters.weights.verify_strict()
    initial = parameters.fingerprint()
    specs = build_parameter_specs(parameters.config)
    initial_partition = partition_parameter_counts(specs)
    weight_snapshot = {
        name: parameters.weights.get(name).copy()
        for name in parameters.weights.names
    }
    routing_snapshot = {
        domain: parameters.routing.offset_for(domain).copy()
        for domain in parameters.routing.domains
    }
    history: List[AdaptationStepSummary] = []
    checkpoint: Optional[Dict[str, Any]] = None

    def routing_unchanged() -> bool:
        return all(
            np.array_equal(parameters.routing.offset_for(domain), values)
            for domain, values in routing_snapshot.items()
        )

    try:
        for index in range(requested):
            before_step = parameters.fingerprint()
            supplied = _step_result(step_fn(index), index)
            parameters.weights.verify_strict()
            if parameters.fingerprint() != before_step or not routing_unchanged():
                raise RuntimeError(
                    f"step_fn({index}) mutated parameters outside apply_update"
                )
            loss = _loss_value(supplied.loss, index)
            gradients = supplied.gradients
            if not isinstance(gradients, Mapping):
                raise TypeError(f"step {index} gradients must be a mapping")
            if not gradients:
                raise ValueError(f"step {index} gradients must not be empty")
            grad_norm_before = gradient_norm(gradients)
            update = apply_update(
                parameters,
                gradients,
                learning_rate=active.learning_rate,
                max_norm=active.max_gradient_norm,
                frozen=blocked,
            )
            parameters.weights.verify_strict()
            if not routing_unchanged():
                raise RuntimeError("adaptation changed immutable routing calibration state")
            history.append(
                AdaptationStepSummary(
                    step=index,
                    loss=loss,
                    grad_norm_before=grad_norm_before,
                    grad_norm_after=update.clip.applied_norm,
                    before_fingerprint=update.before_fingerprint,
                    after_fingerprint=update.after_fingerprint,
                    applied=update.applied,
                )
            )
        checkpoint = verify_checkpoint(checkpoint_dir) if checkpoint_dir is not None else None
        if checkpoint is not None and not checkpoint.get("intact"):
            raise RuntimeError("adaptation checkpoint failed SHA-256 verification")
    except BaseException:
        try:
            for name, values in weight_snapshot.items():
                parameters.weights.put(name, values, dtype=str(values.dtype))
            for domain, values in routing_snapshot.items():
                parameters.routing.set(domain, values.tolist())
            parameters.weights.verify_strict()
            if parameters.fingerprint() != initial or not routing_unchanged():
                raise RuntimeError("restored parameters do not match the pre-adaptation snapshot")
        except BaseException as rollback_error:
            raise RuntimeError("adaptation failed and full parameter rollback failed") from rollback_error
        raise

    final_partition = partition_parameter_counts(build_parameter_specs(parameters.config))
    return AdaptationReport(
        contract=TRAINING_CONTRACT,
        requested_steps=requested,
        completed_steps=len(history),
        history=tuple(history),
        initial_fingerprint=initial,
        final_fingerprint=parameters.fingerprint(),
        initial_partition=initial_partition,
        final_partition=final_partition,
        rollback_policy="restore_initial_parameters_on_error",
        rollback_applied=False,
        checkpoint=checkpoint,
    )


def verify_checkpoint(directory: str | Path) -> Dict[str, Any]:
    """Load a saved parameter set and re-verify every tensor digest.

    :meth:`NativeParameterSet.load` already refuses a corrupt blob when
    ``verify_sha256`` is on; this helper makes the check explicit and returns a
    report instead of a live object, so a caller can gate a promotion on it.
    """
    parameters = NativeParameterSet.load(directory)
    intact = parameters.weights.verify()
    return {
        "contract": TRAINING_CONTRACT,
        "directory": str(Path(directory)),
        "model_id": parameters.config.model_id,
        "fingerprint": parameters.fingerprint(),
        "tensors": len(intact),
        "intact": bool(intact) and all(intact.values()),
        "verified_sha256": parameters.config.verify_sha256,
    }


__all__ = [
    "AdaptationReport",
    "AdaptationStepSummary",
    "ClipReport",
    "DEFAULT_LEARNING_RATE",
    "DEFAULT_TEMPERATURE",
    "LossReport",
    "MAX_GRADIENT_NORM",
    "MAX_STEPS_PER_CALL",
    "StepGradients",
    "TRAINING_CONTRACT",
    "TrainingConfig",
    "UpdateReport",
    "apply_update",
    "clip_gradients",
    "contrastive_loss",
    "cross_entropy_loss",
    "default_training_config",
    "frozen_parameter_names",
    "gradient_norm",
    "mse_loss",
    "parameter_norm_audit",
    "run_adaptation_steps",
    "verify_checkpoint",
]
