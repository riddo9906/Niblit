"""``modules/chat_router.py`` — decide where a turn is answered, deterministically.

v0 is rule-based on purpose: traces do not yet justify a model call, and a
classifier that costs latency on every turn would be a regression. The output
schema is fixed so a schema-constrained model can replace the rules later
without changing any caller.

Exactly one delegation hop is allowed per turn (:class:`DelegationBudget`).

Contract: ``niblit.route/1``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping

CONTRACT = "niblit.route/1"
ROUTES = ("native", "expert", "coder", "tool", "cloud")

#: JSON schema for a model-produced route (llama.cpp ``response_format``).
ROUTE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "route": {"type": "string", "enum": list(ROUTES)},
        "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        "reason": {"type": "string", "maxLength": 200},
        "expert": {"type": ["string", "null"]},
    },
    "required": ["route", "confidence", "reason", "expert"],
    "additionalProperties": False,
}

_CODE_MARKERS = (
    "```", "traceback (most recent call last)", "typeerror", "valueerror",
    "syntaxerror", "def ", "class ", "import ", "function(", "npm ", "cargo ",
    "pytest", "git diff", "stack trace",
)
_TOOL_MARKERS = (
    "search the web", "look up", "latest", "today's", "news", "browse",
    "read the file", "open the file", "run the tests", "check the repo",
    "send an email", "book ", "order ", "deploy", "restart the service",
)
#: Whole-word code signals; a substring match would catch prose ("classification").
_CODE_WORDS = ("code", "function", "class", "bug", "compile", "exception",
               "syntax", "traceback", "stack")

_EXPERT_MARKERS = (
    "prove", "derive", "step by step", "analyse", "analyze", "compare in depth",
    "design a", "architecture", "trade-off", "tradeoff", "why does",
)


class RouteSchemaError(ValueError):
    """A model-produced route did not match :data:`ROUTE_SCHEMA`."""


class DelegationError(RuntimeError):
    """A second delegation hop in one turn was attempted."""


def route_schema() -> dict[str, Any]:
    """Return a copy so callers cannot mutate the shared schema."""
    return json.loads(json.dumps(ROUTE_SCHEMA))


def response_format() -> dict[str, Any]:
    """``response_format`` payload accepted by llama.cpp / vLLM."""
    return {"type": "json_schema",
            "json_schema": {"name": "niblit_route", "schema": route_schema(), "strict": True}}


def _result(route: str, confidence: float, reason: str, expert: str | None = None) -> dict[str, Any]:
    return {"contract": CONTRACT, "route": route, "confidence": round(float(confidence), 2),
            "reason": reason, "expert": expert}


def decide(
    text: str,
    *,
    has_attachments: bool = False,
    has_tools: bool = True,
    experts: Iterable[str] = (),
    active_model: str = "",
) -> dict[str, Any]:
    """Choose a route from the message alone (no model call)."""
    message = str(text or "").strip()
    expert_ids = [str(e) for e in experts or () if str(e)]
    if not message:
        return _result("native", 0.30, "empty message; nothing to route")

    lowered = message.lower()

    if has_attachments:
        return _result("tool", 0.70, "attachments need the document tool")

    code_hits = sum(1 for marker in _CODE_MARKERS if marker in lowered)
    code_hits += sum(1 for word in _CODE_WORDS if re.search(rf"\b{word}\b", lowered))
    if code_hits:
        return _result("coder", min(0.95, 0.55 + 0.10 * code_hits),
                       f"code markers present ({code_hits})")

    tool_hits = sum(1 for marker in _TOOL_MARKERS if marker in lowered)
    if tool_hits:
        if not has_tools:
            return _result("native", 0.45, "tool intent but no tools are available")
        return _result("tool", min(0.9, 0.55 + 0.10 * tool_hits),
                       f"tool intent present ({tool_hits})")

    expert_hits = sum(1 for marker in _EXPERT_MARKERS if marker in lowered)
    long_enough = len(message) > 1200
    if (expert_hits or long_enough) and expert_ids:
        return _result(
            "expert",
            min(0.9, 0.55 + 0.10 * expert_hits + (0.05 if long_enough else 0.0)),
            f"reasoning-heavy request ({expert_hits} markers, {len(message)} chars)",
            expert=expert_ids[0],
        )

    return _result("native", 0.75, "ordinary conversational turn")


def parse_route(raw: Any) -> dict[str, Any]:
    """Validate a model-produced route; raises :class:`RouteSchemaError`."""
    if isinstance(raw, Mapping):
        data: Any = dict(raw)
    else:
        text = str(raw or "").strip()
        if text.startswith("```"):
            text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
            text = re.sub(r"\s*```$", "", text).strip()
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise RouteSchemaError("route is not JSON") from exc
    if not isinstance(data, Mapping):
        raise RouteSchemaError("route must be a JSON object")

    route = str(data.get("route") or "")
    if route not in ROUTES:
        raise RouteSchemaError(f"unknown route {route!r}")
    try:
        confidence = float(data.get("confidence"))
    except (TypeError, ValueError) as exc:
        raise RouteSchemaError("confidence must be numeric") from exc
    if not 0.0 <= confidence <= 1.0:
        raise RouteSchemaError("confidence out of range")
    reason = str(data.get("reason") or "")
    if len(reason) > 200:
        raise RouteSchemaError("reason exceeds 200 characters")
    expert = data.get("expert")
    if expert is not None and not isinstance(expert, str):
        raise RouteSchemaError("expert must be a string or null")
    return {"contract": CONTRACT, "route": route, "confidence": round(confidence, 2),
            "reason": reason, "expert": expert}


@dataclass
class DelegationBudget:
    """One expert hop per turn, enforced rather than documented."""

    max_hops: int = 1
    hops: list[dict[str, Any]] = field(default_factory=list)

    def allow(self) -> bool:
        return len(self.hops) < max(0, int(self.max_hops))

    def consume(self, expert: str, *, correlation_id: str = "") -> dict[str, Any]:
        if not self.allow():
            raise DelegationError("delegation_limit: at most one expert hop per turn")
        record = {"expert": str(expert or ""), "correlation_id": str(correlation_id or "")}
        self.hops.append(record)
        return record
