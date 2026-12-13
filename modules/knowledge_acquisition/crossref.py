"""Crossref work metadata (keyless REST API)."""
from __future__ import annotations

from .base import ProviderAdapter, html_to_text
from .transport import Transport

API = "https://api.crossref.org/works"


def _date(item, key):
    parts = ((item.get(key) or {}).get("date-parts") or [[]])[0]
    if not parts or not parts[0]:
        return ""
    numbers = [int(value) for value in parts if isinstance(value, int) or str(value).isdigit()]
    while len(numbers) < 3:
        numbers.append(1)
    return f"{numbers[0]:04d}-{numbers[1]:02d}-{numbers[2]:02d}"


class CrossrefAdapter(ProviderAdapter):
    name = "crossref"
    licence = "Crossref metadata; article licence is stated per work when available"
    homepage = "https://www.crossref.org/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        payload = self.json(transport, API, {
            "query": topic, "rows": max(1, min(limit, 5)),
            "select": "DOI,title,URL,abstract,author,published,published-print,"
                      "published-online,license,type,publisher,indexed",
        })
        records = []
        for item in ((payload.get("message") or {}).get("items") or [])[:limit]:
            title = (item.get("title") or [""])[0]
            abstract = html_to_text(item.get("abstract") or "")
            if not title:
                continue
            authors = []
            for author in (item.get("author") or [])[:6]:
                name = " ".join(filter(None, [author.get("given"), author.get("family")]))
                if name:
                    authors.append(name)
            licences = [str(entry.get("URL") or "") for entry in (item.get("license") or [])]
            licence = licences[0] if licences else self.licence
            text = "\n".join(filter(None, [
                title,
                ("Authors: " + "; ".join(authors)) if authors else "",
                f"Published: {_date(item, 'published') or _date(item, 'published-print') or _date(item, 'published-online')}",
                f"Type: {item.get('type')}" if item.get("type") else "",
                f"Publisher: {item.get('publisher')}" if item.get("publisher") else "",
                abstract,
            ]))
            records.append(self.document(
                source_url=str(item.get("URL") or ("https://doi.org/" + str(item.get("DOI") or ""))),
                title=str(title), text=text[:8000],
                published_at=(_date(item, "published") or _date(item, "published-print")
                              or _date(item, "published-online")),
                document_id=str(item.get("DOI") or ""),
                document_version=str(item.get("indexed", {}).get("date-time") or ""),
                licence=f"{licence} (Crossref metadata)",
                entities=authors, keywords=[str(item.get("publisher") or "")],
            ))
        return records
