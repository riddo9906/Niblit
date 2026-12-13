"""Wikidata entity facts (wbsearchentities + EntityData, keyless, CC0)."""
from __future__ import annotations

from .base import ProviderAdapter, search_terms
from .transport import Transport

API = "https://www.wikidata.org/w/api.php"
ENTITY = "https://www.wikidata.org/wiki/Special:EntityData/{}.json"

#: A small, readable property set. Unknown properties are listed by id only.
PROPERTIES = {
    "P31": "instance of",
    "P279": "subclass of",
    "P571": "inception",
    "P856": "official website",
    "P17": "country",
    "P361": "part of",
    "P527": "has part",
    "P155": "follows",
    "P156": "followed by",
}


def _claim_value(claim):
    data = ((claim.get("mainsnak") or {}).get("datavalue") or {}).get("value")
    if isinstance(data, dict):
        return str(data.get("id") or data.get("time") or data.get("text") or data.get("amount") or "").strip()
    return str(data or "").strip()


class WikidataAdapter(ProviderAdapter):
    name = "wikidata"
    licence = "CC0 1.0 (Wikidata structured data)"
    homepage = "https://www.wikidata.org/"

    def acquire(self, topic, transport: Transport, *, limit=2):
        search = self.json(transport, API, {
            "action": "wbsearchentities", "search": topic, "language": "en",
            "uselang": "en", "format": "json", "limit": max(1, min(limit, 3)),
        })
        if not search.get("search"):
            # Entity search matches labels, not a sentence. One bounded retry
            # with the longest content word; never invent an entity id.
            words = search_terms(topic, 1)
            if not words:
                return []
            search = self.json(transport, API, {
                "action": "wbsearchentities", "search": words[0], "language": "en",
                "uselang": "en", "format": "json", "limit": max(1, min(limit, 3)),
            })
        records = []
        for hit in (search.get("search") or [])[:limit]:
            entity_id = str(hit.get("id") or "").strip()
            if not entity_id.startswith("Q"):
                continue
            data = self.json(transport, ENTITY.format(entity_id))
            entity = (data.get("entities") or {}).get(entity_id) or {}
            label = str((entity.get("labels") or {}).get("en", {}).get("value") or hit.get("label") or entity_id)
            description = str((entity.get("descriptions") or {}).get("en", {}).get("value") or "")
            lines = [f"{label} ({entity_id})"]
            if description:
                lines.append(description)
            entities = [label, entity_id]
            for prop, claim_list in (entity.get("claims") or {}).items():
                if prop not in PROPERTIES:
                    continue
                value = _claim_value((claim_list or [{}])[0])
                if not value:
                    continue
                lines.append(f"{PROPERTIES[prop]} ({prop}): {value}")
                if value.startswith("Q"):
                    entities.append(value)
            if len(lines) == 1:
                continue  # no usable facts
            records.append(self.document(
                source_url=f"https://www.wikidata.org/wiki/{entity_id}",
                title=label,
                text="\n".join(lines)[:6000],
                published_at="",
                document_id=entity_id,
                document_version=str(entity.get("lastrevid") or ""),
                keywords=[description] if description else [],
                entities=entities,
            ))
        return records
