"""Typed parameter registry for the standalone Niblit native LLM.

Computer-engineering contract: a parameter is described before it exists.
:class:`ParameterSpec` is the single source of truth for name, shape, dtype,
role, trainability and initialisation, and :class:`ParameterGroup` validates the
architecture as a whole — so an inconsistent layout fails at construction time,
never at the first matmul.

Weight matrices (``W``) and additive vectors (``b`` / norm scale / norm bias)
are modelled as different *kinds*, never as one untyped blob. That separation is
what makes quantisation, frozen blocks, SHA-256 integrity and bias calibration
independently auditable.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Iterator, List, Tuple

WEIGHT = "weight"
BIAS = "bias"
NORM_SCALE = "norm_scale"
NORM_BIAS = "norm_bias"

PARAMETER_KINDS = frozenset({WEIGHT, BIAS, NORM_SCALE, NORM_BIAS})
UNKNOWN_KIND = "unknown"

# Bias, norm scale and norm bias are additive calibration state. They stay
# separate from weight tensors because ``apply_update`` refuses them by kind:
# a step may never rewrite a calibration block, so no count may imply it can.
CALIBRATION_KINDS = frozenset({BIAS, NORM_SCALE, NORM_BIAS})
PARTITION_CONTRACT = "niblit.parameter-partition/1"

PARAMETER_ROLES = frozenset(
    {
        "embedding",
        "position_embedding",
        "attention_qkv",
        "attention_out",
        "mlp_gate",
        "mlp_up",
        "mlp_down",
        "norm_scale",
        "norm_bias",
        "lm_head",
        "router_gate",
        "routing_bias",
    }
)

INIT_SCHEMES = frozenset({"xavier_uniform", "kaiming_uniform", "zeros", "ones"})

# Storage cost of one element in bits. Quantised formats are not byte-aligned,
# so :func:`parameter_bytes` rounds up rather than under-reporting footprint.
_BITS_PER_ELEMENT: Dict[str, float] = {
    "float32": 32.0,
    "fp32": 32.0,
    "float16": 16.0,
    "fp16": 16.0,
    "bfloat16": 16.0,
    "bf16": 16.0,
    "int8": 8.0,
    "q8_0": 8.5,
    "q4_k_m": 4.5,
}

_DEFAULT_INIT: Dict[str, str] = {
    WEIGHT: "xavier_uniform",
    BIAS: "zeros",
    NORM_SCALE: "ones",
    NORM_BIAS: "zeros",
}


def dtype_bits(dtype: str) -> float:
    """Bits per element for *dtype*; raises for an unknown encoding."""
    try:
        return _BITS_PER_ELEMENT[dtype]
    except KeyError as exc:
        raise ValueError(f"unsupported dtype: {dtype!r}") from exc


def parameter_bytes(numel: int, dtype: str) -> int:
    """Storage footprint of *numel* elements, rounded up to whole bytes."""
    if numel < 0:
        raise ValueError("numel must be non-negative")
    return int(math.ceil(numel * dtype_bits(dtype) / 8.0))


def partition_parameter_counts(specs: Iterable["ParameterSpec"]) -> Dict[str, int]:
    """Split a layout by what a caller may actually mutate.

    ``apply_update`` moves *weight* tensors only; bias and norm blocks are
    immutable calibration state. :func:`summarize_parameter_counts` reports
    ``trainable_params`` from each spec's declared ``trainable`` flag, which is
    also true for bias and norm blocks, so that number is **not** the set a step
    can change. This partition makes the difference explicit and additive:

    * ``weight_params`` — every rank-2 weight tensor;
    * ``weight_trainable_params`` / ``frozen_weight_params`` — the part of that
      set a step may move, and the part it may not;
    * ``bias_params`` / ``norm_params`` / ``calibration_params`` — additive state
      ``apply_update`` refuses by kind;
    * ``apply_update_eligible_params`` — exactly the elements a step may change
      (``weight_trainable_params``);
    * ``unknown_kind_params`` — non-weight elements whose kind is not known, so
      they are never silently folded into a weight or calibration count.

    ``weight_params + non_weight_params == total_params`` and
    ``weight_trainable_params + frozen_weight_params == weight_params`` hold for
    any layout whose kinds come from :data:`PARAMETER_KINDS`.
    """
    totals: Dict[str, int] = {
        "total_params": 0,
        "weight_params": 0,
        "weight_trainable_params": 0,
        "frozen_weight_params": 0,
        "non_weight_params": 0,
        "bias_params": 0,
        "norm_params": 0,
        "calibration_params": 0,
        "unknown_kind_params": 0,
        "apply_update_eligible_params": 0,
    }
    for spec in specs:
        numel = int(getattr(spec, "numel"))
        if numel < 0:
            raise ValueError("parameter numel must be non-negative")
        kind = str(getattr(spec, "kind", UNKNOWN_KIND))
        trainable = bool(getattr(spec, "trainable", True))
        totals["total_params"] += numel
        if kind == WEIGHT:
            totals["weight_params"] += numel
            if trainable:
                totals["weight_trainable_params"] += numel
                totals["apply_update_eligible_params"] += numel
            else:
                totals["frozen_weight_params"] += numel
            continue
        totals["non_weight_params"] += numel
        if kind == BIAS:
            totals["bias_params"] += numel
        elif kind in (NORM_SCALE, NORM_BIAS):
            totals["norm_params"] += numel
        else:
            totals["unknown_kind_params"] += numel
        if kind in CALIBRATION_KINDS:
            totals["calibration_params"] += numel
    return totals


def summarize_parameter_counts(specs: Iterable["ParameterSpec"]) -> Dict[str, Any]:
    """Break a parameter layout down by kind, role, dtype and trainability.

    Accepts any iterable of spec-like objects, so an externally loaded layout
    can be audited without rebuilding the group. The partitions are additive:
    ``trainable_params + frozen_params == total_params`` and every ``by_kind`` /
    ``by_role`` entry sums into the same total. Storage is reported per dtype
    because a quantised or half-precision block occupies fewer bytes than its
    element count implies.

    ``trainable_params`` describes the declared flag, not the mutable set: bias
    and norm blocks are declared trainable but are refused by ``apply_update``.
    Compare :func:`partition_parameter_counts`' ``apply_update_eligible_params``
    (equal to ``weight_trainable_params``) before quoting a trainable count to a
    caller who intends to adapt the model.
    """
    specs = list(specs)
    totals: Dict[str, Any] = {
        "parameter_count": 0,
        "total_params": 0,
        "trainable_params": 0,
        "frozen_params": 0,
        "storage_bytes": 0,
        "by_kind": {},
        "by_role": {},
        "by_dtype_bytes": {},
    }
    for spec in specs:
        numel = int(getattr(spec, "numel"))
        if numel < 0:
            raise ValueError("parameter numel must be non-negative")
        kind = str(getattr(spec, "kind", UNKNOWN_KIND))
        role = str(getattr(spec, "role", "") or "unassigned")
        dtype = str(getattr(spec, "dtype", "float32"))
        trainable = bool(getattr(spec, "trainable", True))
        storage = parameter_bytes(numel, dtype)
        totals["parameter_count"] += 1
        totals["total_params"] += numel
        totals["storage_bytes"] += storage
        if trainable:
            totals["trainable_params"] += numel
        else:
            totals["frozen_params"] += numel
        totals["by_kind"][kind] = totals["by_kind"].get(kind, 0) + numel
        totals["by_role"][role] = totals["by_role"].get(role, 0) + numel
        totals["by_dtype_bytes"][dtype] = totals["by_dtype_bytes"].get(dtype, 0) + storage
    totals["partition_contract"] = PARTITION_CONTRACT
    totals.update(partition_parameter_counts(specs))
    return totals


@dataclass(frozen=True)
class ParameterSpec:
    """Immutable description of one tensor in the native architecture.

    ``shape`` is the *storage* shape: for a projection weight it is
    ``(out_features, in_features)``; for an additive block it is ``(features,)``.
    """

    name: str
    shape: Tuple[int, ...]
    kind: str = WEIGHT
    role: str = ""
    dtype: str = "float32"
    trainable: bool = True
    init: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("parameter name must be a non-empty string")
        if self.kind not in PARAMETER_KINDS:
            raise ValueError(f"unsupported parameter kind: {self.kind!r}")
        if self.role and self.role not in PARAMETER_ROLES:
            raise ValueError(f"unsupported parameter role: {self.role!r}")
        if not self.shape:
            raise ValueError(f"parameter {self.name!r} needs at least one dimension")
        for dim in self.shape:
            if not isinstance(dim, int) or isinstance(dim, bool) or dim <= 0:
                raise ValueError(f"invalid dimension {dim!r} for parameter {self.name!r}")
        dtype_bits(self.dtype)  # raises for an unknown encoding
        if self.init and self.init not in INIT_SCHEMES:
            raise ValueError(f"unsupported init scheme: {self.init!r}")
        if self.kind != WEIGHT and len(self.shape) != 1:
            raise ValueError(f"{self.kind} parameter {self.name!r} must be a vector")
        if self.kind == WEIGHT and len(self.shape) != 2:
            raise ValueError(f"weight parameter {self.name!r} must be rank 2")

    @property
    def numel(self) -> int:
        total = 1
        for dim in self.shape:
            total *= dim
        return total

    @property
    def storage_bytes(self) -> int:
        return parameter_bytes(self.numel, self.dtype)

    @property
    def init_scheme(self) -> str:
        return self.init or _DEFAULT_INIT[self.kind]

    def fan_in_out(self) -> Tuple[int, int]:
        """``(fan_in, fan_out)`` for a projection weight; vectors use their width."""
        if self.kind != WEIGHT:
            return self.shape[0], self.shape[0]
        return self.shape[1], self.shape[0]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "shape": list(self.shape),
            "kind": self.kind,
            "role": self.role,
            "dtype": self.dtype,
            "trainable": self.trainable,
            "init": self.init_scheme,
            "numel": self.numel,
            "storage_bytes": self.storage_bytes,
        }


class ParameterGroup:
    """Ordered, validated collection of :class:`ParameterSpec` objects."""

    def __init__(self, specs: Iterable[ParameterSpec] = ()) -> None:
        self._specs: Dict[str, ParameterSpec] = {}
        for spec in specs:
            self.add(spec)

    def add(self, spec: ParameterSpec) -> ParameterSpec:
        if spec.name in self._specs:
            raise ValueError(f"duplicate parameter name: {spec.name!r}")
        self._specs[spec.name] = spec
        return spec

    def get(self, name: str) -> ParameterSpec:
        try:
            return self._specs[name]
        except KeyError as exc:
            raise KeyError(f"unknown parameter: {name!r}") from exc

    def __contains__(self, name: object) -> bool:
        return name in self._specs

    def __len__(self) -> int:
        return len(self._specs)

    def __iter__(self) -> Iterator[ParameterSpec]:
        return iter(self._specs.values())

    @property
    def names(self) -> List[str]:
        return list(self._specs)

    def by_role(self, role: str) -> List[ParameterSpec]:
        return [spec for spec in self._specs.values() if spec.role == role]

    def by_kind(self, kind: str) -> List[ParameterSpec]:
        return [spec for spec in self._specs.values() if spec.kind == kind]

    @property
    def total_numel(self) -> int:
        return sum(spec.numel for spec in self._specs.values())

    @property
    def total_bytes(self) -> int:
        return sum(spec.storage_bytes for spec in self._specs.values())

    @property
    def trainable_numel(self) -> int:
        return sum(spec.numel for spec in self._specs.values() if spec.trainable)

    @property
    def frozen_numel(self) -> int:
        return sum(spec.numel for spec in self._specs.values() if not spec.trainable)

    def summary(self) -> Dict[str, Any]:
        """Kind/role/trainability breakdown, including the mutable partition."""
        return summarize_parameter_counts(self._specs.values())

    def partition(self) -> Dict[str, int]:
        """Weight/calibration split: what ``apply_update`` may and may not move."""
        return partition_parameter_counts(self._specs.values())

    def validate(self) -> None:
        if not self._specs:
            raise ValueError("parameter group is empty")
        for spec in self._specs.values():
            if spec.kind == WEIGHT and not spec.trainable:
                continue
            if spec.kind != WEIGHT and spec.numel <= 0:
                raise ValueError(f"parameter {spec.name!r} has no elements")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "count": len(self._specs),
            "total_numel": self.total_numel,
            "total_bytes": self.total_bytes,
            "parameters": [spec.to_dict() for spec in self._specs.values()],
        }
