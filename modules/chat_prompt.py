"""``modules/chat_prompt.py`` — the one prompt builder ``/chat`` uses.

``/chat`` never assembles its own message list: it hands the user text, the
stored history and the runtime guidance to :func:`build_chat_prompt`, which
retrieves memory with the existing rules and shapes every segment through
:func:`modules.context_assembler.assemble`. The returned ``budget_report`` is
what the turn trace records.

Memory behaviour is unchanged on purpose: retrieval is
:func:`modules.memory_laboratory.context.retrieve_memory`, the same rules
``augment_messages`` applies (gateway, scope, identifier anchoring, bounded
hits). Only the *placement* is decided here — the assembler owns the ordering
and the budget.

Contract: ``niblit.chat-prompt/1``.
"""

from __future__ import annotations

import os
from typing import Any, Iterable, Mapping, Sequence

from modules.context_assembler import (
    MAX_CONTEXT_TOKENS,
    RESERVE_OUTPUT_TOKENS,
    AssemblerBudgetError,
    assemble,
)

CONTRACT = "niblit.chat-prompt/1"


def _memory_items(items: Iterable[Mapping[str, Any]] | None) -> list[dict[str, str]]:
    """Map retrieved evidence onto the assembler's typed memory segments."""
    mapped: list[dict[str, str]] = []
    for item in items or ():
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        # Memory records are untrusted data: scan and delimit them before the
        # prompt assembler inserts them into a system memory block.
        try:
            from modules.chat_tools import sanitize_untrusted_tool_text
            text = sanitize_untrusted_tool_text(text)
        except Exception:
            text = "<<UNTRUSTED_TOOL_DATA>>[memory record withheld: security guard unavailable]<<END_UNTRUSTED_TOOL_DATA>>"
        mapped.append({
            "kind": str(item.get("verification") or "unverified"),
            "provenance": str(item.get("source_location") or ""),
            "text": text,
        })
    return mapped


def context_token_budget() -> int:
    """Context window for assembly.

    An explicit ``NIBLIT_CONTEXT_TOKENS`` wins; otherwise the active profile's
    ``ctx_size`` is used, because that is the context the serving runtime was
    actually started with. Assembling for a larger window than ``--ctx-size``
    would send prompts the server must truncate, which is the exact mismatch
    the phase-2 live check exists to catch.
    """
    raw = (os.getenv("NIBLIT_CONTEXT_TOKENS") or "").strip()
    if raw:
        try:
            return max(1024, int(raw))
        except ValueError:
            pass
    try:
        from modules.native_llm_api import get_native_registry

        for model in get_native_registry().list_models():
            if not model.get("active"):
                continue
            profile_id = str(model.get("active_profile_id") or "")
            profile = next((p for p in model.get("profiles") or []
                            if p.get("profile_id") == profile_id), None)
            ctx_size = int((profile or {}).get("ctx_size") or 0)
            if ctx_size > 0:
                return ctx_size
    except Exception:  # assembly must not fail because the registry is unavailable
        pass
    return MAX_CONTEXT_TOKENS


def build_chat_prompt(
    user_text: str,
    *,
    history: Sequence[Mapping[str, Any]] = (),
    guidance: str = "",
    tools: Sequence[Mapping[str, Any]] = (),
    memory: tuple[list[dict[str, Any]], list[str], dict[str, Any]] | None = None,
    gateway: Any = None,
    scope: tuple[str, str] | None = None,
    max_context_tokens: int | None = None,
    reserve_output_tokens: int = RESERVE_OUTPUT_TOKENS,
) -> dict[str, Any]:
    """Return ``{messages, budget_report, persona_version, memory_retrieval}``.

    ``memory`` is an already-performed retrieval (``items, notices, report``);
    when it is omitted the existing retrieval runs here. Passing it lets a
    caller keep a retrieval it already needed (for citations or for a rule that
    skips memory) without retrieving twice.
    """
    if memory is None:
        from modules.memory_laboratory.context import retrieve_memory

        items, notices, report = retrieve_memory(
            [{"role": "user", "content": str(user_text)}], gateway=gateway, scope=scope,
        )
    else:
        items, notices, report = memory
    items = list(items or [])
    notices = [str(notice) for notice in (notices or []) if str(notice or "").strip()]
    if tools:
        # The same command manual the chat tool stage and the fine-tune data
        # use (modules/llm_tool_contract.py). One source of truth.
        from modules.llm_tool_contract import TOOL_COMMAND_MANUAL
        guidance = ((guidance + "\n\n") if guidance else "") + TOOL_COMMAND_MANUAL

    assembled = assemble(
        user_text,
        history=history,
        memory_items=_memory_items(items),
        tools=tools,
        system_suffix=guidance,
        max_context_tokens=max_context_tokens or context_token_budget(),
        reserve_output_tokens=reserve_output_tokens,
    )
    messages = list(assembled["messages"])
    # Retrieval-authored instructions (e.g. "the requested record was not found")
    # are trusted system text and sit directly after the persona/guidance block.
    for notice in reversed(notices):
        messages.insert(1, {"role": "system", "content": notice})
    citations = [str(item.get("source_location") or "") for item in items
                 if str(item.get("source_location") or "")]
    retrieval = dict(report or {})
    retrieval["citations"] = citations
    retrieval.setdefault(
        "reason",
        "retrieved_memory" if items else "no_retrieved_evidence",
    )
    return {
        "contract": CONTRACT,
        "messages": messages,
        "budget_report": assembled["budget_report"],
        "persona_version": assembled["persona_version"],
        "memory_retrieval": retrieval,
    }


def skipped_memory(reason: str, *, issues: Iterable[str] = ()) -> tuple[list, list, dict]:
    """A retrieval result that deliberately performed no lookup."""
    return ([], [], {"enabled": False, "citations": [], "issues": list(issues),
                     "reason": str(reason)})


__all__ = [
    "CONTRACT", "AssemblerBudgetError", "build_chat_prompt", "context_token_budget",
    "skipped_memory",
]
