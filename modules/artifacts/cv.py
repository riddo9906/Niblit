"""Structured CV validation and document-block construction.

The model never writes PDF bytes. It supplies (or a deterministic parser
extracts) structured facts, and this module validates them into a fixed schema
before the renderer lays them out.
"""

from __future__ import annotations

import re
from typing import Any, Mapping

MAX_TEXT = 4000
MAX_ITEMS = 24
MAX_BULLETS = 12

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


class CVError(ValueError):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail


def _text(value: Any, *, required: bool = False, limit: int = MAX_TEXT) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise CVError("field_required")
    return text[:limit]


def _list(value: Any, *, limit: int = MAX_ITEMS) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [part.strip() for part in value.split(",")]
    elif isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value]
    else:
        raise CVError("list_expected")
    return [part[:300] for part in parts if part][:limit]


def normalize_cv(payload: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, Mapping):
        raise CVError("cv_object_required")

    name = _text(payload.get("name"), required=True, limit=120)
    headline = _text(payload.get("headline"), limit=160)

    contact_raw = payload.get("contact")
    contact_raw = contact_raw if isinstance(contact_raw, Mapping) else {}
    email = _text(contact_raw.get("email"), limit=160)
    if email and not _EMAIL.match(email):
        raise CVError("email_invalid")

    contact = {
        "email": email,
        "phone": _text(contact_raw.get("phone"), limit=60),
        "location": _text(contact_raw.get("location"), limit=120),
        "links": _list(contact_raw.get("links"), limit=6),
    }

    experience = []
    raw_experience = payload.get("experience") or []
    if not isinstance(raw_experience, list):
        raise CVError("experience_list_required")
    for item in raw_experience[:MAX_ITEMS]:
        if not isinstance(item, Mapping):
            continue
        title = _text(item.get("title"), limit=160)
        org = _text(item.get("organisation") or item.get("org") or item.get("company"), limit=160)
        if not title and not org:
            continue
        experience.append(
            {
                "title": title,
                "organisation": org,
                "period": _text(item.get("period") or item.get("dates"), limit=80),
                "bullets": _list(item.get("bullets") or item.get("highlights"), limit=MAX_BULLETS),
            }
        )

    education = []
    raw_education = payload.get("education") or []
    if not isinstance(raw_education, list):
        raise CVError("education_list_required")
    for item in raw_education[:MAX_ITEMS]:
        if not isinstance(item, Mapping):
            continue
        qualification = _text(item.get("qualification") or item.get("title"), limit=200)
        org = _text(item.get("organisation") or item.get("institution"), limit=200)
        if not qualification and not org:
            continue
        education.append(
            {
                "qualification": qualification,
                "organisation": org,
                "period": _text(item.get("period") or item.get("dates"), limit=80),
            }
        )

    return {
        "schema": "niblit.cv/1",
        "name": name,
        "headline": headline,
        "contact": contact,
        "summary": _text(payload.get("summary"), limit=MAX_TEXT),
        "experience": experience,
        "education": education,
        "skills": _list(payload.get("skills"), limit=60),
    }


def cv_filename(cv: Mapping[str, Any]) -> str:
    name = re.sub(r"[^A-Za-z0-9]+", "-", str(cv.get("name") or "candidate")).strip("-").lower()
    return f"{name or 'candidate'}-cv.pdf"


def cv_blocks(cv: Mapping[str, Any]) -> list[dict[str, str]]:
    """Turn a normalized CV into ordered renderer blocks."""
    blocks: list[dict[str, str]] = [{"kind": "h1", "text": str(cv["name"])}]
    if cv.get("headline"):
        blocks.append({"kind": "body", "text": str(cv["headline"])})

    contact = cv.get("contact") or {}
    line = "  ·  ".join(
        part
        for part in (
            str(contact.get("email") or ""),
            str(contact.get("phone") or ""),
            str(contact.get("location") or ""),
        )
        if part
    )
    if line:
        blocks.append({"kind": "body", "text": line})
    for link in contact.get("links") or []:
        blocks.append({"kind": "body", "text": link})

    if cv.get("summary"):
        blocks.append({"kind": "space", "text": ""})
        blocks.append({"kind": "h2", "text": "Summary"})
        blocks.append({"kind": "body", "text": str(cv["summary"])})

    if cv.get("experience"):
        blocks.append({"kind": "space", "text": ""})
        blocks.append({"kind": "h2", "text": "Experience"})
        for item in cv["experience"]:
            heading = " — ".join(
                part for part in (item.get("title"), item.get("organisation")) if part
            )
            if item.get("period"):
                heading = f"{heading}  ({item['period']})" if heading else str(item["period"])
            blocks.append({"kind": "body", "text": heading})
            for bullet in item.get("bullets") or []:
                blocks.append({"kind": "bullet", "text": bullet})

    if cv.get("education"):
        blocks.append({"kind": "space", "text": ""})
        blocks.append({"kind": "h2", "text": "Education"})
        for item in cv["education"]:
            heading = " — ".join(
                part for part in (item.get("qualification"), item.get("organisation")) if part
            )
            if item.get("period"):
                heading = f"{heading}  ({item['period']})" if heading else str(item["period"])
            blocks.append({"kind": "body", "text": heading})

    if cv.get("skills"):
        blocks.append({"kind": "space", "text": ""})
        blocks.append({"kind": "h2", "text": "Skills"})
        blocks.append({"kind": "body", "text": ", ".join(str(skill) for skill in cv["skills"])})

    return blocks
