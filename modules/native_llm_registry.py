"""Core-owned unified model registry and versioned model profiles.

Niblit Core is the single authority for model registration, validation,
profile management, activation, deactivation, and rollback.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from modules.gguf_validator import compute_file_sha256, inspect_gguf_file


def _read_json_file(path: Path, default: Any = None) -> Any:
    try:
        if not path.is_file():
            return default
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def _atomic_write_json(path: Path, payload: Any) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=False), encoding="utf-8")
    os.replace(tmp, path)

#: A model is either the one that answers turns (``primary``) or one a primary
#: may consult through ``consult_expert`` (``expert``). Roles are how the roster
#: and the gateway agree on what a non-active verified model is allowed to do.
SUPPORTED_ROLES = ("primary", "expert")

SUPPORTED_CAPABILITIES = (
    "chat",
    "embeddings",
    "reranking",
    "structured_extraction",
    "code_generation",
    "tool_planning",
    "vision",
    "evaluation",
)


class RegistryError(ValueError):
    """Raised on invalid model registry or profile operations."""


@dataclass
class ModelProfile:
    profile_id: str
    version: int
    model_id: str
    model_path: str
    runtime_binary: str = ""
    runtime_binary_hash: str = ""
    runtime_version: str = ""
    model_hash: str = ""
    ctx_size: int = 4096
    n_threads: int = 4
    n_gpu_layers: int = -1
    n_batch: int = 1024
    n_ubatch: int = 512
    kv_cache_k: str = "f16"
    kv_cache_v: str = "f16"
    temperature: float = 0.2
    timeout_seconds: int = 180
    memory_required_mb: int = 0
    supported_features: list[str] = field(default_factory=lambda: ["chat", "streaming"])
    endpoint: str = "http://127.0.0.1:8791"
    health_strategy: str = "http_get_health"
    validated: bool = False
    validation_error: str = ""
    created_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RegisteredModelRecord:
    model_id: str
    name: str
    family: str = ""
    architecture: str = ""
    model_format: str = "gguf"
    version: str = "1.0"
    quantization: str = ""
    source_provenance: str = "local"
    license: str = "unknown"
    file_path: str = ""
    file_size: int = 0
    sha256: str = ""
    tokenizer: str = ""
    context_window: int = 4096
    capabilities: list[str] = field(default_factory=lambda: ["chat"])
    runtime_requirements: dict[str, Any] = field(default_factory=dict)
    hardware_compatibility: dict[str, Any] = field(default_factory=dict)
    availability_status: str = "available"
    validation_status: str = "unverified"  # unverified | verified | failed
    validation_error: str = ""
    active: bool = False
    role: str = "primary"
    active_profile_id: str = ""
    previous_profile_id: str = ""
    registered_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class NativeModelRegistry:
    """Thread-safe Core authority for models and versioned profiles."""

    def __init__(self, store_path: str | Path | None = None) -> None:
        if store_path is not None:
            self.path = Path(store_path)
        else:
            data_dir = Path(os.getenv("NIBLIT_DATA_DIR") or (Path(__file__).resolve().parents[1] / "runtime" / "r21-data"))
            self.path = data_dir / "native_llm_registry.json"
        self._lock = threading.RLock()
        self._models: dict[str, RegisteredModelRecord] = {}
        self._profiles: dict[str, list[ModelProfile]] = {}
        self._load()

    def _load(self) -> None:
        raw = _read_json_file(self.path, default={})
        if not isinstance(raw, dict):
            return
        for mid, mdata in (raw.get("models") or {}).items():
            if isinstance(mdata, dict):
                self._models[mid] = RegisteredModelRecord(**{
                    k: v for k, v in mdata.items() if k in RegisteredModelRecord.__dataclass_fields__
                })
        for mid, plist in (raw.get("profiles") or {}).items():
            if isinstance(plist, list):
                self._profiles[mid] = [
                    ModelProfile(**{k: v for k, v in p.items() if k in ModelProfile.__dataclass_fields__})
                    for p in plist if isinstance(p, dict)
                ]

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "niblit.native-llm-registry/1",
            "updated_at": time.time(),
            "models": {k: v.to_dict() for k, v in self._models.items()},
            "profiles": {k: [p.to_dict() for p in plist] for k, plist in self._profiles.items()},
        }
        _atomic_write_json(self.path, payload)

    def list_models(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for m in self._models.values():
                item = m.to_dict()
                item["profiles"] = [p.to_dict() for p in self._profiles.get(m.model_id, [])]
                out.append(item)
            return out

    def get_model(self, model_id: str) -> dict[str, Any] | None:
        with self._lock:
            m = self._models.get(model_id)
            if not m:
                return None
            item = m.to_dict()
            item["profiles"] = [p.to_dict() for p in self._profiles.get(model_id, [])]
            return item

    def register_model(
        self,
        *,
        model_id: str,
        name: str,
        file_path: str = "",
        model_format: str = "gguf",
        family: str = "",
        source_provenance: str = "local",
        license: str = "unknown",
        capabilities: list[str] | None = None,
        validate_now: bool = False,
        expected_sha256: str | None = None,
        role: str = "primary",
    ) -> dict[str, Any]:
        mid = model_id.strip()
        if not mid:
            raise RegistryError("model_id is required")
        role = (role or "primary").strip().lower()
        if role not in SUPPORTED_ROLES:
            raise RegistryError(f"unknown role {role!r}; known roles are {', '.join(SUPPORTED_ROLES)}")
        caps = [c for c in (capabilities or ["chat"]) if c in SUPPORTED_CAPABILITIES] or ["chat"]
        with self._lock:
            rec = self._models.get(mid) or RegisteredModelRecord(
                model_id=mid,
                name=name.strip() or mid,
                family=family.strip(),
                model_format=model_format.strip().lower() or "gguf",
                source_provenance=source_provenance.strip() or "local",
                license=license.strip() or "unknown",
                file_path=file_path.strip(),
                capabilities=caps,
                role=role,
            )
            if name.strip():
                rec.name = name.strip()
            if family.strip():
                rec.family = family.strip()
            if file_path.strip():
                rec.file_path = file_path.strip()
            if license.strip():
                rec.license = license.strip()
            rec.capabilities = caps
            rec.role = role
            if rec.file_path and Path(rec.file_path).is_file():
                rec.file_size = Path(rec.file_path).stat().st_size
                rec.availability_status = "available"
            elif rec.source_provenance == "local":
                rec.availability_status = "missing"
            self._models[mid] = rec
            if validate_now and rec.model_format == "gguf" and rec.file_path:
                self._validate_locked(mid, expected_sha256=expected_sha256, compute_hash=True)
            else:
                self._save()
            return self.get_model(mid) or rec.to_dict()

    def _validate_locked(
        self,
        model_id: str,
        *,
        expected_sha256: str | None = None,
        compute_hash: bool = True,
    ) -> dict[str, Any]:
        rec = self._models.get(model_id)
        if not rec:
            raise RegistryError(f"unknown_model:{model_id}")
        if rec.model_format == "gguf":
            res = inspect_gguf_file(rec.file_path, compute_hash=compute_hash, expected_sha256=expected_sha256)
            if not res.valid:
                rec.validation_status = "failed"
                rec.validation_error = res.error
                rec.availability_status = "missing" if res.error == "file_not_found" else "invalid"
                self._save()
                return res.to_dict()
            rec.architecture = res.architecture
            rec.family = rec.family or res.architecture
            rec.quantization = res.quantization
            rec.file_size = res.file_size
            if res.sha256:
                rec.sha256 = res.sha256
            rec.tokenizer = res.tokenizer_model
            if res.context_length > 0:
                rec.context_window = res.context_length
            rec.availability_status = "available"
            rec.validation_status = "verified"
            rec.validation_error = ""
            # Ensure a default validated v1 profile exists
            if not self._profiles.get(model_id):
                self._create_profile_locked(
                    model_id=model_id,
                    ctx_size=min(8192, rec.context_window or 4096),
                    validate=True,
                )
            self._save()
            return res.to_dict()

        # Non-GGUF formats have no structural validator here, so this check is
        # honest about what it proves: the artifact exists and, when it is a
        # file, its digest. It used to mark any record "verified" without even
        # looking at the path, which made "verified" mean nothing.
        path = Path(rec.file_path) if rec.file_path else None
        if path is None or not path.exists():
            rec.validation_status = "failed"
            rec.validation_error = "file_not_found"
            rec.availability_status = "missing"
            self._save()
            return {
                "valid": False,
                "model_id": model_id,
                "format": rec.model_format,
                "error": "file_not_found",
            }
        if path.is_file():
            if expected_sha256:
                digest = compute_file_sha256(path)
                if digest != expected_sha256:
                    rec.validation_status = "failed"
                    rec.validation_error = "digest_mismatch"
                    self._save()
                    return {
                        "valid": False,
                        "model_id": model_id,
                        "format": rec.model_format,
                        "error": "digest_mismatch",
                    }
                rec.sha256 = digest
            elif compute_hash:
                rec.sha256 = compute_file_sha256(path)
        rec.validation_status = "verified"
        rec.validation_error = ""
        rec.availability_status = "available"
        self._save()
        return {
            "valid": True,
            "model_id": model_id,
            "format": rec.model_format,
            "note": "existence and digest only; this format has no structural validator",
        }

    def validate_model(
        self,
        model_id: str,
        *,
        expected_sha256: str | None = None,
        compute_hash: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            return self._validate_locked(model_id, expected_sha256=expected_sha256, compute_hash=compute_hash)

    def _create_profile_locked(
        self,
        *,
        model_id: str,
        ctx_size: int = 4096,
        n_threads: int = 4,
        n_gpu_layers: int = -1,
        n_batch: int = 1024,
        n_ubatch: int = 512,
        kv_cache_k: str = "f16",
        kv_cache_v: str = "f16",
        endpoint: str = "http://127.0.0.1:8791",
        validate: bool = True,
    ) -> ModelProfile:
        rec = self._models.get(model_id)
        if not rec:
            raise RegistryError(f"unknown_model:{model_id}")
        existing = self._profiles.setdefault(model_id, [])
        next_ver = (max((p.version for p in existing), default=0) + 1)
        runtime_bin = os.getenv("NIBLIT_LLAMA_SERVER_BIN", "").strip()
        runtime_hash = ""
        if runtime_bin and Path(runtime_bin).is_file():
            runtime_hash = compute_file_sha256(runtime_bin)
        vram_mb = max(256, int(round(rec.file_size / (1024 * 1024))) + 512) if rec.file_size else 0
        valid = bool(validate and rec.validation_status == "verified" and ctx_size > 0)
        prof = ModelProfile(
            profile_id=f"{model_id}:v{next_ver}:{uuid.uuid4().hex[:6]}",
            version=next_ver,
            model_id=model_id,
            model_path=rec.file_path,
            runtime_binary=runtime_bin,
            runtime_binary_hash=runtime_hash,
            model_hash=rec.sha256,
            ctx_size=int(ctx_size),
            n_threads=int(n_threads),
            n_gpu_layers=int(n_gpu_layers),
            n_batch=int(n_batch),
            n_ubatch=int(n_ubatch),
            kv_cache_k=kv_cache_k,
            kv_cache_v=kv_cache_v,
            memory_required_mb=vram_mb,
            supported_features=list(rec.capabilities),
            endpoint=endpoint,
            validated=valid,
            validation_error="" if valid else "model_unverified_or_invalid_params",
        )
        existing.append(prof)
        if not rec.active_profile_id and prof.validated:
            rec.active_profile_id = prof.profile_id
        self._save()
        return prof

    def create_profile(self, model_id: str, **kwargs: Any) -> dict[str, Any]:
        with self._lock:
            return self._create_profile_locked(model_id=model_id, **kwargs).to_dict()

    def record_runtime_identity(self, model_id: str, runtime_version: str) -> dict[str, Any]:
        """Pin the executing runtime version onto the active profile.

        Called on activation so an answer can be traced to model + profile +
        runtime. A blank version is recorded as ``"unknown"`` rather than
        silently left looking verified.
        """
        with self._lock:
            rec = self._models.get(model_id)
            if not rec:
                raise RegistryError(f"unknown_model:{model_id}")
            version = (runtime_version or "").strip() or "unknown"
            for profile in self._profiles.get(model_id, []):
                if profile.profile_id == rec.active_profile_id:
                    profile.runtime_version = version
            self._save()
            return self.get_model(model_id) or rec.to_dict()

    def set_active_profile(self, model_id: str, profile_id: str) -> dict[str, Any]:
        """Point a model at one of its validated profiles without activating it.

        Activation is a separate, exclusive decision (one model answers turns).
        This is how a model's *current* profile — for example the one carrying
        its own llama-server endpoint — is chosen while it stays inactive.
        """
        with self._lock:
            rec = self._models.get(model_id)
            if not rec:
                raise RegistryError(f"unknown_model:{model_id}")
            target = next(
                (p for p in self._profiles.get(model_id, []) if p.profile_id == profile_id),
                None,
            )
            if target is None:
                raise RegistryError(f"unknown_profile:{profile_id}")
            if not target.validated:
                raise RegistryError(f"profile_not_validated:{profile_id}")
            rec.active_profile_id = target.profile_id
            self._save()
            return self.get_model(model_id) or rec.to_dict()

    def activate_model(self, model_id: str, *, profile_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            rec = self._models.get(model_id)
            if not rec:
                raise RegistryError(f"unknown_model:{model_id}")
            if rec.validation_status != "verified":
                raise RegistryError(f"cannot_activate_unverified_model:{model_id}")
            profiles = self._profiles.get(model_id, [])
            target = None
            if profile_id:
                target = next((p for p in profiles if p.profile_id == profile_id), None)
            elif rec.active_profile_id:
                target = next((p for p in profiles if p.profile_id == rec.active_profile_id), None)
            elif profiles:
                target = profiles[-1]
            if not target or not target.validated:
                raise RegistryError(f"no_validated_profile_for:{model_id}")
            if rec.active_profile_id and rec.active_profile_id != target.profile_id:
                rec.previous_profile_id = rec.active_profile_id
            rec.active_profile_id = target.profile_id
            for other in self._models.values():
                if other.model_id != model_id:
                    other.active = False
            rec.active = True
            self._save()
            return self.get_model(model_id) or rec.to_dict()

    def deactivate_model(self, model_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._models.get(model_id)
            if not rec:
                raise RegistryError(f"unknown_model:{model_id}")
            rec.active = False
            self._save()
            return self.get_model(model_id) or rec.to_dict()

    def rollback_profile(self, model_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._models.get(model_id)
            if not rec:
                raise RegistryError(f"unknown_model:{model_id}")
            if not rec.previous_profile_id:
                raise RegistryError(f"no_previous_profile_for:{model_id}")
            prev = next(
                (p for p in self._profiles.get(model_id, []) if p.profile_id == rec.previous_profile_id and p.validated),
                None,
            )
            if not prev:
                raise RegistryError(f"previous_profile_not_validated:{rec.previous_profile_id}")
            current = rec.active_profile_id
            rec.active_profile_id = prev.profile_id
            rec.previous_profile_id = current
            self._save()
            return self.get_model(model_id) or rec.to_dict()

    def discover_local_ggufs(self, models_dir: str | Path | None = None, *, validate: bool = False) -> list[dict[str, Any]]:
        root = Path(models_dir or os.getenv("NIBLIT_GGUF_MODEL_DIR") or (Path(__file__).resolve().parents[1] / "models"))
        if not root.is_dir():
            return []
        discovered: list[dict[str, Any]] = []
        for path in sorted(root.glob("*.gguf")):
            if path.name.lower().startswith("mmproj"):
                continue
            mid = path.stem.lower()
            caps = ["chat", "streaming"]
            if "coder" in mid:
                caps.extend(["code_generation", "tool_planning"])
            if "gemma-3" in mid:
                caps.append("vision")
            rec = self.register_model(
                model_id=mid,
                name=path.stem,
                file_path=str(path),
                model_format="gguf",
                source_provenance="local_disk",
                capabilities=caps,
                validate_now=validate,
            )
            discovered.append(rec)
        return discovered
