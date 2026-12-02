"""Runnable demo: ``python -m modules.native_llm`` (pure computation, no writes)."""

from __future__ import annotations

import json

from .model import NativeLLMConfig, default_config_path
from .pipeline import NativeLLMPipeline, RecordingMemoryPort


def main() -> None:
    config = NativeLLMConfig.load(default_config_path())
    port = RecordingMemoryPort()
    pipeline = NativeLLMPipeline(config, memory_port=port)
    proposal = pipeline.propose("Niblit native parameter architecture online.")
    report = {
        "model_id": config.model_id,
        "config_path": str(default_config_path()),
        "architecture": {
            "hidden_dim": config.hidden_dim,
            "num_layers": config.num_layers,
            "num_heads": config.num_heads,
            "ffn_dim": config.ffn_dim,
            "vocab_size": config.vocab_size,
            "parameters": config.parameter_count,
            "fingerprint": pipeline.parameters.fingerprint(),
        },
        "forward": pipeline.score("Niblit native parameter architecture online."),
        "memory_proposal": proposal.to_dict(),
        "proposal_count": len(port),
    }
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
