"""``modules/knowledge_acquisition/contracts.py`` — one record shape for every provider.

A normalised knowledge record keeps all provenance the retrieval and prompt
layers need. Imported text is a source observation, never a verified fact:
``verification`` is fixed to ``unverified`` and there is no API to change it.

Contract: ``niblit.knowledge/1``.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from typing import Any, Iterable

CONTRACT = "niblit.knowledge/1"

#: Keyless, read-only providers approved for Stage 1.
APPROVED_PROVIDERS = (
    "wikipedia",
    "wikidata",
    "openalex",
    "arxiv",
    "crossref",
    "github",
    "stack_exchange",
)

#: Every field a stored record must carry. Used by tests and by the store.
PROVENANCE_FIELDS = (
    "provider",
    "source_url",
    "published_at",
    "ingested_at",
    "last_verified_at",
    "document_id",
    "document_version",
    "licence",
    "keywords",
    "entities",
    "embedding_model",
    "embedding_version",
    "confidence",
    "verification",
)

_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+#/-]{1,40}")
_STOP = frozenset("""
a an and are as at be by for from has have in into is it its of on or that the
their this to was were will with without not no can could should would may
""".split())


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso(value: Any) -> str:
    """Return an ISO-8601 UTC timestamp, or ``""`` when the source has none."""
    if value is None or value == "":
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), timezone.utc).isoformat()
        except (ValueError, OSError, OverflowError):
            return ""
    text = str(value).strip()
    if not text:
        return ""
    candidate = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        return ""
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def tokens(text: str) -> list[str]:
    return [word.casefold() for word in _WORD.findall(str(text or ""))]


def derive_keywords(text: str, limit: int = 12) -> tuple[str, ...]:
    counts: dict[str, int] = {}
    for word in tokens(text):
        if len(word) < 4 or word in _STOP:
            continue
        counts[word] = counts.get(word, 0) + 1
    ranked = sorted(counts, key=lambda word: (-counts[word], word))
    return tuple(ranked[:limit])


def _clean_list(values: Iterable[Any], *, lower: bool = True) -> tuple[str, ...]:
    seen: list[str] = []
    for value in values or ():
        text = str(value or "").strip()
        if not text or len(text) > 120:
            continue
        if lower:
            text = text.casefold()
        if text not in seen:
            seen.append(text)
    return tuple(seen[:24])


@dataclass(frozen=True)
class KnowledgeRecord:
    """One provider document, normalised and bounded for ingestion."""

    provider: str
    source_url: str
    title: str
    text: str
    published_at: str
    document_id: str
    document_version: str
    licence: str
    confidence: float
    ingested_at: str = field(default_factory=utc_now)
    last_verified_at: str = field(default_factory=utc_now)
    keywords: tuple[str, ...] = ()
    entities: tuple[str, ...] = ()
    embedding_model: str = ""
    embedding_version: str = ""
    verification: str = "unverified"
    language: str = "en"
    media_type: str = "text/plain"

    def __post_init__(self):
        if self.provider not in APPROVED_PROVIDERS:
            raise ValueError("provider is not an approved Stage 1 source")
        if not re.match(r"^https?://[^\s]+$", self.source_url or ""):
            raise ValueError("source_url must be an absolute HTTP(S) URL")
        if not self.text or not self.text.strip():
            raise ValueError("record text is empty")
        if len(self.text) > 40000:
            raise ValueError("record text exceeds the bounded size")
        if self.verification != "unverified":
            raise ValueError("imported knowledge is never a verified fact")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise ValueError("confidence must be within 0..1")
        if not self.document_id.strip() or not self.document_version.strip():
            raise ValueError("document id and version are required")
        if not self.licence.strip():
            raise ValueError("licence or usage note is required")

    # ── identity ─────────────────────────────────────────────────────────────
    @property
    def content_hash(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    @property
    def citation(self) -> str:
        return self.source_url

    def provenance(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "source_url": self.source_url,
            "title": self.title,
            "published_at": self.published_at,
            "ingested_at": self.ingested_at,
            "last_verified_at": self.last_verified_at,
            "document_id": self.document_id,
            "document_version": self.document_version,
            "licence": self.licence,
            "keywords": list(self.keywords),
            "entities": list(self.entities),
            "embedding_model": self.embedding_model,
            "embedding_version": self.embedding_version,
            "confidence": float(self.confidence),
            "verification": self.verification,
            "media_type": self.media_type,
            "language": self.language,
            "content_hash": self.content_hash,
            "contract": CONTRACT,
        }

    def with_embedding(self, model: str, version: str) -> "KnowledgeRecord":
        return replace(self, embedding_model=str(model), embedding_version=str(version))

    def chunks(self, max_chars: int = 900) -> list[tuple[str, str]]:
        """Split on word boundaries; each location names the source and chunk."""
        words = self.text.split()
        parts: list[str] = []
        buffer = ""
        for word in words:
            addition = (word if not buffer else " " + word)
            if buffer and len(buffer) + len(addition) > max_chars:
                parts.append(buffer)
                buffer = word
            else:
                buffer += addition
        if buffer:
            parts.append(buffer)
        if not parts:
            parts = [self.text[:max_chars]]
        root = self.source_url.split("#", 1)[0]
        return [(part, f"{root}#chunk={index}") for index, part in enumerate(parts)]

    def to_metadata(self) -> dict[str, Any]:
        return {
            "source_type": f"{self.provider}_knowledge",
            "confidence": float(self.confidence),
            "observed_at": self.published_at or self.ingested_at,
            "sensitivity": "public",
            "structured": {
                "contract": CONTRACT,
                "provider": self.provider,
                "document_id": self.document_id,
                "document_version": self.document_version,
                "keywords": list(self.keywords),
                "entities": list(self.entities),
                "licence": self.licence,
                "verification": self.verification,
            },
            "provenance": {
                "provider": self.provider,
                "source_url": self.source_url,
                "published_at": self.published_at,
                "document_id": self.document_id,
                "document_version": self.document_version,
                "licence": self.licence,
                "retrieved_at": self.ingested_at,
                "last_verified_at": self.last_verified_at,
                "keywords": list(self.keywords),
                "entities": list(self.entities),
                "verification": self.verification,
                "truth_verified": False,
                "contract": CONTRACT,
            },
        }


def build_record(*, provider: str, source_url: str, title: str, text: str,
                 published_at: Any = "", document_id: str = "", document_version: str = "",
                 licence: str, confidence: float = 0.5,
                 keywords: Iterable[str] = (), entities: Iterable[str] = (),
                 language: str = "en", media_type: str = "text/plain",
                 embedding_model: str = "", embedding_version: str = "") -> KnowledgeRecord:
    """Normalise provider output into the shared contract.

    Missing identifiers are derived from the URL and the text so every record
    is addressable; no value is invented for a publication date.
    """
    body = re.sub(r"[ \t\r\f\v]+", " ", str(text or "")).strip()
    clean_keywords = _clean_list(keywords)
    if not clean_keywords:
        clean_keywords = derive_keywords(body)
    stamp = utc_now()
    return KnowledgeRecord(
        provider=provider,
        source_url=str(source_url or "").strip(),
        title=str(title or "").strip()[:300],
        text=body[:20000],
        published_at=iso(published_at),
        document_id=str(document_id or "").strip() or "sha256:" + hashlib.sha256(
            str(source_url).encode("utf-8")).hexdigest()[:24],
        document_version=str(document_version or "").strip() or hashlib.sha256(
            str(text).encode("utf-8")).hexdigest()[:16],
        licence=str(licence),
        confidence=float(confidence),
        ingested_at=stamp,
        last_verified_at=stamp,
        keywords=clean_keywords,
        entities=_clean_list(entities, lower=False),
        embedding_model=str(embedding_model or ""),
        embedding_version=str(embedding_version or ""),
        language=str(language or "en")[:16],
        media_type=str(media_type or "text/plain")[:64],
    )


__all__ = ["CONTRACT", "APPROVED_PROVIDERS", "PROVENANCE_FIELDS", "KnowledgeRecord",
           "build_record", "derive_keywords", "iso", "tokens", "utc_now"]
