"""OpenAlex works: abstracts, authors, citation counts (keyless API)."""
from __future__ import annotations

from .base import ProviderAdapter
from .transport import Transport

API = "https://api.openalex.org/works"


def _abstract(index) -> str:
    if not isinstance(index, dict):
        return ""
    positions = []
    for word, slots in index.items():
        for slot in slots or ():
            positions.append((int(slot), str(word)))
    positions.sort()
    return " ".join(word for _, word in positions)


class OpenAlexAdapter(ProviderAdapter):
    name = "openalex"
    licence = "CC0 1.0 (OpenAlex metadata); abstracts follow the publisher licence"
    homepage = "https://openalex.org/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        payload = self.json(transport, API, {
            "search": topic, "per-page": max(1, min(limit, 5)),
            "select": "id,doi,title,publication_date,updated_date,abstract_inverted_index,"
                      "authorships,primary_location,cited_by_count",
        })
        records = []
        for work in (payload.get("results") or [])[:limit]:
            abstract = _abstract(work.get("abstract_inverted_index"))
            title = str(work.get("title") or "").strip()
            if not title and not abstract:
                continue
            authors = [str(((a.get("author") or {}).get("display_name")) or "")
                       for a in (work.get("authorships") or [])][:6]
            authors = [name for name in authors if name]
            location = work.get("primary_location") or {}
            doi = str(work.get("doi") or "").strip()
            url = doi or str(work.get("id") or "").strip()
            licence = str(location.get("license") or "").strip() or self.licence
            text = "\n".join(filter(None, [
                title,
                ("Authors: " + "; ".join(authors)) if authors else "",
                f"Published: {work.get('publication_date')}" if work.get("publication_date") else "",
                f"Cited by: {work.get('cited_by_count')}" if work.get("cited_by_count") is not None else "",
                abstract,
            ]))
            records.append(self.document(
                source_url=url, title=title, text=text[:8000],
                published_at=work.get("publication_date", ""),
                document_id=str(work.get("id") or doi),
                document_version=str(work.get("updated_date") or ""),
                licence=f"{licence} (OpenAlex metadata is CC0)",
                entities=authors, keywords=[],
            ))
        return records
