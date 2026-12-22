"""A real training objective for Niblit's native model.

Why this file exists: ``modules/native_llm/training.py`` can apply a gradient, and
``modules/native_llm/model.py`` can run a forward pass. Nothing in the repository
produced a gradient, so no training step could ever run. This closes that gap for
the one head whose derivative is exact and cheap: the next-token cross-entropy of
``lm_head``.

Scope, stated plainly:

- Differentiated exactly: ``lm_head.weight`` and ``lm_head.bias``.
- Not differentiated: embedding, attention, MLP and the norm blocks. Those need a
  full backward pass, which does not exist yet. ``apply_update`` reports them as
  skipped, and the experiment record says so.

This is a real objective on real weights. It is a small start, not a complete
training loop, and it must not be described as one.
"""

from __future__ import annotations

from typing import Any, Dict, Sequence, Tuple

import numpy as np

from modules.native_llm.model import NativeParameterSet

OBJECTIVE_CONTRACT = "niblit.foundry.objective/1"
DIFFERENTIATED = ("lm_head.weight", "lm_head.bias")


def next_token_objective(
    parameters: NativeParameterSet,
    token_ids: Sequence[int],
    *,
    domain: str = "general",
) -> Tuple[float, Dict[str, np.ndarray]]:
    """Cross-entropy of the next token, with its exact gradient.

    The last token of the sequence is the target, so a sample needs two tokens or
    more.

    Returns ``(loss, gradients)`` in the exact shape that
    :func:`modules.native_llm.training.run_adaptation_steps` expects from a step
    source. A non-finite value raises, so a bad sample cannot reach the weights.
    """
    ids = [int(token) for token in token_ids]
    if len(ids) < 2:
        raise ValueError("a training sample needs at least two tokens")
    target = ids[-1]

    # The forward pass is the authority on the logits. hidden_state runs the same
    # code path, so the head gradient matches the head that produced the logits.
    forward = parameters.forward(ids, domain=domain)
    probabilities = np.asarray(forward.probabilities, dtype="float64")
    hidden = np.asarray(parameters.hidden_state(ids, domain=domain)[-1], dtype="float64")

    probability = float(probabilities[target])
    if not np.isfinite(probability) or probability <= 0.0:
        raise ValueError("target token has no probability mass; objective is undefined")
    loss = float(-np.log(probability))

    gradient = probabilities.copy()
    gradient[target] -= 1.0
    if not np.all(np.isfinite(gradient)):
        raise ValueError("non-finite gradient from the next-token objective")

    weight = np.outer(gradient, hidden)
    bias = gradient.reshape(-1)
    if not np.all(np.isfinite(weight)) or not np.all(np.isfinite(bias)):
        raise ValueError("non-finite head gradient")

    return loss, {"lm_head.weight": weight, "lm_head.bias": bias}


def describe_objective() -> Dict[str, Any]:
    """Machine-readable statement of what one training step actually trains."""
    return {
        "contract": OBJECTIVE_CONTRACT,
        "objective": "next_token_cross_entropy",
        "differentiated": list(DIFFERENTIATED),
        "not_differentiated": [
            "embedding.weight",
            "position.weight",
            "attention and mlp weights",
            "norm biases",
        ],
        "reason": "no backward pass exists for the inner layers yet",
        "honest_scope": "head-only adaptation; not a full fine-tune",
    }
