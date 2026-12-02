"""Niblit retrieval: fetch, extract, index, link and search.

Layering (each layer only imports the ones below it)::

    retrieve  →  store  →  (sqlite)
        ↑          ↑
      index  →  browser  →  terms

Public surface:

``Browser`` / ``FetchPolicy``
    Policy-enforcing fetcher (robots, limits, politeness) — :mod:`.browser`.
``Indexer``
    Ingestion pipeline: fetch → extract → passage → postings → links → entities.
``Store``
    Durable index and knowledge graph — :mod:`.store`.
``SearchEngine``
    BM25 + proximity + PageRank + spreading activation + RRF + MMR.
"""

from __future__ import annotations

from .browser import Browser, FetchError, FetchPolicy, FetchedPage, canonical_url, chunk, extract
from .index import Indexer, IngestionError, extract_entities
from .retrieve import SearchEngine
from .store import Store

__all__ = [
    "Browser",
    "FetchError",
    "FetchPolicy",
    "FetchedPage",
    "Indexer",
    "IngestionError",
    "SearchEngine",
    "Store",
    "canonical_url",
    "chunk",
    "extract",
    "extract_entities",
]
