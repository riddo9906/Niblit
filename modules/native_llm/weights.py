"""Weights architecture: tensor store, deterministic init, SHA-256 integrity.

Every projection/transition/embedding matrix lives in a :class:`WeightStore`
keyed by its parameter name. The store keeps a content hash per tensor so a
weight file can be verified without trusting its path, and :meth:`save` writes
blobs by hash into a caller-supplied directory only — the layer never writes
into a model directory it does not own.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Tuple

import numpy as np

from .parameters import WEIGHT, ParameterGroup

LAYOUT_FORMAT = "niblit-native-params-v1"


class WeightIntegrityError(RuntimeError):
    """A stored tensor does not match its recorded SHA-256 digest."""


def tensor_sha256(array: np.ndarray) -> str:
    """Content digest over the contiguous on-disk bytes of *array*."""
    return hashlib.sha256(np.ascontiguousarray(array).tobytes()).hexdigest()


def _require_finite(array: np.ndarray, name: str) -> None:
    if not np.all(np.isfinite(array)):
        raise FloatingPointError(f"non-finite parameter tensor: {name}")


@dataclass(frozen=True)
class TensorRecord:
    """Integrity metadata for one stored tensor."""

    name: str
    dtype: str
    shape: Tuple[int, ...]
    sha256: str
    nbytes: int

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "dtype": self.dtype,
            "shape": list(self.shape),
            "sha256": self.sha256,
            "nbytes": self.nbytes,
        }


class WeightStore:
    """Named tensors with per-tensor integrity and a deterministic layout."""

    def __init__(self, layout_format: str = LAYOUT_FORMAT) -> None:
        self.layout_format = layout_format
        self._tensors: Dict[str, np.ndarray] = {}
        self._records: Dict[str, TensorRecord] = {}

    def put(self, name: str, array: Any, *, dtype: str | None = None) -> TensorRecord:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("tensor name must be a non-empty string")
        tensor = np.array(array, dtype=dtype or "float32", copy=True)
        if tensor.ndim == 0:
            raise ValueError(f"tensor {name!r} must have at least one dimension")
        _require_finite(tensor, name)
        record = TensorRecord(
            name=name,
            dtype=str(tensor.dtype),
            shape=tuple(int(dim) for dim in tensor.shape),
            sha256=tensor_sha256(tensor),
            nbytes=int(tensor.nbytes),
        )
        self._tensors[name] = tensor
        self._records[name] = record
        return record

    def get(self, name: str) -> np.ndarray:
        try:
            return self._tensors[name]
        except KeyError as exc:
            raise KeyError(f"unknown tensor: {name!r}") from exc

    def __contains__(self, name: object) -> bool:
        return name in self._tensors

    def __len__(self) -> int:
        return len(self._tensors)

    def records(self) -> Mapping[str, TensorRecord]:
        return dict(self._records)

    @property
    def total_bytes(self) -> int:
        return sum(record.nbytes for record in self._records.values())

    def verify(self) -> Dict[str, bool]:
        """Recompute every digest; ``False`` marks a tensor mutated in memory."""
        return {
            name: tensor_sha256(tensor) == self._records[name].sha256
            for name, tensor in self._tensors.items()
        }

    @property
    def names(self) -> List[str]:
        return list(self._tensors)

    def digest(self) -> str:
        """One SHA-256 over every tensor name and digest, order-independent.

        This is the checkpoint identity a caller can compare between two stores
        without walking every blob: the per-tensor digests already commit to the
        values, and sorting the names makes the result stable.
        """
        digest = hashlib.sha256()
        for name in sorted(self._records):
            digest.update(name.encode("utf-8"))
            digest.update(bytes.fromhex(self._records[name].sha256))
        return digest.hexdigest()

    def verify_strict(self) -> None:
        """Raise :class:`WeightIntegrityError` on the first mutated tensor."""
        for name, intact in self.verify().items():
            if not intact:
                raise WeightIntegrityError(f"tensor mutated in memory: {name}")

    def subset(self, names: Iterable[str]) -> "WeightStore":
        """Copy the named tensors into a new store (checkpoint selection)."""
        store = WeightStore(self.layout_format)
        for name in names:
            store.put(name, self.get(name))
        return store

    def save(self, directory: str | Path) -> Path:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        blobs = root / "blobs"
        blobs.mkdir(parents=True, exist_ok=True)

        entries = []
        for name in sorted(self._records):
            record = self._records[name]
            target = blobs / f"{record.sha256}.bin"
            if not target.exists():
                temporary = target.with_suffix(".tmp")
                temporary.write_bytes(np.ascontiguousarray(self._tensors[name]).tobytes())
                os.replace(temporary, target)
            entry = record.to_dict()
            entry["blob"] = target.name
            entries.append(entry)

        manifest: Dict[str, Any] = {
            "format": self.layout_format,
            "tensors": entries,
            "checksum": hashlib.sha256(
                json.dumps(entries, sort_keys=True).encode("utf-8")
            ).hexdigest(),
        }
        manifest_path = root / "manifest.json"
        temporary = manifest_path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(manifest, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(temporary, manifest_path)
        return manifest_path

    @classmethod
    def load(cls, directory: str | Path, *, verify: bool = True) -> "WeightStore":
        root = Path(directory)
        manifest = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
        if manifest.get("format") != LAYOUT_FORMAT:
            raise WeightIntegrityError(f"unsupported weight layout: {manifest.get('format')!r}")
        entries = manifest.get("tensors", [])
        expected = hashlib.sha256(
            json.dumps(entries, sort_keys=True).encode("utf-8")
        ).hexdigest()
        if manifest.get("checksum") != expected:
            raise WeightIntegrityError("weight manifest checksum mismatch")

        store = cls(layout_format=LAYOUT_FORMAT)
        for entry in entries:
            raw = (root / "blobs" / entry["blob"]).read_bytes()
            if verify and hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise WeightIntegrityError(f"corrupt tensor blob: {entry['name']}")
            array = np.frombuffer(raw, dtype=np.dtype(entry["dtype"])).reshape(
                tuple(entry["shape"])
            ).copy()
            store._tensors[entry["name"]] = array
            store._records[entry["name"]] = TensorRecord(
                name=entry["name"],
                dtype=entry["dtype"],
                shape=tuple(entry["shape"]),
                sha256=entry["sha256"],
                nbytes=int(entry["nbytes"]),
            )
        return store


def initialize_weights(group: ParameterGroup, *, seed: int = 42) -> WeightStore:
    """Deterministically initialise every weight matrix in *group*.

    ``numpy.random.RandomState`` is used (not the newer Generator) because its
    stream is stable across NumPy releases, which is what makes a fingerprint
    reproducible on another machine.
    """
    rng = np.random.RandomState(seed)
    store = WeightStore()
    for spec in group.by_kind(WEIGHT):
        if spec.init_scheme == "zeros":
            tensor = np.zeros(spec.shape, dtype="float32")
        elif spec.init_scheme == "ones":
            tensor = np.ones(spec.shape, dtype="float32")
        else:
            fan_in, fan_out = spec.fan_in_out()
            if spec.init_scheme == "kaiming_uniform":
                limit = math.sqrt(6.0 / max(1, fan_in))
            else:  # xavier_uniform
                limit = math.sqrt(6.0 / max(1, fan_in + fan_out))
            tensor = rng.uniform(-limit, limit, size=spec.shape).astype("float32")
        store.put(spec.name, tensor, dtype="float32")
    return store
