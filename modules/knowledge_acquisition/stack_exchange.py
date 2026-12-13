"""Public Stack Exchange questions via the read-only API (keyless)."""
from __future__ import annotations

from .base import ProviderAdapter, html_to_text, search_terms
from .transport import Transport

API = "https://api.stackexchange.com/2.3/search/advanced"


class StackExchangeAdapter(ProviderAdapter):
    name = "stack_exchange"
    licence = "CC BY-SA (Stack Exchange content licence; see the post's timeline)"
    homepage = "https://stackoverflow.com/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        payload = self.json(transport, API, {
            "order": "desc", "sort": "relevance", "q": topic, "site": "stackoverflow",
            "pagesize": max(1, min(limit, 5)), "filter": "withbody",
        })
        if not payload.get("items"):
            words = search_terms(topic, 2)
            if words:
                payload = self.json(transport, API, {
                    "order": "desc", "sort": "relevance", "q": " ".join(words),
                    "site": "stackoverflow", "pagesize": max(1, min(limit, 5)),
                    "filter": "withbody",
                })
        records = []
        for item in (payload.get("items") or [])[:limit]:
            title = str(item.get("title") or "").strip()
            body = html_to_text(item.get("body") or "")
            link = str(item.get("link") or "").strip()
            if not title or not link:
                continue
            owner = str(((item.get("owner") or {}).get("display_name")) or "")
            text = "\n".join(filter(None, [
                title,
                f"Score: {item.get('score')}  Answers: {item.get('answer_count')}",
                body,
            ]))
            records.append(self.document(
                source_url=link, title=title, text=text[:8000],
                published_at=item.get("creation_date", ""),
                document_id=str(item.get("question_id") or ""),
                document_version=str(item.get("last_activity_date") or ""),
                entities=[owner] if owner else [],
                keywords=[str(tag) for tag in (item.get("tags") or [])],
                media_type="text/html",
            ))
        return records
