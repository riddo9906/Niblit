"""Artifact-generation worker.

The supervisor routes an ``artifact_generation`` request here. The worker reads
only what the user actually wrote: it extracts contact details and labelled
sections deterministically, renders the PDF from those facts, registers it and
returns metadata. It never invents a fact it was not given, and it declines
(returning ``None`` so the normal chat path continues) when the message does not
carry enough structure to produce a truthful document.
"""

from __future__ import annotations

import re
from typing import Any

from .cv import CVError, cv_blocks, cv_filename, normalize_cv
from .pdf_writer import render_pdf
from .store import ArtifactError, get_store

_PDF_REQUEST = re.compile(r"(?i)\b(pdf|resume|cv|curriculum\s+vitae)\b")
_MAKING = re.compile(r"(?i)\b(make|create|generate|build|produce|write|render|prepare)\b")
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE = re.compile(r"(?:(?:\+|00)\d{1,3}[\s-]?)?(?:\(?\d{2,4}\)?[\s-]?){2,4}\d{2,4}")
_LABEL = re.compile(r"^\s*(name|full name|email|e-mail|phone|mobile|location|address|headline|title)\s*[:\-]\s*(.+)$", re.I)
_HEADING = re.compile(
    r"^\s*(summary|profile|objective|experience|work experience|employment|education|skills|projects|certifications)\s*:?\s*$",
    re.I,
)
_BULLET = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)$")

_SECTION_KEYS = {
    "summary": "summary",
    "profile": "summary",
    "objective": "summary",
    "experience": "experience",
    "work experience": "experience",
    "employment": "experience",
    "education": "education",
    "skills": "skills",
    "projects": "projects",
    "certifications": "certifications",
}


def is_artifact_request(text: str) -> bool:
    if not isinstance(text, str) or len(text) < 20:
        return False
    return bool(_PDF_REQUEST.search(text) and _MAKING.search(text))


def _split_sections(text: str) -> tuple[dict[str, str], str, dict[str, str]]:
    """Return (labelled fields, free text before the first heading, sections)."""
    fields: dict[str, str] = {}
    sections: dict[str, list[str]] = {}
    current: str | None = None
    preamble: list[str] = []

    for raw_line in text.splitlines():
        line = raw_line.rstrip()
        label = _LABEL.match(line)
        if label and current is None:
            key = label.group(1).strip().lower().replace("e-mail", "email").replace("full name", "name")
            fields.setdefault(key, label.group(2).strip()[:300])
            continue
        heading = _HEADING.match(line)
        if heading:
            current = _SECTION_KEYS.get(heading.group(1).strip().lower(), "summary")
            sections.setdefault(current, [])
            continue
        if current is None:
            if line.strip():
                preamble.append(line.strip())
        else:
            sections[current].append(line)

    return fields, "\n".join(preamble), {k: "\n".join(v).strip() for k, v in sections.items()}


def _parse_experience(block: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for line in block.splitlines():
        if not line.strip():
            continue
        bullet = _BULLET.match(line)
        if bullet:
            if current is not None:
                current["bullets"].append(bullet.group(1).strip()[:300])
            continue
        # "Title at Org (2020-2023)" / "Title — Org, 2020–2023"
        heading = re.split(r"\s+(?:at|@|—|–|\||,)\s+", line.strip(), maxsplit=1)
        title = heading[0].strip()[:160]
        rest = heading[1].strip()[:200] if len(heading) > 1 else ""
        period = ""
        period_match = re.search(r"\(?((?:19|20)\d{2}\s*(?:[-–—]\s*(?:(?:19|20)\d{2}|present))?)\)?", rest, re.I)
        if period_match:
            period = period_match.group(1)
            rest = (rest[: period_match.start()] + rest[period_match.end():]).strip(" ,;|")
        current = {"title": title, "organisation": rest, "period": period, "bullets": []}
        entries.append(current)
    return entries[:12]


def _parse_education(block: str) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for line in block.splitlines():
        if not line.strip() or _BULLET.match(line):
            continue
        parts = re.split(r"\s+(?:at|@|—|–|\||,)\s+", line.strip(), maxsplit=1)
        period = ""
        period_match = re.search(r"((?:19|20)\d{2}\s*(?:[-–—]\s*(?:(?:19|20)\d{2}|present))?)", line, re.I)
        if period_match:
            period = period_match.group(1)
        entries.append(
            {
                "qualification": parts[0].strip()[:200],
                "organisation": (parts[1].strip()[:200] if len(parts) > 1 else ""),
                "period": period,
            }
        )
    return entries[:12]


def extract_cv(text: str) -> dict[str, Any]:
    """Build the smallest truthful CV the message supports."""
    fields, preamble, sections = _split_sections(text)

    name = fields.get("name") or fields.get("full name") or ""
    if not name:
        first = next((line for line in preamble.splitlines() if line.strip()), "")
        # A bare first line is only treated as a name when it looks like one.
        if first and len(first.split()) <= 5 and "@" not in first and not re.search(r"\d", first):
            name = first.strip()
    if not name:
        raise CVError("name_not_found", "the message did not state a name")

    email = fields.get("email") or ""
    if not email:
        match = _EMAIL.search(text)
        email = match.group(0) if match else ""
    phone = fields.get("phone") or fields.get("mobile") or ""
    if not phone:
        match = _PHONE.search(text)
        phone = match.group(0).strip() if match else ""

    experience = _parse_experience(sections.get("experience", ""))
    education = _parse_education(sections.get("education", ""))
    skills = [
        part.strip()
        for part in re.split(r"[,;\n]", sections.get("skills", ""))
        if part.strip()
    ][:60]

    payload = {
        "name": name,
        "headline": fields.get("headline") or fields.get("title") or "",
        "contact": {
            "email": email,
            "phone": phone,
            "location": fields.get("location") or fields.get("address") or "",
        },
        "summary": sections.get("summary", ""),
        "experience": experience,
        "education": education,
        "skills": skills,
    }
    if not (email or phone or experience or education or skills or payload["summary"]):
        raise CVError("cv_not_structured", "the message carried no contact or section detail")
    return payload


def handle(text: str, *, owner: str, ttl_seconds: int = 24 * 60 * 60) -> dict[str, Any] | None:
    """Render and register a CV PDF, or return None to keep the normal chat path."""
    if not is_artifact_request(text):
        return None
    try:
        cv = normalize_cv(extract_cv(text))
        blocks = cv_blocks(cv)
        data = render_pdf(blocks)
        store = get_store()
        store.purge_expired()
        entry = store.create(
            data=data,
            filename=cv_filename(cv),
            owner=owner,
            ttl_seconds=ttl_seconds,
        )
    except (CVError, ArtifactError, ValueError):
        return None

    return {
        "reply": (
            f"Your CV PDF is ready: {entry['filename']} "
            f"({entry['size']} bytes, SHA-256 {entry['sha256'][:16]}…). "
            "Download it from the card below. The file lives on this desktop and "
            "expires automatically."
        ),
        "artifact": {
            **entry,
            "download_path": f"/api/artifacts/{entry['artifact_id']}/download",
        },
        "model": "niblit-artifact-worker",
    }
