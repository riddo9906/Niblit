"""Wikipedia article text (MediaWiki API, keyless)."""
from __future__ import annotations

from .base import ProviderAdapter, search_terms
from .transport import Transport

API = "https://en.wikipedia.org/w/api.php"


class WikipediaAdapter(ProviderAdapter):
    name = "wikipedia"
    licence = "CC BY-SA 4.0 (Wikipedia text; see article history for attribution)"
    homepage = "https://en.wikipedia.org/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        found = self.json(transport, API, {
            "action": "query", "list": "search", "srsearch": topic,
            "srlimit": max(1, min(limit, 3)), "format": "json", "utf8": 1,
        })
        hits = ((found.get("query") or {}).get("search") or [])[:limit]
        words = search_terms(topic)
        if not hits and len(words) > 1:
            # Wikipedia search requires every term; one bounded OR retry.
            found = self.json(transport, API, {
                "action": "query", "list": "search", "srsearch": " OR ".join(words),
                "srlimit": max(1, min(limit, 3)), "format": "json", "utf8": 1,
            })
            hits = ((found.get("query") or {}).get("search") or [])[:limit]
        titles = [str(hit.get("title") or "").strip() for hit in hits if hit.get("title")]
        if not titles:
            return []
        page = self.json(transport, API, {
            "action": "query", "prop": "extracts|info|revisions", "explaintext": 1,
            "inprop": "url", "rvprop": "ids|timestamp", "redirects": 1,
            "titles": "|".join(titles), "format": "json", "utf8": 1,
        })
        pages = ((page.get("query") or {}).get("pages") or {})
        records = []
        for data in pages.values():
            text = str(data.get("extract") or "").strip()
            if not text:
                continue
            revision = (data.get("lastrevid")
                        or ((data.get("revisions") or [{}])[0] or {}).get("revid") or "")
            records.append(self.document(
                source_url=str(data.get("fullurl") or ""),
                title=str(data.get("title") or ""),
                text=text[:12000],
                published_at=((data.get("revisions") or [{}])[0] or {}).get("timestamp", ""),
                document_id=str(data.get("pageid") or ""),
                document_version=str(revision),
                keywords=[], entities=[str(data.get("title") or "")],
            ))
        return records
