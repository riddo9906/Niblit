"""End-to-end native pipeline: tokens -> parameters -> logits -> memory proposal.

Memory ownership stays one-way (``docs/MEMORY_OWNERSHIP.md``):

* Core produces an **authoritative** proposal (``derived=False``) carrying the
  provenance fields the contract requires;
* a Cloud index produces a **derivative** proposal (``derived=True``) that names
  the Core ``doc_id`` it was built from.

This module never writes ``niblit_memory.json`` or ``memory_intel``. It hands a
proposal to a caller-supplied :class:`MemoryPort`, which is what keeps the
parameter architecture a computation layer rather than a second authority.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Protocol, Sequence, Tuple, Union

from .model import (
    DEFAULT_CONFIG_PATH,
    NativeLLMConfig,
    NativeParameterSet,
    build_parameters,
    default_config_path,
)
from .training import (
    MAX_STEPS_PER_CALL,
    AdaptationReport,
    TrainingConfig,
    default_training_config,
    run_adaptation_steps,
)

EMBEDDING_DIM = 384
EMBEDDING_MODEL = "intfloat/multilingual-e5-small"
QUERY_PREFIX = "query: "
PASSAGE_PREFIX = "passage: "
# Preprocessing identity. Cloud compares this string before it accepts a vector
# into the derivative index: a vector produced under a different preprocessing
# contract is not comparable and must be re-indexed, never merged.
PREPROCESSING_VERSION = "niblit.e5-prefix/1"
PROPOSAL_CONTRACT = "niblit.memory-proposal/1"
# The hashing embedder is a contract-compatible stand-in for the real e5 weights,
# so every payload labels it. A fallback is never presented as a semantic match.
EMBEDDING_FALLBACK = True

class MemoryBridgeError(ValueError):
    """The native memory bridge contract is missing, malformed or inconsistent."""


@dataclass(frozen=True)
class NativeMemoryBridge:
    """Validated ``niblit.native-memory-bridge/1`` contract.

    The config file is the authority for the bridge identity. Python constants
    remain for compatibility, but they are checked against this contract at
    pipeline construction so a profile edit cannot silently split Core and
    Cloud into different embedding spaces.
    """

    contract: str
    authority: str
    derived: bool
    embedding_dim: int
    preprocessing_version: str
    require_unit_norm: bool
    query_prefix: str
    passage_prefix: str
    embedding_model: str = EMBEDDING_MODEL

    @classmethod
    def from_config(cls, path: str | Path | None = None) -> "NativeMemoryBridge":
        target = Path(path) if path is not None else Path(default_config_path())
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise MemoryBridgeError(f"cannot read native memory bridge config: {target}") from exc
        if not isinstance(payload, dict):
            raise MemoryBridgeError("native memory bridge config must be an object")
        bridge = payload.get("native_memory_bridge")
        if not isinstance(bridge, dict):
            raise MemoryBridgeError("native_memory_bridge block is required")
        memory = payload.get("memory_contract")
        if memory is not None and not isinstance(memory, dict):
            raise MemoryBridgeError("memory_contract block must be an object")
        memory = memory or {}

        contract = str(bridge.get("contract", "")).strip()
        if contract != "niblit.native-memory-bridge/1":
            raise MemoryBridgeError(f"unsupported bridge contract: {contract!r}")
        authority = str(bridge.get("authority", "")).strip()
        if authority != "niblit-core":
            raise MemoryBridgeError("only niblit-core may own the bridge authority")
        if bridge.get("derived") is not True:
            raise MemoryBridgeError("native memory bridge must be derived")
        try:
            dim = int(bridge.get("embedding_dim"))
        except (TypeError, ValueError) as exc:
            raise MemoryBridgeError("embedding_dim must be an integer") from exc
        if dim != EMBEDDING_DIM:
            raise MemoryBridgeError(
                f"bridge embedding_dim {dim} does not match the {EMBEDDING_DIM}-d contract"
            )
        preprocessing = str(bridge.get("preprocessing_version", "")).strip()
        if preprocessing != PREPROCESSING_VERSION:
            raise MemoryBridgeError(
                f"unsupported preprocessing_version: {preprocessing!r}"
            )
        if bridge.get("require_unit_norm") is not True:
            raise MemoryBridgeError("the bridge must require unit-norm vectors")

        if memory:
            if str(memory.get("authority", "")).strip() != authority:
                raise MemoryBridgeError("memory_contract authority disagrees with the bridge")
            if memory.get("derived") is not True:
                raise MemoryBridgeError("memory_contract must be derived")
            try:
                memory_dim = int(memory.get("embedding_dim", dim))
            except (TypeError, ValueError) as exc:
                raise MemoryBridgeError(
                    "memory_contract embedding_dim must be an integer"
                ) from exc
            if memory_dim != dim:
                raise MemoryBridgeError("memory_contract embedding_dim disagrees with the bridge")
            if str(memory.get("preprocessing_version", preprocessing)).strip() != preprocessing:
                raise MemoryBridgeError(
                    "memory_contract preprocessing_version disagrees with the bridge"
                )
            if str(memory.get("embedding_model", EMBEDDING_MODEL)).strip() != EMBEDDING_MODEL:
                raise MemoryBridgeError("memory_contract embedding_model is not the e5 contract")

        query_prefix = str(memory.get("query_prefix", QUERY_PREFIX))
        passage_prefix = str(memory.get("passage_prefix", PASSAGE_PREFIX))
        if query_prefix != QUERY_PREFIX or passage_prefix != PASSAGE_PREFIX:
            raise MemoryBridgeError("memory_contract prefixes disagree with the e5 contract")

        return cls(
            contract=contract,
            authority=authority,
            derived=True,
            embedding_dim=dim,
            preprocessing_version=preprocessing,
            require_unit_norm=True,
            query_prefix=query_prefix,
            passage_prefix=passage_prefix,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract": self.contract,
            "authority": self.authority,
            "derived": self.derived,
            "embedding_dim": self.embedding_dim,
            "preprocessing_version": self.preprocessing_version,
            "require_unit_norm": self.require_unit_norm,
            "query_prefix": self.query_prefix,
            "passage_prefix": self.passage_prefix,
            "embedding_model": self.embedding_model,
        }


PIPELINE_ADAPTATION_CONTRACT = "niblit.pipeline-adaptation/1"
# The training layer already caps steps per call; this caps how many calls the
# pipeline remembers. A long-running session therefore cannot grow an unbounded
# in-process adaptation log, and the newest runs are the ones kept.
MAX_ADAPTATION_HISTORY = 32

# A persisted audit snapshot is a small operator artifact, not a log sink: the
# whole document must stay readable in one bounded read. It carries adaptation
# telemetry only (losses, fingerprints, step counts), never memory content, so it
# can be inspected, diffed and archived without exposing what the model saw.
ADAPTATION_AUDIT_CONTRACT = "niblit.adaptation-audit/1"
MAX_ADAPTATION_AUDIT_BYTES = 1_048_576
# Core memory is the only authority (``docs/MEMORY_OWNERSHIP.md``). An audit is a
# derivative of training telemetry, so these destination names are refused:
# writing adaptation state there would forge a second memory authority.
_MEMORY_AUTHORITY_NAMES = frozenset({"niblit_memory.json", "memory_intel"})


def _refuse_memory_authority_path(path: Path) -> None:
    """Refuse an audit destination that belongs to the memory authority."""
    for part in path.parts:
        if part.strip().lower() in _MEMORY_AUTHORITY_NAMES:
            raise ValueError(
                "adaptation audit must not be written to the memory authority "
                f"({part!r})"
            )


class AdaptationDisabled(RuntimeError):
    """Adaptation was requested on a pipeline that has not opted in."""


def _flag(raw: Any, default: bool) -> bool:
    """Parse a JSON flag strictly, so ``"false"`` never enables a switch.

    ``bool("false")`` is ``True``; for an opt-in switch that would fail open, so
    only a real boolean, a truthy numeric or a recognised string counts.
    """
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(raw, (int, float)):
        return raw == 1
    return default


_TOKEN_CACHE: Dict[Tuple[int, int], int] = {}


def text_sha256(text: str) -> str:
    """SHA-256 of the UTF-8 text; the provenance key used by both stores."""
    return hashlib.sha256(str(text).encode("utf-8")).hexdigest()


def memory_doc_id(text: str) -> str:
    """Canonical ``mem-<sha256[..24]>`` doc id from the memory contract."""
    return f"mem-{text_sha256(text)[:24]}"


@dataclass(frozen=True)
class PipelineAdaptation:
    """Opt-in adaptation policy for one :class:`NativeLLMPipeline`.

    Adaptation is **off by default**: a pipeline built from the shipped profile
    can tokenise, score and propose, but cannot move a weight until a caller
    enables it explicitly. The disabled default is the fail-closed choice —
    nothing in this module mutates parameters on its own.

    ``default_steps`` is the budget one :meth:`NativeLLMPipeline.adapt` call
    uses when the caller passes no ``steps``, and ``max_steps_per_call`` the
    ceiling a caller can ask for. Neither may exceed
    :data:`modules.native_llm.training.MAX_STEPS_PER_CALL`, so a profile edit
    can lower the ceiling but never raise the hard bound.

    ``max_history_entries`` bounds the in-process ring *and* how much of a
    persisted audit snapshot is adopted on load. It can only narrow
    :data:`MAX_ADAPTATION_HISTORY`, never widen it, so a profile edit cannot turn
    the bounded ring back into an unbounded log.
    """

    enabled: bool = False
    default_steps: int = 1
    max_steps_per_call: int = MAX_STEPS_PER_CALL
    record_history: bool = True
    max_history_entries: int = MAX_ADAPTATION_HISTORY

    def __post_init__(self) -> None:
        if not isinstance(self.default_steps, int) or isinstance(self.default_steps, bool):
            raise ValueError("default_steps must be a positive integer")
        if not isinstance(self.max_steps_per_call, int) or isinstance(
            self.max_steps_per_call, bool
        ):
            raise ValueError("max_steps_per_call must be a positive integer")
        if self.default_steps < 1:
            raise ValueError("default_steps must be a positive integer")
        if self.max_steps_per_call < 1:
            raise ValueError("max_steps_per_call must be a positive integer")
        if self.max_steps_per_call > MAX_STEPS_PER_CALL:
            raise ValueError(
                f"max_steps_per_call must not exceed {MAX_STEPS_PER_CALL}"
            )
        if self.default_steps > self.max_steps_per_call:
            raise ValueError("default_steps must not exceed max_steps_per_call")
        if not isinstance(self.max_history_entries, int) or isinstance(
            self.max_history_entries, bool
        ):
            raise ValueError("max_history_entries must be a positive integer")
        if self.max_history_entries < 1:
            raise ValueError("max_history_entries must be a positive integer")
        if self.max_history_entries > MAX_ADAPTATION_HISTORY:
            raise ValueError(
                f"max_history_entries must not exceed {MAX_ADAPTATION_HISTORY}"
            )

    @property
    def ceiling(self) -> int:
        """Effective per-call step ceiling, never above the hard bound."""
        return min(int(self.max_steps_per_call), MAX_STEPS_PER_CALL)

    @classmethod
    def from_dict(cls, payload: Any) -> "PipelineAdaptation":
        block: Any = payload
        if isinstance(payload, dict) and isinstance(payload.get("pipeline_adaptation"), dict):
            block = payload["pipeline_adaptation"]
        if not isinstance(block, dict):
            return cls()
        return cls(
            enabled=_flag(block.get("enabled"), False),
            default_steps=int(block.get("default_steps", 1)),
            max_steps_per_call=int(block.get("max_steps_per_call", MAX_STEPS_PER_CALL)),
            record_history=_flag(block.get("record_history"), True),
            max_history_entries=int(
                block.get("max_history_entries", MAX_ADAPTATION_HISTORY)
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract": PIPELINE_ADAPTATION_CONTRACT,
            "enabled": self.enabled,
            "default_steps": self.default_steps,
            "max_steps_per_call": self.max_steps_per_call,
            "record_history": self.record_history,
            "max_history_entries": self.max_history_entries,
            "ceiling": self.ceiling,
        }


def default_pipeline_adaptation(path: str | Path | None = None) -> PipelineAdaptation:
    """Load the ``pipeline_adaptation`` block, falling back to the safe default.

    A missing or malformed profile must not enable adaptation, so every failure
    path returns :class:`PipelineAdaptation` defaults (``enabled=False``).
    """
    target = Path(path) if path is not None else Path(default_config_path())
    if not target.is_file():
        return PipelineAdaptation()
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return PipelineAdaptation()
    if not isinstance(payload, dict):
        return PipelineAdaptation()
    try:
        return PipelineAdaptation.from_dict(payload)
    except (TypeError, ValueError):
        return PipelineAdaptation()


def _token_for_byte(byte: int, vocab_size: int) -> int:
    key = (byte, vocab_size)
    token = _TOKEN_CACHE.get(key)
    if token is None:
        digest = hashlib.blake2b(bytes((byte,)), digest_size=4).digest()
        token = int.from_bytes(digest, "big") % vocab_size
        _TOKEN_CACHE[key] = token
    return token


def embed_384(
    text: str,
    *,
    prefix: str = PASSAGE_PREFIX,
    bridge: Optional[NativeMemoryBridge] = None,
) -> Tuple[float, ...]:
    """Deterministic hashing embedder for the rebuildable derivative index.

    This is a *contract-compatible* embedder, not a semantic model: it exists so
    Core and Cloud agree on dimensions, prefixes and normalisation while the
    real ``intfloat/multilingual-e5-small`` weights are absent. A fallback of
    this kind must be labelled as such by the caller, never presented as a
    semantic match. When a validated ``bridge`` is supplied, its dimension and
    prefixes are authoritative; the module constants are only the standalone
    compatibility defaults.
    """
    allowed_prefixes = (
        (bridge.query_prefix, bridge.passage_prefix)
        if bridge is not None
        else (QUERY_PREFIX, PASSAGE_PREFIX)
    )
    dim = bridge.embedding_dim if bridge is not None else EMBEDDING_DIM
    if prefix not in allowed_prefixes:
        raise ValueError(f"unsupported e5 prefix: {prefix!r}")
    payload = f"{prefix}{text}".encode("utf-8")
    vector = [0.0] * dim
    for offset in range(0, len(payload), 4):
        chunk = payload[offset : offset + 4]
        digest = hashlib.blake2b(chunk + offset.to_bytes(4, "big"), digest_size=8).digest()
        index = int.from_bytes(digest[:4], "big") % dim
        sign = 1.0 if digest[4] & 1 else -1.0
        vector[index] += sign * (digest[5] / 255.0 + 0.05)
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return tuple(round(value / norm, 12) for value in vector)


@dataclass(frozen=True)
class MemoryProposal:
    """A provenance-complete memory record handed to a :class:`MemoryPort`."""

    doc_id: str
    text_sha256: str
    vector: Tuple[float, ...]
    authority: str = "niblit-core"
    derived: bool = False
    source_doc_id: Optional[str] = None
    domain: str = "general"
    score: float = 0.0
    bridge: Optional["NativeMemoryBridge"] = field(
        default=None, repr=False, compare=False
    )

    def __post_init__(self) -> None:
        expected_authority = self.bridge.authority if self.bridge is not None else "niblit-core"
        if self.authority != expected_authority:
            raise ValueError(f"only {expected_authority} may author memory proposals")
        dim = self.bridge.embedding_dim if self.bridge is not None else EMBEDDING_DIM
        if len(self.vector) != dim:
            raise ValueError(f"embedding must be {dim}-d")
        if not self.doc_id.startswith("mem-") or len(self.doc_id) != 28:
            raise ValueError("doc_id must be 'mem-' + 24 hex characters")
        if self.derived and not self.source_doc_id:
            raise ValueError("a derivative proposal must name its source doc_id")
        if not self.derived and self.source_doc_id:
            raise ValueError("an authoritative proposal must not claim a derived source")
        if not math.isfinite(self.score):
            raise ValueError("score must be finite")
        if self.bridge is not None and self.bridge.require_unit_norm:
            norm = math.sqrt(sum(value * value for value in self.vector))
            if abs(norm - 1.0) > 1e-6:
                raise ValueError("bridged memory proposal must be unit norm")

    def _embedding_contract(self) -> Dict[str, Any]:
        bridge = self.bridge
        return {
            "model": bridge.embedding_model if bridge is not None else EMBEDDING_MODEL,
            "dim": bridge.embedding_dim if bridge is not None else EMBEDDING_DIM,
            "query_prefix": bridge.query_prefix if bridge is not None else QUERY_PREFIX,
            "passage_prefix": bridge.passage_prefix if bridge is not None else PASSAGE_PREFIX,
            "fallback": EMBEDDING_FALLBACK,
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "doc_id": self.doc_id,
            "authority": self.authority,
            "derived": self.derived,
            "source_doc_id": self.source_doc_id,
            "text_sha256": self.text_sha256,
            "embedding": self._embedding_contract(),
            "vector_norm": round(math.sqrt(sum(value * value for value in self.vector)), 9),
            "domain": self.domain,
            "score": round(self.score, 9),
        }

    def to_index_payload(self) -> Dict[str, Any]:
        """Full transfer payload for a Cloud derivative index (includes the vector).

        :meth:`to_dict` stays a human-readable summary; this is the one shape a
        Cloud adapter may persist, and it carries every provenance field
        ``docs/MEMORY_OWNERSHIP.md`` requires plus the explicit fallback label.
        """
        return {
            "contract": PROPOSAL_CONTRACT,
            "doc_id": self.doc_id,
            "authority": self.authority,
            "derived": self.derived,
            "source_doc_id": self.source_doc_id,
            "text_sha256": self.text_sha256,
            "domain": self.domain,
            "score": round(self.score, 9),
            "vector": [float(value) for value in self.vector],
            "vector_norm": round(
                math.sqrt(sum(value * value for value in self.vector)), 9
            ),
            "embedding": {
                **self._embedding_contract(),
                "preprocessing_version": (
                    self.bridge.preprocessing_version
                    if self.bridge is not None
                    else PREPROCESSING_VERSION
                ),
            },
        }


class MemoryPort(Protocol):
    """Sink for proposals. Implementations own persistence, never this module."""

    def record(self, proposal: MemoryProposal) -> None:  # pragma: no cover - protocol
        ...


class RecordingMemoryPort:
    """In-process port for tests and dry runs; writes nothing to disk."""

    def __init__(self) -> None:
        self.proposals: List[MemoryProposal] = []

    def record(self, proposal: MemoryProposal) -> None:
        self.proposals.append(proposal)

    def __len__(self) -> int:
        return len(self.proposals)


def _architecture_source(config: NativeLLMConfig) -> Path:
    """The profile file *config* describes, or the default profile.

    A config built in memory has no file association, so the default profile
    supplies the bridge contract. A config that *does* name a source must still
    match that file: a mutated copy would otherwise be validated against, and
    silently adopt, a bridge belonging to an architecture it no longer
    describes. Refusing there is what keeps the bridge and the architecture
    profile provably the same document.
    """
    source = config.source_path
    if source is None:
        return Path(default_config_path())
    source = Path(source)
    try:
        recorded = NativeLLMConfig.load(source)
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        # A missing file, invalid JSON, or undecodable bytes all mean the same
        # thing here: the profile cannot be checked against this config, so the
        # guard refuses rather than surfacing the decoder's raw error.
        raise ValueError(
            f"architecture profile for this config is unreadable: {source}"
        ) from exc
    if recorded != config:
        raise ValueError(
            "config no longer matches its architecture profile "
            f"({source}); reload it from that file or pass config_path"
        )
    return source


class NativeLLMPipeline:
    """Runnable native pipeline bound to one parameter set."""

    def __init__(
        self,
        config: Optional[NativeLLMConfig] = None,
        *,
        config_path: str | Path | None = None,
        parameters: Optional[NativeParameterSet] = None,
        seed: Optional[int] = None,
        memory_port: Optional[MemoryPort] = None,
        adaptation: Optional[PipelineAdaptation] = None,
        memory_bridge: Optional[NativeMemoryBridge] = None,
    ) -> None:
        if config is not None and config_path is not None:
            raise ValueError("pass either config or config_path, not both")
        if config is not None:
            # The bridge must come from the same file the config describes, not
            # from whatever profile the default path happens to hold.
            self.config = config
            architecture_path = _architecture_source(config)
        else:
            architecture_path = (
                Path(config_path) if config_path is not None else Path(default_config_path())
            )
            self.config = NativeLLMConfig.load(architecture_path)
        self.parameters = parameters if parameters is not None else build_parameters(self.config, seed=seed)
        configured_bridge = NativeMemoryBridge.from_config(architecture_path)
        if memory_bridge is not None and memory_bridge != configured_bridge:
            raise MemoryBridgeError("explicit memory bridge disagrees with the architecture config")
        self.memory_bridge = memory_bridge if memory_bridge is not None else configured_bridge
        self.memory_port: MemoryPort = memory_port if memory_port is not None else RecordingMemoryPort()
        self.adaptation: PipelineAdaptation = (
            adaptation if adaptation is not None else default_pipeline_adaptation()
        )
        self._adaptation_history: List[Dict[str, Any]] = []

    @classmethod
    def from_directory(cls, directory: str | Path, *, memory_port: Optional[MemoryPort] = None) -> "NativeLLMPipeline":
        parameters = NativeParameterSet.load(directory)
        return cls(parameters.config, parameters=parameters, memory_port=memory_port)

    def tokenize(self, text: str) -> List[int]:
        """Deterministic byte-level tokenisation into the configured vocabulary."""
        tokens = [
            _token_for_byte(byte, self.config.vocab_size)
            for byte in str(text).encode("utf-8")
        ]
        if not tokens:
            tokens = [0]
        return tokens[: self.config.max_seq_len]

    def score(self, text: str, *, domain: str = "general") -> Dict[str, Any]:
        """Run the full forward pass and return a JSON-safe summary."""
        token_ids = self.tokenize(text)
        output = self.parameters.forward(token_ids, domain=domain)
        summary = output.to_dict()
        summary["model_id"] = self.config.model_id
        summary["text_sha256"] = text_sha256(text)
        summary["hidden_dim"] = self.config.hidden_dim
        return summary

    def propose(
        self,
        text: str,
        *,
        domain: str = "general",
        derived: bool = False,
        source_doc_id: Optional[str] = None,
    ) -> MemoryProposal:
        """Score *text* and hand a provenance-complete proposal to the port."""
        summary = self.score(text, domain=domain)
        top = summary.get("top_tokens") or []
        vector = embed_384(
            text,
            prefix=self.memory_bridge.passage_prefix,
            bridge=self.memory_bridge,
        )
        if len(vector) != self.memory_bridge.embedding_dim:
            raise MemoryBridgeError("proposal vector does not match the bridge dimension")
        if self.memory_bridge.require_unit_norm:
            norm = math.sqrt(sum(value * value for value in vector))
            if abs(norm - 1.0) > 1e-6:
                raise MemoryBridgeError("proposal vector is not unit norm")
        proposal = MemoryProposal(
            doc_id=memory_doc_id(text),
            text_sha256=text_sha256(text),
            vector=vector,
            authority=self.memory_bridge.authority,
            derived=derived,
            source_doc_id=source_doc_id,
            domain=domain,
            score=float(top[0]["probability"]) if top else 0.0,
            bridge=self.memory_bridge,
        )
        self.memory_port.record(proposal)
        return proposal

    def propose_derivative(self, text: str, *, domain: str = "general") -> MemoryProposal:
        """Build the Cloud-side derivative row for a Core-authored text."""
        return self.propose(
            text,
            domain=domain,
            derived=True,
            source_doc_id=memory_doc_id(text),
        )

    def save(self, directory: str | Path) -> Path:
        return self.parameters.save(directory)

    # ── bounded adaptation ──────────────────────────────────────────────
    def training_config(self) -> TrainingConfig:
        """The training block, narrowed to this pipeline's step ceiling.

        Learning rate, norm clip and frozen roles come from the profile's
        ``training`` block; only the step budget is narrowed by the adapt policy,
        so a profile cannot smuggle in a larger per-call budget than the hard
        bound allows.
        """
        configured = default_training_config()
        ceiling = self.adaptation.ceiling
        return replace(
            configured,
            steps_per_call=min(int(self.adaptation.default_steps), ceiling),
            max_steps_per_call=ceiling,
        )

    def _bounded_steps(self, config: TrainingConfig, requested: int) -> int:
        """Validate a requested budget before anything is mutated."""
        if not isinstance(requested, int) or isinstance(requested, bool) or requested < 1:
            raise ValueError("steps must be a positive integer")
        ceiling = min(int(config.max_steps_per_call), MAX_STEPS_PER_CALL)
        budget = min(int(self.adaptation.max_steps_per_call), ceiling)
        if requested > budget:
            raise ValueError(
                f"steps ({requested}) exceeds the bounded maximum ({budget})"
            )
        return requested

    def adapt(
        self,
        step_source: Union[Callable[[int], Any], Sequence[Any]],
        *,
        steps: Optional[int] = None,
        config: Optional[TrainingConfig] = None,
        frozen: Sequence[str] = (),
        checkpoint_dir: str | Path | None = None,
    ) -> AdaptationReport:
        """Run a bounded adaptation batch and return its audit report.

        ``step_source`` is either a callable ``(index) -> (loss, gradients)`` or
        a finite sequence of such samples. A sequence shorter than the requested
        budget is refused *before* the first step, so a caller never gets a
        partially applied batch because it miscounted its samples.

        Every guard from :func:`~modules.native_llm.training.run_adaptation_steps`
        applies unchanged: the norm clip, the weight-only write boundary (bias
        and norm blocks stay immutable), the frozen roles from the profile's
        ``training`` block, and the hard step ceiling. Nothing here touches the
        memory port, ``niblit_memory.json``, ``memory_intel`` or broker state.
        """
        if not self.adaptation.enabled:
            raise AdaptationDisabled(
                "adaptation is disabled for this pipeline; set "
                "pipeline_adaptation.enabled in the architecture profile or pass "
                "PipelineAdaptation(enabled=True)"
            )
        active = config if config is not None else self.training_config()
        requested = self._bounded_steps(
            active, self.adaptation.default_steps if steps is None else steps
        )
        if callable(step_source):
            provide: Callable[[int], Any] = step_source  # type: ignore[assignment]
        else:
            supplied = list(step_source)
            if len(supplied) < requested:
                raise ValueError(
                    f"steps ({requested}) exceeds the {len(supplied)} supplied "
                    "adaptation samples"
                )
            provide = supplied.__getitem__
        report = run_adaptation_steps(
            self.parameters,
            provide,
            steps=requested,
            config=active,
            frozen=frozen,
            checkpoint_dir=checkpoint_dir,
        )
        if self.adaptation.record_history:
            self._remember_adaptation(report)
        return report

    def _remember_adaptation(self, report: AdaptationReport) -> None:
        """Append one bounded, JSON-safe summary of a completed batch."""
        self._adaptation_history.append(
            {
                "model_id": self.config.model_id,
                "requested_steps": report.requested_steps,
                "completed_steps": report.completed_steps,
                "initial_loss": report.initial_loss,
                "final_loss": report.final_loss,
                "initial_fingerprint": report.initial_fingerprint,
                "final_fingerprint": report.final_fingerprint,
                "changed": report.changed,
                "loss_trajectory": [float(value) for value in report.loss_trajectory],
                "parameter_partition_before": dict(report.initial_partition or {}),
                "parameter_partition_after": dict(report.final_partition or {}),
                "rollback_policy": report.rollback_policy,
                "rollback_applied": report.rollback_applied,
            }
        )
        limit = int(self.adaptation.max_history_entries)
        if len(self._adaptation_history) > limit:
            del self._adaptation_history[:-limit]

    def adaptation_telemetry(self) -> Dict[str, Any]:
        """Aggregates over the bounded history, safe to log or return.

        Derived from the remembered runs only, so a pipeline built with
        ``record_history=False`` reports zeros rather than implying measurements
        it never kept.
        """
        completed = 0
        changed_runs = 0
        first_loss: Optional[float] = None
        last_loss: Optional[float] = None
        for entry in self._adaptation_history:
            completed += int(entry.get("completed_steps") or 0)
            if entry.get("changed"):
                changed_runs += 1
            initial = entry.get("initial_loss")
            final = entry.get("final_loss")
            if first_loss is None and initial is not None:
                first_loss = float(initial)
            if final is not None:
                last_loss = float(final)
        latest = self._adaptation_history[-1] if self._adaptation_history else {}
        return {
            "runs": len(self._adaptation_history),
            "completed_steps": completed,
            "changed_runs": changed_runs,
            "first_loss": first_loss,
            "last_loss": last_loss,
            "change_detected": changed_runs > 0,
            "parameter_fingerprint": self.parameters.fingerprint(),
            "parameter_partition_before": dict(latest.get("parameter_partition_before") or {}),
            "parameter_partition_after": dict(latest.get("parameter_partition_after") or {}),
            "rollback_policy": latest.get("rollback_policy", "restore_initial_parameters_on_error"),
            "rollback_applied": bool(latest.get("rollback_applied", False)),
        }

    def adaptation_summary(self) -> Dict[str, Any]:
        """Current policy plus the bounded history of completed batches."""
        return {
            "contract": PIPELINE_ADAPTATION_CONTRACT,
            "model_id": self.config.model_id,
            "policy": self.adaptation.to_dict(),
            "max_history": self.adaptation.max_history_entries,
            "runs": len(self._adaptation_history),
            "telemetry": self.adaptation_telemetry(),
            "history": [dict(entry) for entry in self._adaptation_history],
        }

    # ── auditable snapshots ─────────────────────────────────────────────
    def adaptation_audit(self) -> Dict[str, Any]:
        """The bounded, JSON-safe audit document for this pipeline.

        Contains the policy, the telemetry aggregate and at most
        ``max_history_entries`` runs. It deliberately carries no text, no tokens
        and no memory payload: an audit of *training*, not of content.
        """
        return {
            "contract": ADAPTATION_AUDIT_CONTRACT,
            "adaptation_contract": PIPELINE_ADAPTATION_CONTRACT,
            "model_id": self.config.model_id,
            "policy": self.adaptation.to_dict(),
            "max_history": self.adaptation.max_history_entries,
            "telemetry": self.adaptation_telemetry(),
            "history": [dict(entry) for entry in self._adaptation_history],
        }

    def write_adaptation_audit(self, path: str | Path) -> Path:
        """Persist the audit snapshot to a caller-supplied path, atomically.

        The caller owns the destination: this never defaults to a project file,
        never writes ``niblit_memory.json`` or ``memory_intel``, and refuses a
        snapshot larger than :data:`MAX_ADAPTATION_AUDIT_BYTES`. The write goes to
        a sibling temporary file and is then renamed, so a crash mid-write cannot
        leave a half-parsed audit behind.
        """
        target = Path(path)
        _refuse_memory_authority_path(target)
        encoded = json.dumps(
            self.adaptation_audit(), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        if len(encoded) > MAX_ADAPTATION_AUDIT_BYTES:
            raise ValueError(
                "adaptation audit snapshot exceeds "
                f"{MAX_ADAPTATION_AUDIT_BYTES} bytes ({len(encoded)})"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.tmp")
        temporary.write_bytes(encoded)
        os.replace(temporary, target)
        return target

    @staticmethod
    def load_adaptation_audit(path: str | Path) -> Dict[str, Any]:
        """Read and structurally validate a persisted audit snapshot.

        Fails closed on a missing file, an oversized read, invalid JSON or a
        foreign contract: a snapshot from another producer is not silently
        adopted as adaptation history.
        """
        target = Path(path)
        if not target.is_file():
            raise FileNotFoundError(str(target))
        raw = target.read_bytes()
        if len(raw) > MAX_ADAPTATION_AUDIT_BYTES:
            raise ValueError(
                "adaptation audit snapshot exceeds "
                f"{MAX_ADAPTATION_AUDIT_BYTES} bytes ({len(raw)})"
            )
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ValueError("adaptation audit snapshot is not valid JSON") from None
        if not isinstance(payload, dict):
            raise ValueError("adaptation audit snapshot must be a JSON object")
        if payload.get("contract") != ADAPTATION_AUDIT_CONTRACT:
            raise ValueError(
                "unsupported adaptation audit contract: "
                f"{payload.get('contract')!r}"
            )
        history = payload.get("history")
        if not isinstance(history, list) or any(
            not isinstance(entry, dict) for entry in history
        ):
            raise ValueError("adaptation audit history must be a list of objects")
        return payload

    def restore_adaptation_history(self, payload: Dict[str, Any]) -> int:
        """Adopt the newest entries of a loaded audit snapshot.

        Bounded twice: by the snapshot's own ``max_history`` and by this
        pipeline's policy. A snapshot written for a different ``model_id`` is
        refused rather than mixed into this pipeline's history.
        """
        if not isinstance(payload, dict) or payload.get("contract") != ADAPTATION_AUDIT_CONTRACT:
            raise ValueError("not an adaptation audit snapshot")
        model_id = payload.get("model_id")
        if model_id is not None and str(model_id) != self.config.model_id:
            raise ValueError(
                f"audit was written for {model_id!r}, this pipeline serves "
                f"{self.config.model_id!r}"
            )
        entries = [dict(entry) for entry in payload.get("history") or [] if isinstance(entry, dict)]
        limit = int(self.adaptation.max_history_entries)
        self._adaptation_history = entries[-limit:]
        return len(self._adaptation_history)


__all__ = [
    "ADAPTATION_AUDIT_CONTRACT",
    "AdaptationDisabled",
    "MAX_ADAPTATION_AUDIT_BYTES",
    "DEFAULT_CONFIG_PATH",
    "EMBEDDING_DIM",
    "EMBEDDING_MODEL",
    "MAX_ADAPTATION_HISTORY",
    "MemoryBridgeError",
    "MemoryPort",
    "EMBEDDING_FALLBACK",
    "MemoryProposal",
    "NativeLLMPipeline",
    "NativeMemoryBridge",
    "PASSAGE_PREFIX",
    "PIPELINE_ADAPTATION_CONTRACT",
    "PREPROCESSING_VERSION",
    "PROPOSAL_CONTRACT",
    "PipelineAdaptation",
    "QUERY_PREFIX",
    "RecordingMemoryPort",
    "default_config_path",
    "default_pipeline_adaptation",
    "embed_384",
    "memory_doc_id",
    "text_sha256",
]
