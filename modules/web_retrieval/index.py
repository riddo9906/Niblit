"""Ingestion: fetched resource → analysed passages → durable index.

The pipeline is deliberately explicit and re-runnable:

1. **Fetch** (:mod:`.browser`) applies the fetch policy (robots, size, type).
2. **Extract** turns markup into title, description, passages and links.
3. **Passage** splits the text with heading context and overlap.
4. **Analyse** produces positioned index terms (:mod:`.terms`).
5. **Store** writes the document, its postings, its link edges and its entities.

Idempotence is a property of the store, not of this module: re-ingesting an
unchanged page is a no-op keyed on the normalised text digest.

Entity extraction is intentionally conservative — capitalised phrases plus
acronyms, recorded with counts.  It is a linking device (which documents talk
about the same thing) rather than a named-entity recogniser; a statistical NER
model would be a different component with its own evaluation.
"""

from __future__ import annotations

import re
from typing import Any, Iterable

from . import browser as browser_module
from .store import ChunkRecord, DocumentRecord, Store
from .terms import analyse, raw_terms

#: Capitalised phrase candidates: 1–3 words, first letter upper-case.
_PHRASE = re.compile(r"\b([A-Z][A-Za-z0-9]*(?:[- ][A-Z][A-Za-z0-9]*){0,2})\b")
_ACRONYM = re.compile(r"\b[A-Z]{2,6}\b")

#: Phrases that are capitalised because they start a sentence, not because they
#: name something.  Kept deliberately short.
_GENERIC_OPENERS = frozenset(
    "The A An This That These Those It If When While After Before Because However Therefore".split()
)


class IngestionError(RuntimeError):
    """A resource could not be turned into indexable passages."""


def extract_entities(text: str, *, minimum_count: int = 2) -> list[tuple[str, str, int]]:
    """Return ``(name, kind, count)`` for entities worth linking on."""
    counts: dict[str, int] = {}
    for match in _PHRASE.finditer(text):
        phrase = match.group(1).strip()
        first = phrase.split()[0]
        if first in _GENERIC_OPENERS and len(phrase.split()) == 1:
            continue
        if len(phrase) < 3:
            continue
        counts[phrase] = counts.get(phrase, 0) + 1
    acronyms = {match.group(0) for match in _ACRONYM.finditer(text)}
    entities: list[tuple[str, str, int]] = []
    for phrase, count in counts.items():
        kind = "acronym" if phrase in acronyms else "phrase"
        if count >= minimum_count or kind == "acronym":
            entities.append((phrase.casefold(), kind, count))
    return sorted(entities, key=lambda item: (-item[2], item[0]))


def passages_to_chunks(passages: Iterable[dict[str, str]]) -> list[ChunkRecord]:
    """Analyse passages into positioned postings."""
    chunks: list[ChunkRecord] = []
    for ordinal, passage in enumerate(passages):
        terms = analyse(f"{passage.get('heading', '')} {passage['text']}")
        frequencies: dict[str, int] = {}
        positions: dict[str, list[int]] = {}
        for position, term in enumerate(terms):
            frequencies[term] = frequencies.get(term, 0) + 1
            positions.setdefault(term, []).append(position)
        if not frequencies:
            continue
        chunks.append(
            ChunkRecord(
                ordinal=ordinal,
                heading=passage.get("heading", ""),
                text=passage["text"],
                term_frequencies=frequencies,
                positions=positions,
            )
        )
    if not chunks:
        raise IngestionError("document produced no indexable passages")
    return chunks


class Indexer:
    """Runs ingestion against a store and a browser."""

    def __init__(self, store: Store, browser: browser_module.Browser | None = None) -> None:
        self.store = store
        self.browser = browser or browser_module.Browser()

    # -- single resources --------------------------------------------------
    def ingest_page(self, page: browser_module.FetchedPage, *, crawl_run: int | None = None) -> dict[str, Any]:
        extracted = browser_module.extract(page)
        passages = browser_module.chunk(extracted)
        chunks = passages_to_chunks(passages)
        record = DocumentRecord(
            url=page.url,
            canonical_url=page.final_url or page.url,
            title=extracted.title,
            description=extracted.description,
            content_sha256=extracted.text_sha256,
            fetched_at=page.fetched_at,
            content_type=page.media_type,
            byte_size=len(page.body),
            word_count=extracted.word_count,
            source_kind="file" if page.url.startswith("file:") else "web",
            crawl_run=crawl_run,
        )
        document_id, changed = self.store.upsert_document(record, chunks)
        links = [(href, anchor, "hyperlink") for href, anchor in extracted.links]
        link_count = self.store.add_links(document_id, links)
        entities = extract_entities("\n\n".join(extracted.passages))
        self.store.add_entities(document_id, entities)
        return {
            "document_id": document_id,
            "url": page.url,
            "title": extracted.title,
            "changed": changed,
            "passages": len(chunks),
            "terms": len({term for chunk in chunks for term in chunk.term_frequencies}),
            "links": link_count,
            "entities": len(entities),
            "word_count": extracted.word_count,
        }

    def ingest_url(self, url: str, *, crawl_run: int | None = None) -> dict[str, Any]:
        return self.ingest_page(self.browser.fetch(url), crawl_run=crawl_run)

    def ingest_text(self, text: str, *, url: str, crawl_run: int | None = None) -> dict[str, Any]:
        """Index in-memory text under a synthetic URL (notes, transcripts)."""
        import hashlib
        from datetime import datetime, timezone

        canonical = browser_module.canonical_url(url) if "://" in url else url
        extracted = browser_module.extract_plain(text)
        passages = browser_module.chunk(extracted)
        chunks = passages_to_chunks(passages)
        record = DocumentRecord(
            url=canonical,
            canonical_url=canonical,
            title=extracted.title,
            description=extracted.description,
            content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
            fetched_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            content_type="text/plain",
            byte_size=len(text.encode("utf-8")),
            word_count=len(text.split()),
            source_kind="inline",
            crawl_run=crawl_run,
        )
        document_id, changed = self.store.upsert_document(record, chunks)
        entities = extract_entities("\n\n".join(extracted.passages))
        self.store.add_entities(document_id, entities)
        return {
            "document_id": document_id,
            "url": canonical,
            "title": extracted.title,
            "changed": changed,
            "passages": len(chunks),
            "entities": len(entities),
            "word_count": record.word_count,
        }

    # -- crawl -------------------------------------------------------------
    def crawl(
        self,
        seeds: Iterable[str],
        *,
        max_pages: int = 20,
        max_depth: int = 1,
        same_origin_only: bool = True,
    ) -> dict[str, Any]:
        """Crawl breadth-first, ingesting every page that passes the policy."""
        seeds = list(seeds)
        if not seeds:
            raise IngestionError("crawl needs at least one seed URL")
        run_id = self.store.start_run(
            seeds[0],
            {
                "max_pages": max_pages,
                "max_depth": max_depth,
                "same_origin_only": same_origin_only,
                "user_agent": self.browser.policy.user_agent,
            },
        )
        ingested: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        queue: list[tuple[str, int]] = [
            (browser_module.canonical_url(seed) if "://" in seed else seed, 0) for seed in seeds
        ]
        seen: set[str] = set()
        origin = browser_module.canonical_url(seeds[0]).split("/")[2] if "://" in seeds[0] else ""
        while queue and len(ingested) < max_pages:
            url, depth = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            try:
                page = self.browser.fetch(url)
            except browser_module.FetchError as exc:
                errors.append({"url": url, "code": exc.code, "message": str(exc)})
                continue
            try:
                ingested.append(self.ingest_page(page, crawl_run=run_id))
            except IngestionError as exc:
                errors.append({"url": url, "code": "ingestion_failed", "message": str(exc)})
                continue
            if depth >= max_depth or page.media_type not in ("text/html", "application/xhtml+xml"):
                continue
            for href, _anchor in browser_module.extract(page).links:
                if same_origin_only and origin and href.split("/")[2] != origin:
                    continue
                if href not in seen:
                    queue.append((href, depth + 1))
        self.store.finish_run(run_id, documents=len(ingested), errors=len(errors))
        return {
            "run": run_id,
            "ingested": ingested,
            "errors": errors,
            "documents": len(ingested),
        }


def explain_ingestion(result: dict[str, Any]) -> str:
    """One-line human summary used by the CLI."""
    if result.get("changed"):
        return (
            f"indexed {result['url']}: {result['passages']} passages, "
            f"{result.get('terms', 0)} terms, {result.get('links', 0)} links, "
            f"{result.get('entities', 0)} entities"
        )
    return f"unchanged {result['url']}: digest matched, index untouched"


__all__ = [
    "Indexer",
    "IngestionError",
    "extract_entities",
    "passages_to_chunks",
    "explain_ingestion",
]
