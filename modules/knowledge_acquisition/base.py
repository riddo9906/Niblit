"""Shared adapter contract: a topic in, normalised records out."""
from __future__ import annotations

import html as _html
import re
from typing import Any, Mapping

from .contracts import KnowledgeRecord, build_record
from .transport import Response, Transport


class ProviderError(RuntimeError):
    """A provider answered with an unusable response. The cycle records it."""

    def __init__(self, reason: str):
        # Reasons are short codes; never include URLs or response bodies.
        super().__init__(str(reason))
        self.reason = str(reason)


class ProviderAdapter:
    name = ""
    licence = ""
    homepage = ""

    def acquire(self, topic: str, transport: Transport, *, limit: int = 2) -> list[KnowledgeRecord]:
        raise NotImplementedError

    # ── shared helpers ───────────────────────────────────────────────────────
    def json(self, transport: Transport, url: str, params: Mapping[str, Any] | None = None,
             headers: Mapping[str, str] | None = None) -> Any:
        response = transport.get(url, params=params, headers=headers)
        if response.status_code != 200:
            raise ProviderError(f"http_{response.status_code}")
        if not response.body:
            raise ProviderError("empty_response")
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError("invalid_json") from exc

    def document(self, *, source_url: str, title: str, text: str, published_at: Any = "",
                 document_id: str = "", document_version: str = "",
                 licence: str | None = None, confidence: float = 0.5,
                 keywords=(), entities=(), media_type: str = "text/plain") -> KnowledgeRecord:
        return build_record(
            provider=self.name, source_url=source_url, title=title, text=text,
            published_at=published_at, document_id=document_id,
            document_version=document_version, licence=licence or self.licence,
            confidence=confidence, keywords=keywords, entities=entities,
            media_type=media_type,
        )


_TAG = re.compile(r"<[^>]+>")
_SPACE = re.compile(r"\s+")


def search_terms(topic: str, limit: int = 3) -> list[str]:
    """Content words of a topic, longest first, for a bounded provider retry."""
    words = [word for word in _SPACE.split(str(topic or ""))
             if len(word) > 3 and word.casefold() not in _SPACE_STOP]
    words.sort(key=len, reverse=True)
    return words[:limit]


_SPACE_STOP = frozenset("""
and are but for from into that the their then this with without about over
""".split())


def html_to_text(value: str) -> str:
    """Turn an HTML fragment into plain text; fetched markup is data only."""
    text = _TAG.sub(" ", str(value or ""))
    text = _html.unescape(text)
    return _SPACE.sub(" ", text).strip()


def unescape_xml(value: str) -> str:
    return _SPACE.sub(" ", _html.unescape(_TAG.sub(" ", str(value or "")))).strip()


__all__ = ["ProviderAdapter", "ProviderError", "html_to_text", "search_terms",
           "unescape_xml"]
