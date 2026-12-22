"""Config-driven native transformer with explicit (W, b) parameters.

The forward pass is deliberately plain NumPy: embeddings + learned positional
table, pre-norm attention, pre-norm MLP, a final norm and an output head. Every
stage reads its weights and biases by name from one :class:`NativeParameterSet`
so the parameter architecture, not the code, decides the model's shape.

Finiteness is checked per stage when ``strict_finite_check`` is on: a poisoned
weight fails loudly instead of silently producing ``NaN`` logits.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from .biases import BiasInvariantError, BiasVector, RoutingBiasTable
from .parameters import (
    BIAS,
    NORM_BIAS,
    NORM_SCALE,
    WEIGHT,
    ParameterGroup,
    ParameterSpec,
    summarize_parameter_counts,
)
from .weights import LAYOUT_FORMAT, WeightStore, initialize_weights, tensor_sha256

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CONFIG_PATH = REPO_ROOT / "config" / "native_llm_architecture.json"
CONFIG_ENV = "NIBLIT_NATIVE_LLM_CONFIG"


def default_config_path() -> Path:
    raw = os.getenv(CONFIG_ENV, "").strip()
    return Path(raw).expanduser() if raw else DEFAULT_CONFIG_PATH


class NonFiniteActivationError(FloatingPointError):
    """An activation, weight or logit block contained NaN/Inf."""


@dataclass(frozen=True)
class NativeLLMConfig:
    """Architecture contract for the standalone native model."""

    model_id: str = "niblit-native-llm-v1"
    hidden_dim: int = 256
    num_layers: int = 4
    num_heads: int = 4
    ffn_dim: int = 512
    vocab_size: int = 8192
    max_seq_len: int = 64
    dtype: str = "float32"
    seed: int = 42
    strict_finite_check: bool = True
    routing_domains: Tuple[str, ...] = ("general",)
    routing_bias_cap: float = 0.25
    verify_sha256: bool = True
    separate_biases: bool = True
    projection_biases: bool = True
    norm_biases: bool = True
    layout_format: str = LAYOUT_FORMAT
    # The profile file this config was loaded from, when it came from one. It is
    # excluded from equality and repr, so a reloaded profile still compares equal
    # on architecture alone, but the pipeline uses it to bind the memory bridge
    # to the very file the config describes.
    source_path: Optional[Path] = field(default=None, compare=False, repr=False)

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        if not isinstance(self.model_id, str) or not self.model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        for name in ("hidden_dim", "num_layers", "num_heads", "ffn_dim", "vocab_size", "max_seq_len"):
            value = getattr(self, name)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.hidden_dim % self.num_heads != 0:
            raise ValueError(
                f"hidden_dim {self.hidden_dim} is not divisible by num_heads {self.num_heads}"
            )
        if self.dtype not in {"float32", "float16", "bfloat16"}:
            raise ValueError(f"unsupported compute dtype: {self.dtype!r}")
        if not np.isfinite(self.routing_bias_cap) or self.routing_bias_cap < 0.0:
            raise ValueError("routing_bias_cap must be a finite non-negative number")
        if not self.routing_domains:
            raise ValueError("at least one routing domain is required")
        if len(set(self.routing_domains)) != len(self.routing_domains):
            raise ValueError("routing domains must be unique")
        if not self.layout_format:
            raise ValueError("layout_format must be non-empty")

    @property
    def head_dim(self) -> int:
        return self.hidden_dim // self.num_heads

    @property
    def parameter_count(self) -> int:
        return build_parameter_specs(self).total_numel

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any]) -> "NativeLLMConfig":
        native = payload.get("native_model", payload)
        layout = native.get("weight_layout", {}) or {}
        bias = native.get("bias_architecture", {}) or {}
        return cls(
            model_id=str(native.get("model_id", cls.model_id)),
            hidden_dim=int(native.get("hidden_dim", 256)),
            num_layers=int(native.get("num_layers", 4)),
            num_heads=int(native.get("num_heads", 4)),
            ffn_dim=int(native.get("ffn_dim", 512)),
            vocab_size=int(native.get("vocab_size", 8192)),
            max_seq_len=int(native.get("max_seq_len", 64)),
            dtype=str(native.get("dtype", "float32")),
            seed=int(native.get("seed", 42)),
            strict_finite_check=bool(native.get("strict_finite_check", True)),
            routing_domains=tuple(str(d) for d in native.get("routing_domains", ("general",))),
            routing_bias_cap=float(bias.get("routing_bias_cap", native.get("routing_bias_cap", 0.25))),
            verify_sha256=bool(layout.get("verify_sha256", True)),
            separate_biases=bool(layout.get("separate_biases", True)),
            projection_biases=bool(bias.get("projection_biases", True)),
            norm_biases=bool(bias.get("norm_biases", True)),
            layout_format=str(layout.get("format", LAYOUT_FORMAT)),
        )

    @classmethod
    def load(cls, path: str | Path) -> "NativeLLMConfig":
        target = Path(path)
        config = cls.from_dict(json.loads(target.read_text(encoding="utf-8")))
        # Frozen, so the association is attached after construction; it is not
        # part of the architecture contract and is never serialised.
        object.__setattr__(config, "source_path", target)
        return config

    def to_dict(self) -> Dict[str, Any]:
        return {
            "model_id": self.model_id,
            "hidden_dim": self.hidden_dim,
            "num_layers": self.num_layers,
            "num_heads": self.num_heads,
            "ffn_dim": self.ffn_dim,
            "vocab_size": self.vocab_size,
            "max_seq_len": self.max_seq_len,
            "dtype": self.dtype,
            "seed": self.seed,
            "strict_finite_check": self.strict_finite_check,
            "routing_domains": list(self.routing_domains),
            "weight_layout": {
                "format": self.layout_format,
                "separate_biases": self.separate_biases,
                "verify_sha256": self.verify_sha256,
            },
            "bias_architecture": {
                "projection_biases": self.projection_biases,
                "norm_biases": self.norm_biases,
                "routing_bias_cap": self.routing_bias_cap,
            },
        }


def build_parameter_specs(config: NativeLLMConfig) -> ParameterGroup:
    """The single authoritative parameter layout for *config*."""
    config.validate()
    hidden, ffn = config.hidden_dim, config.ffn_dim
    group = ParameterGroup()
    group.add(ParameterSpec("embedding.weight", (config.vocab_size, hidden), WEIGHT, "embedding"))
    group.add(
        ParameterSpec(
            "position.weight", (config.max_seq_len, hidden), WEIGHT, "position_embedding"
        )
    )
    for layer in range(config.num_layers):
        prefix = f"layers.{layer}"
        group.add(ParameterSpec(f"{prefix}.attn.qkv.weight", (3 * hidden, hidden), WEIGHT, "attention_qkv"))
        group.add(ParameterSpec(f"{prefix}.attn.out.weight", (hidden, hidden), WEIGHT, "attention_out"))
        group.add(ParameterSpec(f"{prefix}.mlp.gate.weight", (ffn, hidden), WEIGHT, "mlp_gate"))
        group.add(ParameterSpec(f"{prefix}.mlp.up.weight", (ffn, hidden), WEIGHT, "mlp_up"))
        group.add(ParameterSpec(f"{prefix}.mlp.down.weight", (hidden, ffn), WEIGHT, "mlp_down"))
        group.add(ParameterSpec(f"{prefix}.norm1.scale", (hidden,), NORM_SCALE, "norm_scale", init="ones"))
        group.add(ParameterSpec(f"{prefix}.norm2.scale", (hidden,), NORM_SCALE, "norm_scale", init="ones"))
        if config.projection_biases:
            group.add(ParameterSpec(f"{prefix}.attn.qkv.bias", (3 * hidden,), BIAS, "attention_qkv"))
            group.add(ParameterSpec(f"{prefix}.attn.out.bias", (hidden,), BIAS, "attention_out"))
            group.add(ParameterSpec(f"{prefix}.mlp.gate.bias", (ffn,), BIAS, "mlp_gate"))
            group.add(ParameterSpec(f"{prefix}.mlp.up.bias", (ffn,), BIAS, "mlp_up"))
            group.add(ParameterSpec(f"{prefix}.mlp.down.bias", (hidden,), BIAS, "mlp_down"))
        if config.norm_biases:
            group.add(ParameterSpec(f"{prefix}.norm1.bias", (hidden,), NORM_BIAS, "norm_bias"))
            group.add(ParameterSpec(f"{prefix}.norm2.bias", (hidden,), NORM_BIAS, "norm_bias"))
    group.add(ParameterSpec("final_norm.scale", (hidden,), NORM_SCALE, "norm_scale", init="ones"))
    if config.norm_biases:
        group.add(ParameterSpec("final_norm.bias", (hidden,), NORM_BIAS, "norm_bias"))
    group.add(ParameterSpec("lm_head.weight", (config.vocab_size, hidden), WEIGHT, "lm_head"))
    if config.projection_biases:
        group.add(ParameterSpec("lm_head.bias", (config.vocab_size,), BIAS, "lm_head"))
    group.add(
        ParameterSpec(
            "router.gate.weight",
            (len(config.routing_domains), hidden),
            WEIGHT,
            "router_gate",
        )
    )
    group.validate()
    return group


def _softmax(values: np.ndarray) -> np.ndarray:
    shifted = values - np.max(values, axis=-1, keepdims=True)
    exponentiated = np.exp(shifted)
    total = np.sum(exponentiated, axis=-1, keepdims=True)
    return exponentiated / total


def _silu(values: np.ndarray) -> np.ndarray:
    return values / (1.0 + np.exp(-values))


@dataclass(frozen=True)
class ForwardOutput:
    """One deterministic forward pass."""

    token_ids: Tuple[int, ...]
    logits: np.ndarray
    probabilities: np.ndarray
    domain: str
    attention_entropy: float
    hidden_rms: float
    next_token_id: int

    def to_dict(self) -> Dict[str, Any]:
        order = np.argsort(self.probabilities)[::-1][:5]
        return {
            "token_ids": list(self.token_ids),
            "next_token_id": self.next_token_id,
            "domain": self.domain,
            "attention_entropy": round(self.attention_entropy, 9),
            "hidden_rms": round(self.hidden_rms, 9),
            "top_tokens": [
                {"token_id": int(index), "probability": round(float(self.probabilities[index]), 9)}
                for index in order
            ],
        }


class NativeParameterSet:
    """Weights + biases + routing offsets for a :class:`NativeLLMConfig`."""

    def __init__(
        self,
        config: NativeLLMConfig,
        weights: WeightStore,
        biases: Mapping[str, BiasVector],
        routing: RoutingBiasTable,
    ) -> None:
        config.validate()
        self.config = config
        self._weights = weights
        self._biases: Dict[str, BiasVector] = dict(biases)
        self._routing = routing
        self._zero_bias: Dict[Tuple[str, int], np.ndarray] = {}

    @property
    def weights(self) -> WeightStore:
        return self._weights

    @property
    def biases(self) -> Mapping[str, BiasVector]:
        return dict(self._biases)

    @property
    def routing(self) -> RoutingBiasTable:
        return self._routing

    @property
    def parameter_count(self) -> int:
        return sum(tensor.size for tensor in (self._weights.get(name) for name in self._weights.records()))

    @property
    def trainable_names(self) -> Tuple[str, ...]:
        """Names the architecture contract marks trainable."""
        return tuple(spec.name for spec in build_parameter_specs(self.config) if spec.trainable)

    def summary(self) -> Dict[str, Any]:
        """One auditable view of the parameter, weight and bias architecture.

        Counts come from the authoritative specification (not from whatever
        happens to be loaded) while byte counts and digests come from the live
        store, so a layout/value divergence is visible instead of implicit.
        """
        specs = build_parameter_specs(self.config)
        return {
            "model_id": self.config.model_id,
            "fingerprint": self.fingerprint(),
            "parameters": summarize_parameter_counts(specs),
            "weights": {
                "tensors": len(self._weights),
                "declared_tensors": len(specs.by_kind(WEIGHT)),
                "bytes": self._weights.total_bytes,
                "digest": self._weights.digest(),
            },
            "biases": {
                "blocks": len(self._biases),
                "total_l2": round(
                    math.sqrt(sum(vector.l2_norm ** 2 for vector in self._biases.values())), 9
                ),
            },
            "routing": self._routing.inspect(),
        }

    def _bias(self, name: str, size: int) -> np.ndarray:
        vector = self._biases.get(name)
        if vector is not None:
            return vector.values
        key = (name, size)
        if key not in self._zero_bias:
            self._zero_bias[key] = np.zeros(size, dtype="float64")
        return self._zero_bias[key]

    def _check(self, values: np.ndarray, stage: str) -> np.ndarray:
        if self.config.strict_finite_check and not np.all(np.isfinite(values)):
            raise NonFiniteActivationError(f"non-finite activation at {stage}")
        return values

    def layer_norm(self, values: np.ndarray, scale: np.ndarray, bias: np.ndarray, eps: float = 1e-5) -> np.ndarray:
        mean = values.mean(axis=-1, keepdims=True)
        variance = values.var(axis=-1, keepdims=True)
        return (values - mean) / np.sqrt(variance + eps) * scale + bias

    def attention(self, values: np.ndarray, prefix: str) -> Tuple[np.ndarray, float]:
        sequence = values.shape[0]
        heads = self.config.num_heads
        head_dim = self.config.head_dim
        qkv = (
            values @ self._weights.get(f"{prefix}.attn.qkv.weight").T
            + self._bias(f"{prefix}.attn.qkv.bias", 3 * self.config.hidden_dim)
        )
        query, key, value = np.split(qkv, 3, axis=-1)
        query = query.reshape(sequence, heads, head_dim).transpose(1, 0, 2)
        key = key.reshape(sequence, heads, head_dim).transpose(1, 0, 2)
        value = value.reshape(sequence, heads, head_dim).transpose(1, 0, 2)

        scores = query @ key.transpose(0, 2, 1) / math.sqrt(head_dim)
        causal = np.triu(np.ones((sequence, sequence), dtype=bool), k=1)
        scores = np.where(causal, -np.inf, scores)
        attention = _softmax(scores)

        context = (attention @ value).transpose(1, 0, 2).reshape(sequence, heads * head_dim)
        output = (
            context @ self._weights.get(f"{prefix}.attn.out.weight").T
            + self._bias(f"{prefix}.attn.out.bias", self.config.hidden_dim)
        )
        entropy = float(
            -np.sum(attention * np.log(np.maximum(attention, 1e-12)), axis=-1).mean()
        )
        return output, entropy

    def mlp(self, values: np.ndarray, prefix: str) -> np.ndarray:
        gate = _silu(
            values @ self._weights.get(f"{prefix}.mlp.gate.weight").T
            + self._bias(f"{prefix}.mlp.gate.bias", self.config.ffn_dim)
        )
        up = (
            values @ self._weights.get(f"{prefix}.mlp.up.weight").T
            + self._bias(f"{prefix}.mlp.up.bias", self.config.ffn_dim)
        )
        return (
            (gate * up) @ self._weights.get(f"{prefix}.mlp.down.weight").T
            + self._bias(f"{prefix}.mlp.down.bias", self.config.hidden_dim)
        )

    def _encode(
        self, token_ids: Sequence[int], *, domain: str = "general"
    ) -> Tuple[np.ndarray, float]:
        """Run every layer and return the final normed hidden states.

        Extracted from :meth:`forward` so a caller that needs the pre-head
        hidden state reads it from the same code path, never from a copy.
        """
        ids = np.asarray(list(token_ids), dtype=np.int64)
        if ids.ndim != 1 or ids.size == 0:
            raise ValueError("token_ids must be a non-empty 1-D sequence")
        if ids.size > self.config.max_seq_len:
            raise ValueError(
                f"sequence length {ids.size} exceeds max_seq_len {self.config.max_seq_len}"
            )
        if int(ids.min()) < 0 or int(ids.max()) >= self.config.vocab_size:
            raise ValueError("token id outside [0, vocab_size)")

        sequence = int(ids.size)
        hidden = self.config.hidden_dim
        values = (
            self._weights.get("embedding.weight")[ids]
            + self._weights.get("position.weight")[:sequence]
        ).astype("float64")
        values = self._check(values, "embedding")

        entropy_total = 0.0
        for layer in range(self.config.num_layers):
            prefix = f"layers.{layer}"
            normed = self.layer_norm(
                values,
                self._bias(f"{prefix}.norm1.scale", hidden),
                self._bias(f"{prefix}.norm1.bias", hidden),
            )
            attended, entropy = self.attention(normed, prefix)
            values = self._check(values + attended, f"{prefix}.attention_residual")
            normed = self.layer_norm(
                values,
                self._bias(f"{prefix}.norm2.scale", hidden),
                self._bias(f"{prefix}.norm2.bias", hidden),
            )
            values = self._check(values + self.mlp(normed, prefix), f"{prefix}.mlp_residual")
            entropy_total += entropy

        values = self.layer_norm(
            values,
            self._bias("final_norm.scale", hidden),
            self._bias("final_norm.bias", hidden),
        )
        return np.asarray(values, dtype="float64"), float(entropy_total)

    def hidden_state(
        self, token_ids: Sequence[int], *, domain: str = "general"
    ) -> np.ndarray:
        """Final normed hidden states, one row per token, shape (seq, hidden_dim)."""
        values, _ = self._encode(token_ids, domain=domain)
        return values

    def forward(self, token_ids: Sequence[int], *, domain: str = "general") -> ForwardOutput:
        """One deterministic forward pass."""
        ids = np.asarray(list(token_ids), dtype=np.int64)
        values, entropy_total = self._encode(token_ids, domain=domain)
        hidden_rms = float(np.sqrt(np.mean(np.square(values))))

        logits = (
            values[-1] @ self._weights.get("lm_head.weight").T
            + self._bias("lm_head.bias", self.config.vocab_size)
        )
        logits = self._check(self._routing.apply(logits, domain), "lm_head")
        probabilities = _softmax(logits)
        return ForwardOutput(
            token_ids=tuple(int(token) for token in ids),
            logits=np.asarray(logits, dtype="float64"),
            probabilities=np.asarray(probabilities, dtype="float64"),
            domain=str(domain),
            attention_entropy=entropy_total / max(1, self.config.num_layers),
            hidden_rms=hidden_rms,
            next_token_id=int(np.argmax(probabilities)),
        )

    def fingerprint(self) -> str:
        """SHA-256 over every weight digest and bias block, order-independent."""
        digest = hashlib.sha256()
        records = self._weights.records()
        for name in sorted(records):
            digest.update(name.encode("utf-8"))
            digest.update(bytes.fromhex(records[name].sha256))
        for name in sorted(self._biases):
            digest.update(name.encode("utf-8"))
            digest.update(bytes.fromhex(tensor_sha256(self._biases[name].values)))
        return digest.hexdigest()

    def inspection_manifest(self) -> Dict[str, Any]:
        """Deterministic, JSON-safe identity for every parameter block.

        ``fingerprint()`` deliberately covers weights and calibration only. This
        manifest adds the routing offsets, per-block SHA-256 values and the
        declared/live byte counts, so an inspection can prove that all four
        routing domains are present and bounded without changing the fingerprint
        used by existing checkpoints.
        """
        specs = build_parameter_specs(self.config)
        records = self._weights.records()
        counts = summarize_parameter_counts(specs)
        entries: List[Dict[str, Any]] = []
        calibration_digest = hashlib.sha256()

        for spec in specs:
            if spec.kind == WEIGHT:
                record = records.get(spec.name)
                if record is None:
                    raise KeyError(f"missing weight tensor: {spec.name!r}")
                values = self._weights.get(spec.name)
                sha256 = record.sha256
                nbytes = record.nbytes
                peak = float(np.max(np.abs(values))) if values.size else 0.0
                l2 = float(np.linalg.norm(values.ravel())) if values.size else 0.0
            else:
                vector = self._biases.get(spec.name)
                if vector is None:
                    raise KeyError(f"missing calibration block: {spec.name!r}")
                values = vector.values
                sha256 = tensor_sha256(values)
                nbytes = int(values.nbytes)
                peak = float(np.max(np.abs(values))) if values.size else 0.0
                l2 = float(np.linalg.norm(values))
                calibration_digest.update(spec.name.encode("utf-8"))
                calibration_digest.update(bytes.fromhex(sha256))
            entries.append(
                {
                    "name": spec.name,
                    "kind": spec.kind,
                    "role": spec.role,
                    "shape": list(spec.shape),
                    "sha256": sha256,
                    "nbytes": int(nbytes),
                    "declared_nbytes": int(spec.storage_bytes),
                    "finite": bool(np.all(np.isfinite(values))),
                    "l2": round(l2, 9),
                    "peak": round(peak, 9),
                }
            )

        routing_digest = hashlib.sha256()
        routing_digest.update(f"cap={self._routing.cap:.12g}".encode("utf-8"))
        routing_params = 0
        for domain in sorted(self._routing.domains):
            offsets = np.asarray(self._routing.offset_for(domain), dtype="float64")
            routing_params += int(offsets.size)
            routing_digest.update(domain.encode("utf-8"))
            routing_digest.update(np.ascontiguousarray(offsets).tobytes())

        identity = hashlib.sha256()
        identity.update(self._weights.digest().encode("utf-8"))
        identity.update(calibration_digest.hexdigest().encode("utf-8"))
        identity.update(routing_digest.hexdigest().encode("utf-8"))

        return {
            "contract": "niblit.native-parameter-inspection/1",
            "model_id": self.config.model_id,
            "fingerprint": self.fingerprint(),
            "identity_digest": identity.hexdigest(),
            "weights_digest": self._weights.digest(),
            "calibration_digest": calibration_digest.hexdigest(),
            "routing_digest": routing_digest.hexdigest(),
            "counts": {
                **counts,
                "spec_count": len(specs),
                "weight_tensors": len(records),
                "calibration_blocks": len(self._biases),
                "routing_params": routing_params,
                "total_with_routing": int(counts["total_params"]) + routing_params,
            },
            "routing": {
                **self._routing.inspect(),
                "params": routing_params,
            },
            "entries": entries,
        }

    def save(self, directory: str | Path) -> Path:
        root = Path(directory)
        root.mkdir(parents=True, exist_ok=True)
        self._weights.save(root / "weights")
        bias_payload = {
            name: {
                "role": vector.role,
                "cap": vector.cap,
                "sha256": tensor_sha256(vector.values),
                "values": [float(value) for value in vector.values],
            }
            for name, vector in sorted(self._biases.items())
        }
        (root / "biases.json").write_text(json.dumps(bias_payload, indent=2, sort_keys=True), encoding="utf-8")
        routing_payload = {
            "cap": self._routing.cap,
            "size": len(self._routing.offset_for(self.config.routing_domains[0])),
            "values": {
                domain: [float(value) for value in self._routing.offset_for(domain)]
                for domain in self._routing.domains
            },
        }
        (root / "routing.json").write_text(json.dumps(routing_payload, indent=2, sort_keys=True), encoding="utf-8")
        (root / "config.json").write_text(json.dumps(self.config.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        return root

    @classmethod
    def load(cls, directory: str | Path) -> "NativeParameterSet":
        root = Path(directory)
        config = NativeLLMConfig.from_dict(json.loads((root / "config.json").read_text(encoding="utf-8")))
        weights = WeightStore.load(root / "weights", verify=config.verify_sha256)
        bias_payload = json.loads((root / "biases.json").read_text(encoding="utf-8"))
        biases = {
            name: BiasVector(
                name=name,
                values=np.asarray(entry["values"], dtype="float64"),
                role=str(entry.get("role", "projection_bias")),
                cap=entry.get("cap"),
            )
            for name, entry in bias_payload.items()
        }
        routing_payload = json.loads((root / "routing.json").read_text(encoding="utf-8"))
        domains = tuple(routing_payload.get("values", {})) or config.routing_domains
        routing = RoutingBiasTable(domains, int(routing_payload["size"]), cap=float(routing_payload["cap"]))
        for domain, values in routing_payload.get("values", {}).items():
            routing.set(domain, values)
        return cls(config, weights, biases, routing)


def build_parameters(config: Optional[NativeLLMConfig] = None, *, seed: Optional[int] = None) -> NativeParameterSet:
    """Build a deterministic parameter set for *config* (default: shipped config)."""
    config = config if config is not None else NativeLLMConfig()
    group = build_parameter_specs(config)
    weights = initialize_weights(group, seed=config.seed if seed is None else seed)

    biases: Dict[str, BiasVector] = {}
    for spec in group:
        if spec.kind == BIAS:
            biases[spec.name] = BiasVector.zeros(spec.name, spec.numel)
        elif spec.kind == NORM_SCALE:
            biases[spec.name] = BiasVector.ones(spec.name, spec.numel)
        elif spec.kind == NORM_BIAS:
            biases[spec.name] = BiasVector.zeros(spec.name, spec.numel, role="norm_bias")

    routing = RoutingBiasTable(
        config.routing_domains, config.vocab_size, cap=config.routing_bias_cap
    )
    # The first domain is the neutral baseline (all-zero offset). Later domains
    # receive a deterministic, cap-clamped offset so the router is exercised
    # without introducing randomness or an unbounded domain signal.
    for index, domain in enumerate(config.routing_domains[1:], start=1):
        amplitude = config.routing_bias_cap * (index / max(1, len(config.routing_domains)))
        routing.set(
            domain,
            [amplitude * math.sin((position + 1) * 0.7) for position in range(config.vocab_size)],
        )
    return NativeParameterSet(config, weights, biases, routing)


__all__ = [
    "BiasInvariantError",
    "DEFAULT_CONFIG_PATH",
    "ForwardOutput",
    "NativeLLMConfig",
    "NativeParameterSet",
    "NonFiniteActivationError",
    "build_parameter_specs",
    "build_parameters",
    "default_config_path",
]
