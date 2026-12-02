"""Bias and calibration architecture: additive vectors, bounded routing offsets.

A bias is not a small weight: it is an additive term with its own invariants.
Every vector here is 1-D, finite, optionally capped, and immutable once built.
Routing/domain offsets are the one place where a *bounded* external signal may
influence logits; they are clamped to an explicit cap and never touch
authoritative memory (``niblit_memory`` / ``memory_intel``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional, Sequence, Tuple

import numpy as np


class BiasInvariantError(ValueError):
    """A bias vector violated shape, finiteness or cap invariants."""


@dataclass(frozen=True)
class BiasVector:
    """Immutable additive block ``b`` with optional magnitude cap."""

    name: str
    values: np.ndarray
    role: str = "projection_bias"
    cap: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise BiasInvariantError("bias name must be a non-empty string")
        array = np.array(self.values, dtype="float64", copy=True)
        if array.ndim != 1 or array.size == 0:
            raise BiasInvariantError(f"bias {self.name!r} must be a non-empty vector")
        if not np.all(np.isfinite(array)):
            raise BiasInvariantError(f"bias {self.name!r} contains NaN or Inf")
        if self.cap is not None:
            if not np.isfinite(self.cap) or self.cap < 0.0:
                raise BiasInvariantError(f"bias {self.name!r} has an invalid cap")
            peak = float(np.max(np.abs(array)))
            if peak > self.cap + 1e-12:
                raise BiasInvariantError(
                    f"bias {self.name!r} peak {peak:.6f} exceeds cap {self.cap:.6f}"
                )
        array.setflags(write=False)
        object.__setattr__(self, "values", array)

    @classmethod
    def zeros(cls, name: str, size: int, *, role: str = "projection_bias", cap: Optional[float] = None) -> "BiasVector":
        if size <= 0:
            raise BiasInvariantError("bias size must be positive")
        return cls(name=name, values=np.zeros(size, dtype="float64"), role=role, cap=cap)

    @classmethod
    def ones(cls, name: str, size: int, *, role: str = "norm_scale", cap: Optional[float] = None) -> "BiasVector":
        if size <= 0:
            raise BiasInvariantError("bias size must be positive")
        return cls(name=name, values=np.ones(size, dtype="float64"), role=role, cap=cap)

    @classmethod
    def from_deltas(
        cls,
        name: str,
        deltas: Sequence[float],
        *,
        role: str = "routing_bias",
        cap: Optional[float] = None,
    ) -> "BiasVector":
        """Build a bias from *deltas*, clamping to ``[-cap, +cap]`` elementwise."""
        array = np.asarray(list(deltas), dtype="float64")
        if cap is not None:
            if not np.isfinite(cap) or cap < 0.0:
                raise BiasInvariantError("cap must be a finite non-negative number")
            array = np.clip(array, -float(cap), float(cap))
        return cls(name=name, values=array, role=role, cap=cap)

    def __len__(self) -> int:
        return int(self.values.size)

    def clamped(self, cap: float) -> "BiasVector":
        """Copy clipped to ``[-cap, +cap]``; never mutates the original.

        A cap is an architecture invariant, not a suggestion, so an externally
        calibrated vector is clipped before it can reach the logits.
        """
        if not np.isfinite(cap) or cap < 0.0:
            raise BiasInvariantError("cap must be a finite non-negative number")
        clipped = np.clip(self.values, -float(cap), float(cap))
        return BiasVector(name=self.name, values=clipped, role=self.role, cap=float(cap))

    @property
    def l2_norm(self) -> float:
        return float(np.linalg.norm(self.values))

    @property
    def peak(self) -> float:
        return float(np.max(np.abs(self.values)))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "role": self.role,
            "size": len(self),
            "cap": self.cap,
            "l2_norm": round(self.l2_norm, 9),
            "peak": round(self.peak, 9),
        }


class RoutingBiasTable:
    """Bounded, auditable per-domain logit offsets.

    An unknown domain resolves to zeros — a routing bias must never be invented
    for a domain the architecture did not declare.
    """

    def __init__(self, domains: Iterable[str], size: int, *, cap: float = 0.25) -> None:
        if size <= 0:
            raise BiasInvariantError("routing bias size must be positive")
        if not np.isfinite(cap) or cap < 0.0:
            raise BiasInvariantError("routing bias cap must be a finite non-negative number")
        self._cap = float(cap)
        self._size = int(size)
        self._vectors: Dict[str, BiasVector] = {}
        for domain in domains:
            key = str(domain).strip()
            if not key:
                raise BiasInvariantError("routing domain names must be non-empty")
            self._vectors[key] = BiasVector.zeros(
                f"routing.{key}", self._size, role="routing_bias", cap=self._cap
            )
        if not self._vectors:
            raise BiasInvariantError("routing bias table needs at least one domain")

    @property
    def cap(self) -> float:
        return self._cap

    @property
    def domains(self) -> Tuple[str, ...]:
        return tuple(self._vectors)

    def offset_for(self, domain: Optional[str]) -> np.ndarray:
        vector = self._vectors.get(str(domain or "").strip())
        if vector is None:
            return np.zeros(self._size, dtype="float64")
        return vector.values

    def set(self, domain: str, deltas: Sequence[float]) -> BiasVector:
        key = str(domain).strip()
        if key not in self._vectors:
            raise KeyError(f"unknown routing domain: {domain!r}")
        values = np.asarray(list(deltas), dtype="float64")
        if values.size != self._size:
            raise BiasInvariantError(
                f"routing bias for {key!r} must have {self._size} elements, got {values.size}"
            )
        vector = BiasVector.from_deltas(
            f"routing.{key}", values, role="routing_bias", cap=self._cap
        )
        self._vectors[key] = vector
        return vector

    def apply(self, logits: np.ndarray, domain: Optional[str]) -> np.ndarray:
        if logits.shape[-1] != self._size:
            raise BiasInvariantError(
                f"logits width {logits.shape[-1]} does not match routing bias {self._size}"
            )
        return logits + self.offset_for(domain)

    def within_caps(self) -> bool:
        """True when every stored offset respects the table's cap."""
        return all(
            vector.peak <= self._cap + 1e-12 for vector in self._vectors.values()
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "cap": self._cap,
            "size": self._size,
            "domains": {domain: vector.to_dict() for domain, vector in sorted(self._vectors.items())},
        }

    def inspect(self) -> Dict[str, Any]:
        """Audit view: per-domain peak/L2 plus an explicit cap verdict."""
        payload = self.to_dict()
        payload["within_caps"] = self.within_caps()
        return payload
