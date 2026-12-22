"""Dataset reading and identity, shared by the runner and the evaluator.

One reader for both, so a training sample and an evaluation sample can never be
tokenised two different ways.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

from modules.native_llm.model import NativeLLMConfig


def sample_text(payload: Dict[str, Any]) -> str:
    for key in ("text", "content", "prompt"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            if key == "prompt":
                answer = payload.get("answer") or payload.get("completion") or ""
                return f"{value}\n{answer}".strip()
            return value
    user = payload.get("user") or payload.get("instruction")
    assistant = payload.get("assistant") or payload.get("output") or payload.get("response")
    if isinstance(user, str) and user.strip():
        return f"{user}\n{assistant or ''}".strip()
    return ""


def tokenise(text: str, config: NativeLLMConfig) -> List[int]:
    """Deterministic byte tokens, the same mapping the pipeline uses."""
    data = text.encode("utf-8")[: config.max_seq_len]
    return [byte % config.vocab_size for byte in data]


def read_records(path: str | Path) -> List[Dict[str, Any]]:
    """Every JSON object line in a dataset file, in file order."""
    source = Path(path)
    records: List[Dict[str, Any]] = []
    for number, line in enumerate(source.read_text(encoding="utf-8-sig").splitlines(), 1):
        if not line.strip():
            continue
        try:
            payload = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"dataset line {number} is not JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"dataset line {number} is not an object")
        records.append(payload)
    return records


def tokenised_samples(path: str | Path, config: NativeLLMConfig) -> List[List[int]]:
    samples: List[List[int]] = []
    for payload in read_records(path):
        tokens = tokenise(sample_text(payload), config)
        if len(tokens) >= 2:
            samples.append(tokens)
    return samples


def sha256_file(path: str | Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def dataset_identity(path: str | Path, config: NativeLLMConfig) -> Dict[str, Any]:
    """What the dataset is, in a form two runs can be compared by.

    A byte hash alone says "same file". This also says how many records the file
    produced and how they tokenise, which is what makes two experiments
    comparable after a tokeniser change.
    """
    source = Path(path)
    records = read_records(source)
    samples = [
        tokenise(sample_text(payload), config) for payload in records
    ]
    usable = [tokens for tokens in samples if len(tokens) >= 2]
    digest = hashlib.sha256()
    for tokens in usable:
        digest.update(",".join(str(token) for token in tokens).encode("ascii"))
        digest.update(b"\n")
    return {
        "path": str(source),
        "bytes_sha256": sha256_file(source),
        "records": len(records),
        "usable_records": len(usable),
        "tokenised_sha256": digest.hexdigest(),
        "tokens_total": sum(len(tokens) for tokens in usable),
        "vocab_size": int(config.vocab_size),
        "max_seq_len": int(config.max_seq_len),
    }
