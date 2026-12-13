"""The Stage 1 pipeline: acquire → store with provenance → hybrid retrieve.

Callers (the ALE research step, the CLI and the chat path through the memory
gateway) all use these functions. No provider makes an embedding and no
imported text becomes a verified fact.
"""
from __future__ import annotations

import os
from typing import Any, Iterable

from .contracts import CONTRACT
from .registry import acquire as acquire_records
from .registry import approved_providers
from .retrieval import KnowledgeRetriever
from .sparse import SparseKeywordIndex
from .store import KnowledgeStore

SCOPE = {
    "namespace": os.getenv("NIBLIT_MEMORY_LAB_NAMESPACE", "desktop"),
    "principal": os.getenv("NIBLIT_MEMORY_LAB_PRINCIPAL", "desktop_operator"),
}


def memory_gateway():
    from modules.memory_laboratory.context import runtime_gateway
    return runtime_gateway()


def _resolve_gateway(gateway):
    resolved = gateway if gateway is not None else memory_gateway()
    if resolved is None:
        raise RuntimeError("canonical memory is not enabled for knowledge acquisition")
    return resolved


def ingest_topic(topic: str, *, gateway=None, namespace: str | None = None,
                 principal: str | None = None, providers: Iterable[str] | None = None,
                 transport=None, limit: int | None = None) -> dict[str, Any]:
    """Fetch one topic from approved providers and store every record."""
    gateway = _resolve_gateway(gateway)
    namespace = namespace or SCOPE["namespace"]
    principal = principal or SCOPE["principal"]
    acquisition = acquire_records(topic, providers=providers, transport=transport, limit=limit)
    store = KnowledgeStore(gateway, index=SparseKeywordIndex(gateway.path))
    stored = store.store(acquisition["records"], namespace=namespace, principal=principal)
    return {"contract": CONTRACT, "topic": acquisition["topic"],
            "providers": acquisition["providers"], "errors": acquisition["errors"],
            "stored": stored["stored"], "records": stored["records"],
            "failures": stored["failures"],
            "embedding_model": stored["embedding_model"],
            "embedding_version": stored["embedding_version"]}


def retrieve_passages(topic: str, *, gateway=None, namespace: str | None = None,
                      principal: str | None = None, limit: int = 3) -> dict[str, Any]:
    gateway = _resolve_gateway(gateway)
    retriever = KnowledgeRetriever(gateway)
    return retriever.retrieve(topic, namespace=namespace or SCOPE["namespace"],
                              principal=principal or SCOPE["principal"], limit=limit)


def research_topic(topic: str, *, gateway=None, namespace: str | None = None,
                   principal: str | None = None, providers: Iterable[str] | None = None,
                   transport=None, limit: int = 3,
                   ingest_if_empty: bool = True) -> dict[str, Any]:
    """Retrieve first; acquire and store only when memory has no passage.

    Returns passages with citations, the provider status for this call, and
    whether a live acquisition happened.
    """
    retrieval = retrieve_passages(topic, gateway=gateway, namespace=namespace,
                                 principal=principal, limit=limit)
    result = {**retrieval, "acquired": False, "provider_status": [],
              "acquisition_errors": [], "approved_providers": list(approved_providers())}
    if result["passages"] or not ingest_if_empty:
        return result
    try:
        ingestion = ingest_topic(topic, gateway=gateway, namespace=namespace,
                                 principal=principal, providers=providers,
                                 transport=transport)
    except Exception as exc:
        result["issues"] = list(result["issues"]) + ["acquisition:" + type(exc).__name__]
        return result
    result["acquired"] = True
    result["provider_status"] = ingestion["providers"]
    result["acquisition_errors"] = ingestion["errors"]
    result["stored_records"] = ingestion["stored"]
    result["embedding"] = {"model": ingestion["embedding_model"],
                           "version": ingestion["embedding_version"]}
    again = retrieve_passages(topic, gateway=gateway, namespace=namespace,
                              principal=principal, limit=limit)
    again["acquired"] = True
    again["provider_status"] = ingestion["providers"]
    again["acquisition_errors"] = ingestion["errors"]
    again["stored_records"] = ingestion["stored"]
    again["embedding"] = result["embedding"]
    again["approved_providers"] = list(approved_providers())
    return again


__all__ = ["SCOPE", "approved_providers", "ingest_topic", "memory_gateway",
           "research_topic", "retrieve_passages"]
