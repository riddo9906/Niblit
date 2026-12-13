"""modules/guff_context.py — typed context assembly with provenance (read-only).

GUFF specialists may only use memory that arrives with its provenance attached.
This adapter reads the existing 384-dimension path (``QdrantAdapter`` over the
hybrid manager) and labels every item as one of:

* ``user_instruction``      — an explicit instruction from the operator;
* ``verified_fact``         — a stored, admitted project fact;
* ``model_suggestion``      — something a model produced, not yet verified;
* ``unverified_assumption`` — anything else, including unknown payload kinds.

It never writes memory. Admission stays with Core; a missing Qdrant, empty
goal or unknown payload is reported honestly instead of being filled in.

Contract: ``niblit.guff-context/1``.
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, Iterable, List, Mapping, Optional

CONTRACT = "niblit.guff-context/1"

KINDS = (
    "user_instruction",
    "verified_fact",
    "model_suggestion",
    "unverified_assumption",
)

_KIND_MAP = {
    "user_instruction": "user_instruction",
    "instruction": "user_instruction",
    "user": "user_instruction",
    "operator_instruction": "user_instruction",
    "verified_fact": "verified_fact",
    "fact": "verified_fact",
    "verified": "verified_fact",
    "model_suggestion": "model_suggestion",
    "suggestion": "model_suggestion",
    "chat_turn": "model_suggestion",
    "assistant": "model_suggestion",
}


def classify(payload: Mapping[str, Any]) -> str:
    """Map a memory payload to one provenance class (never a promotion)."""
    kind = str((payload or {}).get("kind") or (payload or {}).get("type") or "").strip().lower()
    return _KIND_MAP.get(kind, "unverified_assumption")


def _default_store() -> Any:
    from modules.hybrid_qdrant_manager import get_hybrid_manager
    from modules.vector_memory.qdrant_adapter import QdrantAdapter

    return QdrantAdapter(get_hybrid_manager())


def _provenance(kind: str, doc_id: str, text: str) -> str:
    digest = hashlib.sha256(f"{kind}|{doc_id}|{text}".encode("utf-8")).hexdigest()
    return digest[:16]


def assemble(
    goal: str,
    *,
    store: Optional[Any] = None,
    top_k: int = 5,
    collection: str = "episodic_memory",
) -> Dict[str, Any]:
    """Return typed context items for *goal*, or an honest ``unavailable``."""
    goal = str(goal or "").strip()
    if not goal:
        return {"contract": CONTRACT, "items": [], "unavailable": "empty goal",
                "problems": ["empty goal"]}

    try:
        memory = store if store is not None else _default_store()
        hits: Iterable[Any] = memory.query(
            goal, collection=collection, top_k=max(1, int(top_k)), models=None,
        )
    except Exception as exc:
        return {"contract": CONTRACT, "items": [], "unavailable": type(exc).__name__,
                "problems": [f"memory unavailable: {type(exc).__name__}"]}

    items: List[Dict[str, Any]] = []
    for hit in hits or ():
        record = hit if isinstance(hit, Mapping) else {}
        payload = record.get("payload") if isinstance(record.get("payload"), Mapping) else {}
        text = str(payload.get("text") or record.get("text") or "").strip()
        if not text:
            continue
        doc_id = str(payload.get("doc_id") or record.get("id") or "")
        kind = classify(payload)
        items.append({
            "kind": kind,
            "text": text[:2000],
            "source": {"collection": collection, "doc_id": doc_id},
            "provenance": _provenance(kind, doc_id, text),
            "score": float(record.get("score") or 0.0),
        })

    return {"contract": CONTRACT, "items": items, "unavailable": None, "problems": []}


def refs(context: Optional[Mapping[str, Any]], *, limit: int = 20) -> List[Dict[str, Any]]:
    """Compact references for a council session record (no payload text)."""
    if not isinstance(context, Mapping):
        return []
    compact: List[Dict[str, Any]] = []
    for item in (context.get("items") or [])[: max(1, int(limit))]:
        if not isinstance(item, Mapping):
            continue
        source = item.get("source") if isinstance(item.get("source"), Mapping) else {}
        compact.append({
            "kind": str(item.get("kind") or "unverified_assumption"),
            "provenance": str(item.get("provenance") or ""),
            "collection": str(source.get("collection") or ""),
            "doc_id": str(source.get("doc_id") or ""),
        })
    return compact
