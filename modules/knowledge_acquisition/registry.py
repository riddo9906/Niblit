"""Provider registry: one failing provider never stops the others."""
from __future__ import annotations

import os
from typing import Any, Iterable, Mapping

from . import (arxiv, crossref, github, openalex, stack_exchange, wikidata, wikipedia)
from .base import ProviderAdapter, ProviderError
from .contracts import APPROVED_PROVIDERS, KnowledgeRecord
from .transport import HttpTransport, Transport

_ADAPTERS: dict[str, ProviderAdapter] = {
    adapter.name: adapter for adapter in (
        wikipedia.WikipediaAdapter(),
        wikidata.WikidataAdapter(),
        openalex.OpenAlexAdapter(),
        arxiv.ArxivAdapter(),
        crossref.CrossrefAdapter(),
        github.GitHubAdapter(),
        stack_exchange.StackExchangeAdapter(),
    )
}

#: A caller may narrow the set (for example a short cycle budget), never widen it.
assert tuple(_ADAPTERS) == APPROVED_PROVIDERS


def approved_providers() -> tuple[str, ...]:
    return tuple(_ADAPTERS)


def resolve(names: Iterable[str] | None = None) -> list[str]:
    if names is None:
        return list(_ADAPTERS)
    wanted = [str(name).strip() for name in names if str(name).strip()]
    unknown = [name for name in wanted if name not in _ADAPTERS]
    if unknown:
        raise ValueError("unapproved knowledge provider requested")
    return wanted


def _limit() -> int:
    try:
        return max(1, min(int(os.getenv("NIBLIT_KNOWLEDGE_RECORDS_PER_PROVIDER", "2")), 3))
    except ValueError:
        return 2


def acquire(topic: str, *, providers: Iterable[str] | None = None,
            transport: Transport | None = None, limit: int | None = None) -> dict[str, Any]:
    """Fetch records for ``topic`` from approved providers.

    Returns ``{topic, records, providers, errors}``; one provider's failure is
    recorded and the remaining providers still run.
    """
    text = str(topic or "").strip()
    if not 3 <= len(text) <= 200:
        raise ValueError("a bounded topic between 3 and 200 characters is required")
    names = resolve(providers)
    per_provider = limit or _limit()
    owns_transport = transport is None
    transport = transport or HttpTransport()
    records: list[KnowledgeRecord] = []
    status: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        for name in names:
            adapter = _ADAPTERS[name]
            try:
                found = adapter.acquire(text, transport, limit=per_provider)
                valid = [record for record in (found or [])
                         if isinstance(record, KnowledgeRecord) and record.provider == name]
                records.extend(valid)
                status.append({"provider": name, "status": "ok" if valid else "empty",
                               "records": len(valid)})
                if not valid:
                    errors.append(f"{name}:empty")
            except ProviderError as exc:
                status.append({"provider": name, "status": "failed", "records": 0,
                               "reason": exc.reason})
                errors.append(f"{name}:{exc.reason}")
            except Exception as exc:
                reason = type(exc).__name__
                status.append({"provider": name, "status": "failed", "records": 0,
                               "reason": reason})
                errors.append(f"{name}:{reason}")
    finally:
        if owns_transport and hasattr(transport, "close"):
            transport.close()
    return {"topic": text, "records": records, "providers": status, "errors": errors,
            "contract": "niblit.knowledge.acquisition/1"}


__all__ = ["acquire", "approved_providers", "resolve"]
