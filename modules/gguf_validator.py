"""Pure-Python GGUF binary header/metadata validator & SHA-256 verifier.

Inspects GGUF v2/v3 headers without loading model weights into RAM or VRAM.
"""
from __future__ import annotations

import hashlib
import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

GGUF_MAGIC = b"GGUF"
_MAX_KV_COUNT = 50_000
_MAX_STRING_BYTES = 1024 * 1024
_MAX_ARRAY_SKIP = 5_000_000

# Scalar type sizes (excluding string=8 and array=9)
_SCALAR_STRUCT = {
    0: "<B",   # UINT8
    1: "<b",   # INT8
    2: "<H",   # UINT16
    3: "<h",   # INT16
    4: "<I",   # UINT32
    5: "<i",   # INT32
    6: "<f",   # FLOAT32
    7: "<?",   # BOOL
    10: "<Q",  # UINT64
    11: "<q",  # INT64
    12: "<d",  # FLOAT64
}

_FILE_TYPE_NAMES = {
    0: "ALL_F32",
    1: "MOSTLY_F16",
    2: "MOSTLY_Q4_0",
    3: "MOSTLY_Q4_1",
    7: "MOSTLY_Q8_0",
    8: "MOSTLY_Q5_0",
    9: "MOSTLY_Q5_1",
    10: "MOSTLY_Q2_K",
    11: "MOSTLY_Q3_K_S",
    12: "MOSTLY_Q3_K_M",
    13: "MOSTLY_Q3_K_L",
    14: "MOSTLY_Q4_K_S",
    15: "MOSTLY_Q4_K_M",
    16: "MOSTLY_Q5_K_S",
    17: "MOSTLY_Q5_K_M",
    18: "MOSTLY_Q6_K",
    19: "MOSTLY_IQ2_XXS",
    20: "MOSTLY_IQ2_XS",
    21: "MOSTLY_Q2_K_S",
    22: "MOSTLY_IQ3_XS",
    23: "MOSTLY_IQ3_XXS",
    24: "MOSTLY_IQ1_S",
    25: "MOSTLY_IQ4_NL",
    26: "MOSTLY_IQ3_S",
    27: "MOSTLY_IQ3_M",
    28: "MOSTLY_IQ2_S",
    29: "MOSTLY_IQ2_M",
    30: "MOSTLY_IQ4_XS",
    31: "MOSTLY_IQ1_M",
    32: "MOSTLY_BF16",
}


class GGUFValidationError(ValueError):
    """Raised when a GGUF file fails header or integrity validation."""


@dataclass
class GGUFValidationResult:
    valid: bool
    path: str
    file_size: int
    sha256: str = ""
    gguf_version: int = 0
    tensor_count: int = 0
    kv_count: int = 0
    architecture: str = ""
    model_name: str = ""
    file_type: int | None = None
    quantization: str = ""
    context_length: int = 0
    embedding_length: int = 0
    block_count: int = 0
    tokenizer_model: str = ""
    vocab_size: int = 0
    is_mmproj: bool = False
    metadata_sample: dict[str, Any] = field(default_factory=dict)
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "path": self.path,
            "file_size": self.file_size,
            "sha256": self.sha256,
            "gguf_version": self.gguf_version,
            "tensor_count": self.tensor_count,
            "kv_count": self.kv_count,
            "architecture": self.architecture,
            "model_name": self.model_name,
            "file_type": self.file_type,
            "quantization": self.quantization,
            "context_length": self.context_length,
            "embedding_length": self.embedding_length,
            "block_count": self.block_count,
            "tokenizer_model": self.tokenizer_model,
            "vocab_size": self.vocab_size,
            "is_mmproj": self.is_mmproj,
            "metadata_sample": dict(self.metadata_sample),
            "error": self.error,
        }


def _read_exact(fh: BinaryIO, n: int) -> bytes:
    data = fh.read(n)
    if len(data) != n:
        raise GGUFValidationError("unexpected_eof")
    return data


def _read_string(fh: BinaryIO) -> str:
    (length,) = struct.unpack("<Q", _read_exact(fh, 8))
    if length > _MAX_STRING_BYTES:
        raise GGUFValidationError(f"string_too_large:{length}")
    raw = _read_exact(fh, length)
    return raw.decode("utf-8", errors="replace")


def _read_scalar(fh: BinaryIO, vtype: int) -> Any:
    if vtype == 8:
        return _read_string(fh)
    fmt = _SCALAR_STRUCT.get(vtype)
    if not fmt:
        raise GGUFValidationError(f"unsupported_gguf_value_type:{vtype}")
    size = struct.calcsize(fmt)
    return struct.unpack(fmt, _read_exact(fh, size))[0]


def _skip_or_count_array(fh: BinaryIO, key: str) -> int:
    elem_type, count = struct.unpack("<IQ", _read_exact(fh, 12))
    if count > _MAX_ARRAY_SKIP:
        raise GGUFValidationError(f"array_too_large:{key}:{count}")
    if elem_type == 8:
        for _ in range(count):
            (slen,) = struct.unpack("<Q", _read_exact(fh, 8))
            if slen > _MAX_STRING_BYTES:
                raise GGUFValidationError(f"array_string_too_large:{key}:{slen}")
            fh.seek(slen, os.SEEK_CUR)
    elif elem_type in _SCALAR_STRUCT:
        elem_size = struct.calcsize(_SCALAR_STRUCT[elem_type])
        fh.seek(elem_size * count, os.SEEK_CUR)
    elif elem_type == 9:
        for _ in range(count):
            _skip_or_count_array(fh, key)
    else:
        raise GGUFValidationError(f"unsupported_array_elem_type:{elem_type}")
    return int(count)


def compute_file_sha256(path: str | Path) -> str:
    p = Path(path)
    digest = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def inspect_gguf_file(
    path: str | Path,
    *,
    compute_hash: bool = True,
    expected_sha256: str | None = None,
) -> GGUFValidationResult:
    p = Path(path)
    if not p.is_file():
        return GGUFValidationResult(valid=False, path=str(p), file_size=0, error="file_not_found")
    file_size = p.stat().st_size
    if file_size < 24:
        return GGUFValidationResult(valid=False, path=str(p), file_size=file_size, error="file_too_small")

    meta: dict[str, Any] = {}
    array_counts: dict[str, int] = {}
    try:
        with p.open("rb") as fh:
            magic = _read_exact(fh, 4)
            if magic != GGUF_MAGIC:
                return GGUFValidationResult(valid=False, path=str(p), file_size=file_size, error="invalid_gguf_magic")
            version, tensor_count, kv_count = struct.unpack("<IQQ", _read_exact(fh, 20))
            if version not in (2, 3):
                return GGUFValidationResult(
                    valid=False, path=str(p), file_size=file_size,
                    gguf_version=version, error=f"unsupported_gguf_version:{version}",
                )
            if kv_count > _MAX_KV_COUNT:
                return GGUFValidationResult(
                    valid=False, path=str(p), file_size=file_size,
                    gguf_version=version, error=f"kv_count_exceeded:{kv_count}",
                )
            for _ in range(kv_count):
                key = _read_string(fh)
                (vtype,) = struct.unpack("<I", _read_exact(fh, 4))
                if vtype == 9:
                    array_counts[key] = _skip_or_count_array(fh, key)
                else:
                    val = _read_scalar(fh, vtype)
                    if key.startswith(("general.", "tokenizer.", "clip.")) or any(
                        key.endswith(suf) for suf in (".context_length", ".embedding_length", ".block_count")
                    ):
                        meta[key] = val
    except GGUFValidationError as exc:
        return GGUFValidationResult(valid=False, path=str(p), file_size=file_size, error=str(exc))
    except OSError as exc:
        return GGUFValidationResult(valid=False, path=str(p), file_size=file_size, error=f"io_error:{exc}")

    arch = str(meta.get("general.architecture") or "").strip()
    model_name = str(meta.get("general.name") or p.stem).strip()
    file_type = meta.get("general.file_type")
    quant = _FILE_TYPE_NAMES.get(int(file_type), f"TYPE_{file_type}") if isinstance(file_type, int) else ""
    if not quant:
        upper = p.name.upper()
        for q in ("Q4_K_M", "Q4_K_S", "Q5_K_M", "Q8_0", "Q6_K", "F16", "BF16"):
            if q in upper:
                quant = q
                break

    ctx_len = int(meta.get(f"{arch}.context_length") or 0) if arch else 0
    emb_len = int(meta.get(f"{arch}.embedding_length") or 0) if arch else 0
    blocks = int(meta.get(f"{arch}.block_count") or 0) if arch else 0
    tok_model = str(meta.get("tokenizer.ggml.model") or "").strip()
    vocab_size = int(array_counts.get("tokenizer.ggml.tokens") or 0)
    is_mmproj = arch == "clip" or p.name.lower().startswith("mmproj")

    sha = ""
    if compute_hash or expected_sha256:
        sha = compute_file_sha256(p)
        if expected_sha256 and sha.lower() != expected_sha256.strip().lower():
            return GGUFValidationResult(
                valid=False, path=str(p), file_size=file_size, sha256=sha,
                gguf_version=version, tensor_count=tensor_count, kv_count=kv_count,
                architecture=arch, model_name=model_name, error="sha256_mismatch",
            )

    return GGUFValidationResult(
        valid=True,
        path=str(p),
        file_size=file_size,
        sha256=sha,
        gguf_version=version,
        tensor_count=tensor_count,
        kv_count=kv_count,
        architecture=arch,
        model_name=model_name,
        file_type=int(file_type) if isinstance(file_type, int) else None,
        quantization=quant,
        context_length=ctx_len,
        embedding_length=emb_len,
        block_count=blocks,
        tokenizer_model=tok_model,
        vocab_size=vocab_size,
        is_mmproj=is_mmproj,
        metadata_sample=meta,
    )
