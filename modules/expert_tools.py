"""``modules/expert_tools.py`` — other models as a function, not a personality.

``consult_expert`` is offered to the native model as a tool. The handler asks a
named expert a self-contained question, caps the answer before it re-enters the
native context, and refuses a second hop in the same turn. The expert never
receives the user's session: only the question it was given.

Contract: ``niblit.expert/1``.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

from modules.chat_router import DelegationBudget, DelegationError

CONTRACT = "niblit.expert/1"
TOOL_NAME = "consult_expert"
DEFAULT_EXPERT_TOKENS = 256
DEFAULT_EXPERT_CHARS = 2400


class ExpertUnavailable(RuntimeError):
    """No expert could answer; the caller must answer from what it has."""


def build_schema(experts: Iterable[str]) -> dict[str, Any]:
    """OpenAI tool schema; the expert enum comes from the registry."""
    expert_ids = [str(e) for e in experts or () if str(e)]
    return {
        "type": "function",
        "function": {
            "name": "consult_expert",
            "description": ("Ask one larger local model a self-contained question. Use for "
                            "heavy reasoning, maths, or long-context analysis. The expert does "
                            "not see the conversation."),
            "parameters": {
                "type": "object",
                "properties": {
                    "expert": {"type": "string", "enum": expert_ids or [""]},
                    "question": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "want": {"type": "string", "enum": ["answer", "outline", "critique"]},
                },
                "required": ["expert", "question"],
                "additionalProperties": False,
            },
        },
    }


class ExpertDelegation:
    """One-hop delegation with a hard cap on what comes back."""

    def __init__(
        self,
        *,
        gateway_factory: Callable[[], Any] | None = None,
        experts: Iterable[str] = (),
        max_tokens: int = DEFAULT_EXPERT_TOKENS,
        max_chars: int = DEFAULT_EXPERT_CHARS,
        budget: DelegationBudget | None = None,
        timeout_seconds: int = 180,
    ) -> None:
        self._gateway_factory = gateway_factory
        self.experts = [str(e) for e in experts or () if str(e)]
        self.max_tokens = max(16, int(max_tokens))
        self.max_chars = max(200, int(max_chars))
        self.budget = budget or DelegationBudget()
        self.timeout_seconds = int(timeout_seconds)

    def _gateway(self) -> Any:
        if self._gateway_factory is not None:
            return self._gateway_factory()
        from modules.native_inference_gateway import get_native_inference_gateway
        return get_native_inference_gateway()

    def consult(
        self,
        expert: str,
        question: str,
        *,
        want: str = "answer",
        correlation_id: str = "",
    ) -> dict[str, Any]:
        expert = str(expert or "").strip()
        question = str(question or "").strip()
        if not expert:
            raise ExpertUnavailable("an expert id is required")
        if not question:
            raise ExpertUnavailable("a self-contained question is required")
        if want not in ("answer", "outline", "critique"):
            raise ExpertUnavailable(f"unknown want {want!r}")
        if self.experts and expert not in self.experts:
            raise ExpertUnavailable(f"unknown expert {expert!r}")

        hop = self.budget.consume(expert, correlation_id=correlation_id)
        prompt = question if want == "answer" else f"{want}: {question}"
        try:
            response = self._gateway().chat(
                [{"role": "user", "content": prompt}],
                max_tokens=self.max_tokens,
                correlation_id=correlation_id or None,
                expected_model_id=expert,
            )
        except Exception as exc:  # gateway refusals are expected, not crashes
            raise ExpertUnavailable(f"{type(exc).__name__}: {exc}") from exc

        text = str(response.get("text") or "").strip()
        truncated = len(text) > self.max_chars
        if truncated:
            text = text[: self.max_chars].rstrip()
        return {
            "contract": CONTRACT,
            "expert": expert,
            "want": want,
            "answer": text,
            "truncated": truncated,
            "chars": len(text),
            "correlation_id": str(response.get("correlation_id") or hop.get("correlation_id") or ""),
            "model_id": str(response.get("model_id") or ""),
        }

    def __call__(self, **arguments: Any) -> dict[str, Any]:
        """Tool-dispatch entry point: the loop passes the validated keywords."""
        return self.consult(
            str(arguments.get("expert") or ""),
            str(arguments.get("question") or ""),
            want=str(arguments.get("want") or "answer"),
        )

    def handle_tool_call(self, call: Mapping[str, Any]) -> dict[str, Any]:
        """Accept an OpenAI-style tool call and return its tool result."""
        function = (call.get("function") or {}) if isinstance(call, Mapping) else {}
        raw_args = function.get("arguments") if isinstance(function, Mapping) else None
        if isinstance(raw_args, str):
            import json
            try:
                args = json.loads(raw_args)
            except ValueError as exc:
                raise ExpertUnavailable("tool arguments are not JSON") from exc
        elif isinstance(raw_args, Mapping):
            args = raw_args
        else:
            args = {}
        return self.consult(
            str(args.get("expert") or ""),
            str(args.get("question") or ""),
            want=str(args.get("want") or "answer"),
            correlation_id=str((call.get("correlation_id") if isinstance(call, Mapping) else "") or ""),
        )


def available_experts() -> list[str]:
    """Experts that can answer right now.

    A delegation is answered by the active binding (the gateway refuses any
    other id with ``model_not_active``), so only that model is offered. An
    inactive model is not advertised as an expert it cannot be.
    """
    try:
        from modules.native_llm_api import get_native_registry

        models = get_native_registry().list_models()
    except Exception:
        return []
    experts: list[str] = []
    for model in models:
        if not isinstance(model, Mapping) or not model.get("active"):
            continue
        model_id = str(model.get("model_id") or "")
        capabilities = [str(c) for c in (model.get("capabilities") or [])]
        if model_id and (not capabilities or "chat" in capabilities):
            experts.append(model_id)
    return experts


def register_expert_tools(
    loop: Any,
    *,
    experts: Iterable[str] | None = None,
    max_tokens: int = DEFAULT_EXPERT_TOKENS,
    max_chars: int = DEFAULT_EXPERT_CHARS,
) -> list[str]:
    """Offer ``consult_expert`` on the live governed loop; returns what was added.

    Nothing is registered when no expert can answer, so the model is never
    shown a capability that would only be refused. The loop withdraws the tool
    from the offered surface once a hop is consumed, so the one-hop cap holds
    where the tool is offered and not only inside :class:`ExpertDelegation`.
    """
    expert_ids = [str(e) for e in (available_experts() if experts is None else experts) if str(e)]
    if not expert_ids:
        return []

    def factory() -> ExpertDelegation:
        # A fresh instance per turn: the hop budget is per-turn, not per-process.
        return ExpertDelegation(experts=expert_ids, max_tokens=max_tokens,
                                max_chars=max_chars)

    loop.register_delegation_tool(
        TOOL_NAME,
        factory,
        build_schema(expert_ids),
        metadata={
            "provider": "native_llm",
            "scope": "native_runtime",
            "category": "expert consultation",
            "keywords": ["expert", "consult", "delegate", "prove", "derive",
                         "analyse", "analyze", "critique", "maths", "reasoning"],
        },
    )
    return [TOOL_NAME]


__all__ = [
    "CONTRACT", "TOOL_NAME", "DelegationError", "ExpertDelegation",
    "ExpertUnavailable", "available_experts", "build_schema", "register_expert_tools",
]
