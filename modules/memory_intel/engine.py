"""Memory Intelligence: classification, ingestion, consolidation, retrieval.

Design rules encoded here:

* **No overwrite.** A changed value writes a new version and links the old one
  through `lifecycle.supersedes`; the old row keeps its content, evidence and
  timestamp. A value measured under different conditions becomes a *separate*
  record (its identity key includes the condition) and the two are related with
  `contradicts`, not merged.
* **No bare numbers.** A quantity is stored with a canonical unit, or the
  ingestion is rejected with a reason. Unit spellings are normalised, never
  invented; a dimension mismatch is refused rather than converted.
* **No model authority.** `epistemic_status.classification` is one of
  `source_supported`, `user_supplied`, `system_observed`, `model_interpretation`.
  Only the first three can be produced by this engine, and only
  `source_supported` requires evidence links.
* **Idempotent ingestion.** Re-ingesting the same research produces
  `duplicate` outcomes and zero new records, so a retried job cannot double the
  corpus.
"""

from __future__ import annotations

import re
import time
from typing import Any, Iterable, Mapping

from modules.memory_intel.store import (
    MEMORY_TYPES,
    MemoryStore,
    MemoryStoreError,
    new_id,
    sha256_json,
)

# Predicate → (canonical unit, dimension, aliases)
QUANTITY_SCHEMA: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "thermal_conductivity": ("W/(m.K)", "thermal_conductivity",
                             ("w/(m·k)", "w/mk", "w/m·k", "w/(m.k)", "w/(m*k)")),
    "density": ("kg/m3", "density", ("kg/m3", "kg/m³", "g/cm3", "g/cm³")),
    "yield_strength": ("MPa", "stress", ("mpa", "n/mm2", "n/mm²")),
    "tensile_strength": ("MPa", "stress", ("mpa", "n/mm2", "n/mm²")),
    "coating_mass": ("g/m2", "coating_mass", ("g/m2", "g/m²", "gsm")),
    "thickness": ("mm", "length", ("mm", "um", "µm")),
    "temperature_limit": ("degC", "temperature", ("°c", "degc", "c")),
}

UNIT_FACTORS = {("length", "um"): 0.001, ("length", "µm"): 0.001}

FACET_PREDICATES = {
    "composition": "has_composition",
    "mechanical": "has_mechanical_property",
    "thermal": "has_thermal_property",
    "corrosion": "has_corrosion_behaviour",
    "coating": "has_coating_property",
    "standards": "governed_by_standard",
    "datasheet": "documented_in_datasheet",
    "application": "suitable_for_application",
    "limitations": "has_service_limitation",
}

# Facets whose values are usually numeric; used only to decide whether a claim
# *should* yield a quantity. A missing number is not an error for other facets.
QUANTITY_FACETS = {"thermal", "mechanical", "coating", "composition"}

_QUANTITY = re.compile(
    r"(?P<value>\d+(?:[.,]\d+)?)\s*(?P<unit>W/\(m[·.\*]?K\)|W/m[·.\*]?K|W/mK|kg/m[3³]|g/cm[3³]|"
    r"MPa|N/mm[2²]|GPa|g/m[2²]|mm|µm|um|°C|degC|%)(?![A-Za-z])", re.I)

_CONDITION = re.compile(
    r"(?:at|under|between)\s+(?P<value>-?\d+(?:\.\d+)?)\s*(?P<unit>°C|degC|K|%RH)(?![A-Za-z])",
    re.I)

_ENTITY_TYPE_HINTS = (
    ("steel", "engineering_material"), ("aluminium", "engineering_material"),
    ("aluminum", "engineering_material"), ("alloy", "engineering_material"),
    ("polymer", "engineering_material"), ("coating", "engineering_material"),
    ("model", "software_model"), ("server", "software_service"),
    ("api", "software_interface"), ("service", "software_service"),
)


class MemoryValidationError(Exception):
    def __init__(self, code: str, detail: str) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail


def canonical_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", (name or "").strip(" .,:;()[]")).strip()
    return cleaned.lower()


def entity_type_for(name: str) -> str:
    lowered = name.lower()
    for token, entity_type in _ENTITY_TYPE_HINTS:
        if token in lowered:
            return entity_type
    return "concept"


def normalise_quantity(value: float, unit: str) -> tuple[float, str, str]:
    """Return (value, canonical_unit, dimension) or raise on an unknown/ambiguous unit."""
    unit_key = unit.strip().lower()
    for predicate, (canonical, dimension, aliases) in QUANTITY_SCHEMA.items():
        if unit_key in aliases:
            factor = UNIT_FACTORS.get((dimension, unit_key))
            if factor is not None:
                return round(value * factor, 6), canonical, dimension
            return value, canonical, dimension
    raise MemoryValidationError("unknown_unit", f"unit {unit!r} has no defined canonical form")


def _condition(claim_text: str) -> dict[str, Any] | None:
    match = _CONDITION.search(claim_text)
    if not match:
        return None
    value = float(match.group("value"))
    unit = match.group("unit")
    unit = "degC" if unit.lower() in ("°c", "degc") else unit
    return {"value": value, "unit": unit}


def _grades(text: str) -> set[str]:
    """Grade-like tokens (304, 316L) excluding measurements.

    `400` in "at 400 °C" is a temperature, not a grade; treating it as one made
    every elevated-temperature claim look like a different alloy.
    """
    found: set[str] = set()
    for match in re.finditer(r"(?<![\d,])\b(\d{3}[a-z]?)\b(?![\d,])", text, re.I):
        following = text[match.end():match.end() + 4].strip().lower()
        if following.startswith(("°c", "degc", "w/", "mpa", "mm", "%")):
            continue
        preceding = text[max(0, match.start() - 4):match.start()].strip().lower()
        if preceding.endswith("at"):
            continue
        found.add(match.group(1).lower())
    return found


def match_subject(subjects: list[str], text: str) -> dict[str, Any]:
    """Deterministic mention resolution between a research subject and a claim.

    A claim names its subject in prose ("austenitic stainless steels"), not as
    the exact plan string. Matching is by distinctive tokens (the subject's
    words minus the shared head "steel") with a guard against grade confusion:
    a claim mentioning 316 cannot be attributed to a 304 subject. When two
    subjects remain equally specific the result is `ambiguous` and nothing is
    stored rather than a guess being stored.
    """
    tokens = set(re.findall(r"[a-z0-9]{2,}", text.lower()))
    grades = _grades(text)
    candidates: list[tuple[int, str, list[str]]] = []
    for subject in subjects:
        subject_tokens = set(re.findall(r"[a-z0-9]{2,}", subject.lower()))
        distinctive = subject_tokens - {"steel"}
        if not distinctive or not distinctive <= tokens:
            continue
        subject_grades = _grades(subject)
        if subject_grades and grades - subject_grades:
            continue  # the claim talks about a different grade
        candidates.append((len(distinctive), subject, sorted(distinctive & tokens)))
    if not candidates:
        return {"status": "unmatched", "detail": "no subject's distinctive terms occur in the claim"}
    candidates.sort(key=lambda row: -row[0])
    if len(candidates) > 1 and candidates[0][0] == candidates[1][0]:
        return {"status": "ambiguous",
                "detail": "equally specific candidates: " + ", ".join(c[1] for c in candidates[:3])}
    _, subject, matched = candidates[0]
    return {"status": "matched", "subject": subject, "method": "distinctive_token/1",
            "matched_terms": matched}


def _identity(memory_type: str, entity_id: str, predicate: str,
              condition: Mapping[str, Any] | None) -> str:
    """Identity of the *fact slot*, not of the value.

    Including the value here would mean two conflicting values for the same
    subject/predicate are two unrelated facts, and the contradiction would never
    be detected. The slot is (type, entity, predicate, conditions).
    """
    return sha256_json({"type": memory_type, "entity": entity_id, "predicate": predicate,
                        "condition": dict(condition or {})})


def _value_signature(obj: Mapping[str, Any]) -> str:
    if "value" in obj and obj.get("unit"):
        return f"{obj['value']}|{obj['unit']}"
    return str(obj.get("text") or "").strip().lower()[:200]


def _memory_text(record: Mapping[str, Any]) -> str:
    """Text used for semantic comparison of one memory record.

    Built from the structured fields rather than the raw FTS blob so a record
    with a numeric value still embeds as its subject, predicate and value.
    """
    obj = record.get("object") or {}
    subject = record.get("subject") or {}
    parts = [str(subject.get("name") or ""), str(record.get("predicate") or "").replace("_", " ")]
    if obj.get("value") is not None:
        parts.append(f"{obj.get('value')} {obj.get('unit') or ''}")
    if obj.get("text"):
        parts.append(str(obj["text"])[:400])
    condition = obj.get("condition") or {}
    if condition.get("value") is not None:
        parts.append(f"at {condition.get('value')} {condition.get('unit') or ''}")
    return " ".join(part for part in parts if part).strip() or "memory record"


class MemoryEngine:
    def __init__(self, store: MemoryStore | None = None, *, embedder: Any | None = None) -> None:
        self.store = store or MemoryStore()
        self._embedder = embedder

    # ── generic creation with per-type validation ────────────────────────
    def create(self, *, memory_type: str, subject: Mapping[str, Any], predicate: str,
               object_value: Mapping[str, Any], validity: Mapping[str, Any] | None = None,
               epistemic: Mapping[str, Any] | None = None,
               provenance: Mapping[str, Any] | None = None,
               evidence: Iterable[Mapping[str, Any]] = (), actor: str = "core") -> dict[str, Any]:
        if memory_type not in MEMORY_TYPES:
            raise MemoryValidationError("unknown_memory_type", memory_type)
        if not predicate or not re.match(r"^[a-z][a-z0-9_]{1,63}$", predicate):
            raise MemoryValidationError("invalid_predicate", str(predicate))
        subject = dict(subject)
        if not subject.get("name"):
            raise MemoryValidationError("missing_subject", "subject.name is required")
        if not subject.get("entity_id"):
            entity = self.store.resolve_entity(canonical_name(subject["name"]),
                                               subject.get("entity_type") or entity_type_for(subject["name"]),
                                               aliases=subject.get("aliases") or [])
            subject.update({"entity_id": entity["entity_id"], "name": subject["name"],
                            "entity_type": entity["entity_type"]})
        now = time.time()
        validity = {"valid_from": None, "valid_until": None, "recorded_at": now, **(validity or {})}
        epistemic = {"classification": "source_supported", "confidence_method": "evidence_assessment",
                     "limitations": [], **(epistemic or {})}
        if epistemic["classification"] == "source_supported" and not list(evidence):
            raise MemoryValidationError("evidence_required",
                                        "source_supported memory needs at least one evidence link")
        if memory_type in ("working", "prospective") and not (validity.get("expires_at")
                                                              or validity.get("due_at")):
            raise MemoryValidationError(
                "lifecycle_time_required",
                f"{memory_type} memory requires validity.expires_at or validity.due_at")
        provenance = {"research_id": None, "source_ids": [], "evidence_ids": [],
                      "trace_id": None, **(provenance or {})}
        identity = _identity(memory_type, subject["entity_id"], predicate,
                             object_value.get("condition"))
        search_text = " ".join(filter(None, [
            subject.get("name"), subject.get("entity_type"), predicate.replace("_", " "),
            str(object_value.get("property") or ""), str(object_value.get("value") or ""),
            str(object_value.get("unit") or ""), str(object_value.get("text") or ""),
        ]))
        written = self.store.write_version(
            memory_type=memory_type, subject=subject, predicate=predicate,
            object_value=object_value, validity=validity, epistemic=epistemic,
            provenance=provenance, lifecycle={"status": "active", "supersedes": None,
                                               "superseded_by": None}, identity_key=identity,
            search_text=search_text)
        link_count = self.store.link_evidence(written["memory_id"], written["version"], list(evidence))
        self.store.event("create", memory_id=written["memory_id"], version=written["version"],
                         actor=actor, detail={"type": memory_type, "predicate": predicate,
                                              "evidence_links": link_count})
        return {**self.store.get(written["memory_id"]), "created": True}

    # ── research → memory ────────────────────────────────────────────────
    def ingest_research(self, research: Mapping[str, Any], *, actor: str = "core",
                        dry_run: bool = False) -> dict[str, Any]:
        """Turn citation-validated research claims into candidate memory records."""
        research_id = research.get("research_id")
        claims = research.get("claims") or []
        subjects = (research.get("request") or {}).get("subjects") or []
        subjects = [s for s in subjects if s]
        outcomes: list[dict[str, Any]] = []
        created: list[dict[str, Any]] = []
        for claim in claims:
            outcome = self._ingest_claim(research, claim, subjects, actor=actor, dry_run=dry_run)
            outcomes.append(outcome)
            if outcome.get("memory"):
                created.append(outcome["memory"])
        summary = {
            "research_id": research_id,
            "claims_considered": len(claims),
            "created": sum(1 for o in outcomes if o["outcome"] == "created"),
            "duplicates": sum(1 for o in outcomes if o["outcome"] == "duplicate"),
            "contradictions": sum(1 for o in outcomes if o["outcome"] == "contradiction"),
            "superseded": sum(1 for o in outcomes if o["outcome"] == "superseded"),
            "rejected": sum(1 for o in outcomes if o["outcome"] == "rejected"),
            "outcomes": outcomes,
            "records": created,
        }
        if not dry_run:
            self.store.event("ingest_research", actor=actor,
                             detail={key: summary[key] for key in
                                     ("research_id", "claims_considered", "created", "duplicates",
                                      "contradictions", "rejected")})
        return summary

    def _ingest_claim(self, research: Mapping[str, Any], claim: Mapping[str, Any],
                      subjects: list[str], *, actor: str, dry_run: bool) -> dict[str, Any]:
        claim_id = claim.get("claim_id")
        text = str(claim.get("text") or "")
        if claim.get("verification_status") != "supported":
            return {"claim_id": claim_id, "outcome": "rejected",
                    "reason": "claim is not citation-validated"}
        if not claim.get("evidence"):
            return {"claim_id": claim_id, "outcome": "rejected", "reason": "no evidence linked"}
        match_info = match_subject(subjects, text)
        if match_info["status"] != "matched":
            return {"claim_id": claim_id, "outcome": "rejected",
                    "reason": f"subject_resolution_{match_info['status']}: "
                              f"{match_info.get('detail', '')}"}
        entity_name = match_info["subject"]
        facet = next((facet for facet in FACET_PREDICATES if facet in text.lower()), None)
        if facet is None:
            return {"claim_id": claim_id, "outcome": "rejected",
                    "reason": "claim does not map to a defined facet/predicate"}
        predicate = FACET_PREDICATES[facet]
        match = _QUANTITY.search(text)
        condition = _condition(text)
        if match:
            raw_unit = match.group("unit")
            try:
                value, unit, dimension = normalise_quantity(
                    float(match.group("value").replace(",", ".")), raw_unit)
            except MemoryValidationError as exc:
                return {"claim_id": claim_id, "outcome": "rejected",
                        "reason": f"{exc.code}: {exc.detail}"}
            object_value = {"property": predicate, "value": value, "unit": unit,
                            "dimension": dimension, "raw": match.group(0)}
            if condition:
                object_value["condition"] = condition
        elif facet in QUANTITY_FACETS:
            # A quantitative facet with no quantity is retained as a statement
            # with explicit kind, not dressed up as a measurement.
            object_value = {"property": predicate, "kind": "statement", "text": text[:400],
                            "quantity_expected": True}
        else:
            object_value = {"property": predicate, "kind": "statement", "text": text[:400]}

        evidence_links = [{"evidence_id": item.get("evidence_id"),
                           "source_id": item.get("source_id"),
                           "relationship": item.get("relationship", "supports"),
                           "quote": item.get("quote", ""),
                           "content_sha256": item.get("content_sha256", "")}
                          for item in claim.get("evidence", [])]
        if dry_run:
            return {"claim_id": claim_id, "outcome": "candidate",
                    "predicate": predicate, "entity": entity_name, "object": object_value}

        entity = self.store.resolve_entity(canonical_name(entity_name),
                                           entity_type_for(entity_name),
                                           aliases=[entity_name])
        identity = _identity("semantic", entity["entity_id"], predicate, condition)
        existing = self._current_by_identity(identity)
        if existing is not None:
            same = _value_signature(existing["object"]) == _value_signature(object_value)
            if same:
                self.store.event("duplicate_suppressed", memory_id=existing["memory_id"],
                                 actor=actor, detail={"claim_id": claim_id})
                return {"claim_id": claim_id, "outcome": "duplicate",
                        "memory": existing}
            independence = self._independence(existing, evidence_links, research)
            if independence["independent"]:
                # R21: two independent sources disagree under the same conditions.
                # Neither may overwrite the other; both are retained and the
                # disagreement is recorded explicitly.
                return self._record_discrepancy(
                    existing, entity, entity_name, predicate, object_value, condition,
                    research, claim, evidence_links, independence=independence, actor=actor)
            return self._supersede(existing, entity, entity_name, predicate, object_value,
                                   condition, research, claim, evidence_links, actor=actor)
        # A conflicting active value under *unspecified* conditions is not
        # automatically a new truth: keep it, but mark the pair as contradicting
        # so a reviewer sees both rather than only the newest.
        conflict = self._conflicting(entity["entity_id"], predicate, condition)
        memory = self.create(
            memory_type="semantic",
            subject={"entity_id": entity["entity_id"], "name": entity_name,
                     "entity_type": entity["entity_type"]},
            predicate=predicate, object_value=object_value,
            validity={"valid_from": None, "valid_until": None},
            epistemic={"classification": "source_supported",
                       "confidence_method": "evidence_assessment/1",
                       "limitations": (existing["epistemic_status"]["limitations"] if existing
                                       else [])},
            provenance={"research_id": research.get("research_id"),
                        "source_ids": sorted({item.get("source_id") for item in evidence_links
                                              if item.get("source_id")}),
                        "evidence_ids": [item.get("evidence_id") for item in evidence_links],
                        "trace_id": (research.get("provenance") or {}).get("trace_id"),
                        "subject_resolution": match_info},
            evidence=evidence_links, actor=actor)
        if conflict:
            self.store.relate(memory["memory_id"], "contradicts", conflict["memory_id"],
                              {"reason": "same predicate, different value, same conditions",
                               "claim_id": claim_id})
            self.store.event("conflict_detected", memory_id=memory["memory_id"], actor=actor,
                             detail={"other": conflict["memory_id"], "claim_id": claim_id})
            return {"claim_id": claim_id, "outcome": "contradiction", "memory": memory,
                    "conflicts_with": conflict["memory_id"]}
        return {"claim_id": claim_id, "outcome": "created", "memory": memory}

    def _supersede(self, existing: Mapping[str, Any], entity: Mapping[str, Any],
                   entity_name: str, predicate: str, object_value: Mapping[str, Any],
                   condition: Mapping[str, Any] | None, research: Mapping[str, Any],
                   claim: Mapping[str, Any], evidence_links: list[dict[str, Any]],
                   *, actor: str) -> dict[str, Any]:
        memory = self.create(
            memory_type="semantic",
            subject={"entity_id": entity["entity_id"], "name": entity_name,
                     "entity_type": entity["entity_type"]},
            predicate=predicate, object_value=object_value,
            validity={"valid_from": None, "valid_until": None},
            epistemic={"classification": "source_supported",
                       "confidence_method": "evidence_assessment/1",
                       "limitations": ["value changed across sources; see supersedes chain"]},
            provenance={"research_id": research.get("research_id"),
                        "source_ids": sorted({item.get("source_id") for item in evidence_links
                                              if item.get("source_id")}),
                        "evidence_ids": [item.get("evidence_id") for item in evidence_links],
                        "trace_id": (research.get("provenance") or {}).get("trace_id")},
            evidence=evidence_links, actor=actor)
        # `create` mints a new memory_id; move this version onto the existing id
        # so the two values are versions of one fact, not two unrelated facts.
        with self.store._connect() as connection:
            connection.execute("DELETE FROM records WHERE memory_id=? AND version=1",
                               (memory["memory_id"],))
            connection.execute("DELETE FROM record_fts WHERE memory_id=?", (memory["memory_id"],))
            connection.execute("DELETE FROM memory_evidence WHERE memory_id=?",
                               (memory["memory_id"],))
            connection.execute("DELETE FROM current WHERE memory_id=?", (memory["memory_id"],))
        version = int(existing["version"]) + 1
        written = self.store.write_version(
            memory_type="semantic", subject=memory["subject"], predicate=predicate,
            object_value=object_value,
            validity={**memory["validity"], },
            epistemic=memory["epistemic_status"], provenance=memory["provenance"],
            lifecycle={"status": "active", "supersedes": existing["version"],
                       "superseded_by": None},
            identity_key=_identity("semantic", entity["entity_id"], predicate, condition),
            search_text=" ".join(filter(None, [entity_name, predicate.replace("_", " "),
                                               str(object_value.get("value") or ""),
                                               str(object_value.get("unit") or ""),
                                               str(object_value.get("text") or "")])),
            memory_id=existing["memory_id"], version=version)
        self.store.link_evidence(existing["memory_id"], version, evidence_links)
        self.store.set_lifecycle(existing["memory_id"], existing["version"],
                                 status="superseded", superseded_by=version)
        self.store.relate(existing["memory_id"], "supersedes",
                          f"{existing['memory_id']}@v{version}",
                          {"from_version": existing["version"], "to_version": version,
                           "claim_id": claim.get("claim_id")})
        self.store.event("supersede", memory_id=existing["memory_id"], version=version,
                         actor=actor, detail={"superseded_version": existing["version"],
                                              "claim_id": claim.get("claim_id")})
        return {"claim_id": claim.get("claim_id"), "outcome": "superseded",
                "memory": self.store.get(existing["memory_id"]),
                "previous_version": existing["version"]}

    def _current_by_identity(self, identity: str) -> dict[str, Any] | None:
        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT memory_id FROM records WHERE identity_key=? "
                "ORDER BY version DESC, recorded_at DESC LIMIT 1",
                (identity,)).fetchone()
        if row is None:
            return None
        record = self.store.get(row["memory_id"])
        if record and record["lifecycle"]["status"] == "superseded":
            return record
        return record

    # ── discrepancy handling (R21) ───────────────────────────────────────
    @staticmethod
    def _independence(existing: Mapping[str, Any], evidence_links: list[dict[str, Any]],
                      research: Mapping[str, Any]) -> dict[str, Any]:
        """Are the existing and incoming claims from disjoint sources?

        Independence is required before a disagreement is reported as a
        contradiction. Two claims from the *same* source are a correction or a
        revision of one claim, which is a version, not a conflict between
        sources.
        """
        old_sources = set(existing["provenance"].get("source_ids") or [])
        new_sources = {item.get("source_id") for item in evidence_links if item.get("source_id")}
        old_research = existing["provenance"].get("research_id")
        new_research = research.get("research_id")
        disjoint = bool(old_sources) and bool(new_sources) and not (old_sources & new_sources)
        return {"independent": disjoint and old_research != new_research,
                "shared_sources": sorted(old_sources & new_sources),
                "existing_sources": sorted(old_sources),
                "incoming_sources": sorted(new_sources),
                "existing_research": old_research, "incoming_research": new_research}

    def _record_discrepancy(self, existing: Mapping[str, Any], entity: Mapping[str, Any],
                            entity_name: str, predicate: str,
                            object_value: Mapping[str, Any],
                            condition: Mapping[str, Any] | None, research: Mapping[str, Any],
                            claim: Mapping[str, Any], evidence_links: list[dict[str, Any]],
                            *, independence: Mapping[str, Any], actor: str) -> dict[str, Any]:
        memory = self.create(
            memory_type="semantic",
            subject={"entity_id": entity["entity_id"], "name": entity_name,
                     "entity_type": entity["entity_type"]},
            predicate=predicate, object_value=object_value,
            validity={"valid_from": None, "valid_until": None},
            epistemic={"classification": "source_supported",
                       "confidence_method": "evidence_assessment/1",
                       "limitations": [
                           "independent sources report different values under the same "
                           "conditions; this is unresolved, not a correction",
                           "both source claims and their evidence are retained"]},
            provenance={"research_id": research.get("research_id"),
                        "source_ids": sorted({item.get("source_id") for item in evidence_links
                                              if item.get("source_id")}),
                        "evidence_ids": [item.get("evidence_id") for item in evidence_links],
                        "trace_id": (research.get("provenance") or {}).get("trace_id"),
                        "subject_resolution": {"method": "distinctive_token/1",
                                               "independence": independence}},
            evidence=evidence_links, actor=actor)
        self.store.relate(memory["memory_id"], "contradicts", existing["memory_id"],
                          {"reason": "independent sources, same conditions, different value",
                           "independence": independence,
                           "claim_id": claim.get("claim_id")})
        contradiction = self.store.open_contradiction(
            subject_id=entity["entity_id"], predicate=predicate, condition=condition,
            claims=[
                {"memory_id": existing["memory_id"], "version": existing["version"],
                 "value": existing["object"].get("value"),
                 "unit": existing["object"].get("unit"),
                 "source_ids": existing["provenance"].get("source_ids", []),
                 "research_id": existing["provenance"].get("research_id")},
                {"memory_id": memory["memory_id"], "version": memory["version"],
                 "value": object_value.get("value"), "unit": object_value.get("unit"),
                 "source_ids": sorted({item.get("source_id") for item in evidence_links
                                       if item.get("source_id")}),
                 "research_id": research.get("research_id")},
            ])
        self.store.event("discrepancy_recorded", memory_id=memory["memory_id"], actor=actor,
                         detail={"contradiction_id": contradiction["contradiction_id"],
                                 "other": existing["memory_id"],
                                 "claim_id": claim.get("claim_id")})
        return {"claim_id": claim.get("claim_id"), "outcome": "contradiction",
                "memory": memory, "contradiction": contradiction,
                "conflicts_with": existing["memory_id"]}

    def _conflicting(self, entity_id: str, predicate: str,
                     condition: Mapping[str, Any] | None) -> dict[str, Any] | None:
        with self.store._connect() as connection:
            rows = connection.execute("SELECT memory_id FROM current").fetchall()
        for row in rows:
            record = self.store.get(row["memory_id"])
            if not record or record["lifecycle"]["status"] != "active":
                continue
            if (record["memory_type"] == "semantic"
                    and record["subject"].get("entity_id") == entity_id
                    and record["predicate"] == predicate):
                return record
        return None

    # ── retrieval ────────────────────────────────────────────────────────
    def retrieve(self, query: str, *, filters: Mapping[str, Any] | None = None,
                 include_provenance: bool = True, include_history: bool = False,
                 limit: int = 20, as_of: float | None = None,
                 mode: str = "lexical") -> dict[str, Any]:
        filters = dict(filters or {})
        types = set(filters.get("memory_types") or [])
        statuses = set(filters.get("lifecycle_status") or ["active"])
        entities = {canonical_name(name) for name in filters.get("entities") or []}
        moment = as_of if as_of is not None else time.time()
        wants_versions = bool(statuses) and "active" not in statuses
        if wants_versions:
            candidates = self.store.search_versions(query, limit=max(limit * 4, 40))
        else:
            candidates = self.store.search(query, limit=max(limit * 4, 40))
        if not candidates and query:
            # Entity/identifier lookup is a legitimate path when the query is a
            # name rather than a bag of words.
            candidates = [record for record in self._all_current()
                          if canonical_name(record["subject"].get("name", "")) in canonical_name(query)]
        matches, excluded = [], []
        for record in candidates:
            if types and record["memory_type"] not in types:
                excluded.append({"memory_id": record["memory_id"], "reason": "memory_type_filter"})
                continue
            if statuses and record["lifecycle"]["status"] not in statuses:
                excluded.append({"memory_id": record["memory_id"],
                                 "reason": f"lifecycle_{record['lifecycle']['status']}"})
                continue
            if entities and canonical_name(record["subject"].get("name", "")) not in entities:
                excluded.append({"memory_id": record["memory_id"], "reason": "entity_filter"})
                continue
            validity = record["validity"]
            if validity.get("valid_from") and float(validity["valid_from"]) > moment:
                excluded.append({"memory_id": record["memory_id"], "reason": "not_yet_valid"})
                continue
            if validity.get("valid_until") and float(validity["valid_until"]) < moment:
                excluded.append({"memory_id": record["memory_id"], "reason": "expired_by_validity"})
                continue
            if (not wants_versions and (record["version"] > 1
                                        or record["lifecycle"].get("supersedes"))):
                excluded.append({"memory_id": record["memory_id"],
                                 "version": record["version"] - 1,
                                 "reason": "lifecycle_superseded",
                                 "note": "older version retained; retrieve by version or "
                                         "with include_history"})
            if not include_provenance:
                record.pop("evidence", None)
            if include_history:
                record["history"] = self.store.history(record["memory_id"])
            matches.append(record)
        selected, semantic = self._apply_mode(query, matches, mode=mode, limit=limit)
        return {
            "contract": "niblit.memory-query/1",
            "query": query,
            "as_of": moment,
            "filters": {"memory_types": sorted(types), "lifecycle_status": sorted(statuses),
                        "entities": sorted(entities)},
            "results": selected[:limit],
            "excluded": excluded[:40],
            "count": min(len(selected), limit),
            "retrieval_mode": mode,
            "semantic_search": semantic,
        }

    def _apply_mode(self, query: str, matches: list[dict[str, Any]], *, mode: str,
                    limit: int) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Apply an explicit retrieval mode; never substitute one silently.

        `lexical`, `semantic` and `hybrid` are distinct strategies. If semantic
        retrieval is requested and no verified embedding identity exists, the
        response says so and keeps the lexical ordering, rather than presenting
        lexical results as if a model ranked them.
        """
        if mode == "lexical" or not matches:
            return matches, {"available": False, "requested_mode": mode,
                             "executed_mode": "lexical",
                             "reason": "lexical retrieval is the default"}
        from modules.internet.embeddings import EmbeddingClient, EmbeddingUnavailable

        client = self._embedder or EmbeddingClient()
        identity = client.identity()
        if identity is None:
            return matches, {"available": False, "requested_mode": mode,
                             "executed_mode": "lexical",
                             "reason": client.unavailable_reason,
                             "degraded": True}
        texts = [_memory_text(record) for record in matches]
        try:
            batch = client.embed([query, *texts], kind="query")
            query_vector = batch.vectors[0]
            document_vectors = batch.vectors[1:]
        except EmbeddingUnavailable as exc:
            return matches, {"available": False, "requested_mode": mode,
                             "executed_mode": "lexical", "reason": str(exc),
                             "degraded": True}
        from modules.internet.embeddings import cosine

        lexical_rank = {record["memory_id"]: index for index, record in enumerate(matches)}
        scored = []
        for index, record in enumerate(matches):
            score = cosine(query_vector, document_vectors[index])
            scored.append({**record, "semantic_score": round(score, 6)})
        semantic = {"available": True, "requested_mode": mode, "executed_mode": mode,
                    "model_id": identity.model_id,
                    "weights_sha256": identity.weights_sha256,
                    "dimensions": identity.dimensions,
                    "preprocessing_version": identity.preprocessing_version,
                    "distance_metric": identity.distance_metric}
        if mode == "semantic":
            scored.sort(key=lambda item: (-item["semantic_score"], item["memory_id"]))
            return scored, semantic
        # hybrid: reciprocal rank fusion over the lexical order and the semantic order
        semantic_order = sorted(scored, key=lambda item: (-item["semantic_score"],
                                                          item["memory_id"]))
        scores: dict[str, float] = {}
        for rank, record in enumerate(matches):
            scores[record["memory_id"]] = scores.get(record["memory_id"], 0.0) + 1 / (60 + rank + 1)
        for rank, record in enumerate(semantic_order):
            scores[record["memory_id"]] = scores.get(record["memory_id"], 0.0) + 1 / (60 + rank + 1)
        for record in scored:
            record["fusion_score"] = round(scores.get(record["memory_id"], 0.0), 8)
            record["lexical_rank"] = lexical_rank.get(record["memory_id"])
        scored.sort(key=lambda item: (-item["fusion_score"], item["memory_id"]))
        semantic["fusion"] = "reciprocal_rank_fusion(k=60)"
        return scored, semantic

    def _all_current(self) -> list[dict[str, Any]]:
        with self.store._connect() as connection:
            rows = connection.execute("SELECT memory_id FROM current").fetchall()
        return [record for record in (self.store.get(row["memory_id"]) for row in rows) if record]

    # ── lifecycle ────────────────────────────────────────────────────────
    def lifecycle(self, memory_id: str, action: str, *, actor: str = "core",
                  reason: str = "") -> dict[str, Any]:
        record = self.store.get(memory_id)
        if record is None:
            raise MemoryStoreError(f"unknown memory: {memory_id}")
        if action == "archive":
            updated = self.store.set_lifecycle(memory_id, record["version"], status="archived")
        elif action == "expire":
            updated = self.store.set_lifecycle(memory_id, record["version"], status="expired")
        elif action == "restore":
            if record["lifecycle"]["status"] not in ("archived", "expired"):
                raise MemoryValidationError("invalid_transition",
                                            f"cannot restore from {record['lifecycle']['status']}")
            updated = self.store.set_lifecycle(memory_id, record["version"], status="active")
        elif action == "delete":
            manifest = self.store.purge(memory_id)
            return {"action": "delete", **manifest}
        else:
            raise MemoryValidationError("unknown_action", action)
        self.store.event(action, memory_id=memory_id, version=record["version"], actor=actor,
                         detail={"reason": reason, "previous": record["lifecycle"]["status"]})
        return {"action": action, "memory": updated}

    def capabilities(self) -> dict[str, Any]:
        embedder = self._embedder
        configured = bool(getattr(embedder, "base_url", "")) or bool(
            __import__("os").environ.get("NIBLIT_CLOUD_URL")
            or __import__("os").environ.get("NIBLIT_INFERENCE_URL"))
        return {
            "contract": "niblit.memory-record/1",
            "memory_types": list(MEMORY_TYPES),
            "storage": {"path": str(self.store.path), "engine": "sqlite", "fts": "fts5"},
            "semantic_search": {
                "available": configured,
                "method": "on_demand_rerank",
                "reason": "" if configured else "NIBLIT_CLOUD_URL is not configured",
                "identity": "verified per request against /v1/embeddings/model",
                "modes": ["lexical", "semantic", "hybrid"],
            },
            "contradictions": {"statuses": ["unresolved", "resolved", "dismissed"],
                               "route": "/memory/contradictions"},
            "scheduler": {"owned_by": "core.existing_scheduler",
                          "prospective_due_query": "/memory/due"},
            "quantities": {key: {"unit": value[0], "dimension": value[1]}
                           for key, value in QUANTITY_SCHEMA.items()},
            "knowledge_graph": {"representation": "relational relations table",
                                "reason": "no RDF/OWL requirement established; see ADR"},
        }


__all__ = ["FACET_PREDICATES", "MemoryEngine", "MemoryValidationError", "QUANTITY_SCHEMA",
           "canonical_name", "entity_type_for", "match_subject", "normalise_quantity"]
