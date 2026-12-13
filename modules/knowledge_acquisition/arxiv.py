"""arXiv abstracts (Atom API, keyless)."""
from __future__ import annotations

import xml.etree.ElementTree as ElementTree

from .base import ProviderAdapter, search_terms, unescape_xml
from .transport import Transport

API = "https://export.arxiv.org/api/query"
NS = {"atom": "http://www.w3.org/2005/Atom", "arxiv": "http://arxiv.org/schemas/atom"}


class ArxivAdapter(ProviderAdapter):
    name = "arxiv"
    licence = "arXiv non-exclusive licence (per-article terms on the abstract page)"
    homepage = "https://arxiv.org/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        response = transport.get(API, params={
            "search_query": f"all:{topic}", "start": 0,
            "max_results": max(1, min(limit, 5)),
        })
        if response.status_code != 200:
            from .base import ProviderError
            raise ProviderError(f"http_{response.status_code}")
        try:
            root = ElementTree.fromstring(response.body)
        except ElementTree.ParseError as exc:
            from .base import ProviderError
            raise ProviderError("invalid_xml") from exc
        if not root.findall("atom:entry", NS):
            words = search_terms(topic, 3)
            if words:
                response = transport.get(API, params={
                    "search_query": "all:" + " ".join(words), "start": 0,
                    "max_results": max(1, min(limit, 5)),
                })
                if response.status_code == 200:
                    try:
                        root = ElementTree.fromstring(response.body)
                    except ElementTree.ParseError:
                        root = ElementTree.fromstring(b"<feed/>")
        records = []
        for entry in root.findall("atom:entry", NS)[:limit]:
            ident = (entry.findtext("atom:id", default="", namespaces=NS) or "").strip()
            title = unescape_xml(entry.findtext("atom:title", default="", namespaces=NS))
            summary = unescape_xml(entry.findtext("atom:summary", default="", namespaces=NS))
            if not ident or not (title or summary):
                continue
            authors = [unescape_xml(node.findtext("atom:name", default="", namespaces=NS))
                       for node in entry.findall("atom:author", NS)]
            categories = [tag.get("term", "") for tag in entry.findall("atom:category", NS)]
            text = "\n".join(filter(None, [
                title,
                ("Authors: " + "; ".join(filter(None, authors[:6]))) if authors else "",
                ("Categories: " + ", ".join(c for c in categories if c)) if categories else "",
                summary,
            ]))
            records.append(self.document(
                source_url=ident, title=title, text=text[:8000],
                published_at=entry.findtext("atom:published", default="", namespaces=NS),
                document_id=ident.rsplit("/", 1)[-1],
                document_version=entry.findtext("atom:updated", default="", namespaces=NS),
                entities=[a for a in authors if a], keywords=categories,
            ))
        return records
