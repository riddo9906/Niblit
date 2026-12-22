"""Build graded learning datasets from documents Niblit is allowed to keep.

A document enters only with a licence that is on the allowlist, a title, and a
place it came from. The licence gate is first, because a corpus that cannot say
where it came from cannot be shipped, shared or trained on with a clear heart.

Every document also gets a measured reading band. If a human states a level, the
stated level is kept and the measured band is recorded beside it. They are not
averaged and the tool does not quietly prefer one: a disagreement is information,
and a person reading the manifest should see it.

The reading measure here is a small, explainable set of counts. It is not a
validated readability formula and the docstring says so on purpose. It sorts
simple prose from dense prose well enough to place a document on a shelf; it does
not measure comprehension, and nothing downstream may claim that it does.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Tuple

LEVELS: Tuple[str, ...] = ("preschool", "primary", "secondary", "university")
SUBJECTS: Tuple[str, ...] = (
    "language",
    "mathematics",
    "science",
    "social_studies",
    "computing",
    "arts",
    "health",
    "general",
)

ALLOWED_LICENCES: Tuple[str, ...] = (
    "public-domain",
    "cc0-1.0",
    "cc-by-4.0",
    "cc-by-sa-4.0",
    "cc-by-nc-sa-4.0",
    "cc-by-nc-4.0",
)

# Reading bands, by mean words per sentence. Short sentences are how early
# reading looks; long ones are how textbooks look.
BAND_WORDS_PER_SENTENCE: Tuple[Tuple[str, float], ...] = (
    ("preschool", 8.0),
    ("primary", 13.0),
    ("secondary", 19.0),
    ("university", 1e9),
)

MIN_SENTENCE_CHARS = 40
MAX_SENTENCE_CHARS = 400
MIN_DOCUMENT_CHARS = 2000


class CorpusError(Exception):
    """A document cannot enter the corpus, and the reason matters."""


@dataclass
class ReadingMeasures:
    words_per_sentence: float
    letters_per_word: float
    long_word_share: float
    band: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "words_per_sentence": round(self.words_per_sentence, 3),
            "letters_per_word": round(self.letters_per_word, 3),
            "long_word_share": round(self.long_word_share, 3),
            "band": self.band,
        }


@dataclass
class SourceRecord:
    path: Path
    title: str
    subject: str
    licence: str
    licence_url: str
    origin_url: str
    language: str = "en"
    level: str | None = None
    extra: Dict[str, Any] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.title.strip():
            raise CorpusError("a source needs a title")
        if self.subject not in SUBJECTS:
            raise CorpusError(f"unknown subject: {self.subject}")
        if self.level is not None and self.level not in LEVELS:
            raise CorpusError(f"unknown level: {self.level}")
        if self.licence not in ALLOWED_LICENCES:
            raise CorpusError(
                f"licence not allowed: {self.licence!r}; allowed: {', '.join(ALLOWED_LICENCES)}"
            )
        if not self.origin_url.strip():
            raise CorpusError("a source needs the address it came from")


def decode_text_file(path: Path) -> str:
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1252"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def extract_epub_text(path: Path) -> str:
    parts: List[str] = []
    with zipfile.ZipFile(path) as archive:
        for name in sorted(archive.namelist()):
            if not name.lower().endswith((".xhtml", ".html", ".htm")):
                continue
            markup = archive.read(name).decode("utf-8", errors="replace")
            markup = re.sub(r"(?is)<(script|style).*?</\1>", " ", markup)
            text = re.sub(r"(?s)<[^>]+>", " ", markup)
            parts.append(re.sub(r"[ \t]+", " ", text))
    return "\n".join(parts)


def extract_text(path: Path) -> Tuple[str, str]:
    """Return (text, backend). PDFs go through the same extractor the rest of
    Niblit uses, so a PDF reads the same way here as it does in a chat."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        from modules.governed_document_cognition import extract_pdf_text

        document = extract_pdf_text(path)
        if document.error:
            raise CorpusError(f"pdf extraction failed: {document.error}")
        if document.needs_ocr:
            raise CorpusError("pdf has too little text and needs OCR before it can be used")
        return document.text, document.backend
    if suffix == ".epub":
        return extract_epub_text(path), "epub"
    if suffix in (".txt", ".md"):
        return decode_text_file(path), "text"
    raise CorpusError(f"unsupported document type: {suffix}")


def measure_reading(text: str) -> ReadingMeasures:
    sentences = [part for part in re.split(r"(?<=[.!?])\s+", text) if part.strip()]
    words = re.findall(r"[A-Za-z']+", text)
    if not sentences or not words:
        raise CorpusError("document has no readable sentences")
    words_per_sentence = len(words) / len(sentences)
    lengths = [len(word) for word in words]
    letters_per_word = sum(lengths) / len(lengths)
    long_word_share = sum(1 for length in lengths if length >= 7) / len(lengths)
    band = LEVELS[-1]
    for name, ceiling in BAND_WORDS_PER_SENTENCE:
        if words_per_sentence < ceiling:
            band = name
            break
    return ReadingMeasures(
        words_per_sentence=words_per_sentence,
        letters_per_word=letters_per_word,
        long_word_share=long_word_share,
        band=band,
    )


def split_sentences(text: str) -> List[str]:
    kept: List[str] = []
    for raw in re.split(r"(?<=[.!?])\s+", text.replace("\n", " ")):
        sentence = re.sub(r"\s+", " ", raw).strip()
        if not (MIN_SENTENCE_CHARS <= len(sentence) <= MAX_SENTENCE_CHARS):
            continue
        letters = sum(1 for char in sentence if char.isalpha())
        if letters / max(1, len(sentence)) < 0.6:
            continue
        if sentence.count(" ") < 6:
            continue
        kept.append(sentence)
    return kept


SOURCE_FIELDS = (
    "path",
    "title",
    "subject",
    "licence",
    "licence_url",
    "origin_url",
    "language",
    "level",
)


def _to_record(item: Dict[str, Any]) -> SourceRecord:
    """Keep every field a caller sends. Unknown fields go into extra rather than
    being silently dropped or crashing the build."""
    data = dict(item)
    extra = dict(data.get("extra") or {})
    for key in list(data):
        if key not in SOURCE_FIELDS and key != "extra":
            extra[key] = data.pop(key)
    return SourceRecord(**data, extra=extra)


def build(sources: Iterable[SourceRecord | Dict[str, Any]], out_dir: Path) -> Dict[str, Any]:
    out_dir = Path(out_dir)
    records: List[SourceRecord] = []
    for item in sources:
        record = item if isinstance(item, SourceRecord) else _to_record(item)
        record.validate()
        records.append(record)

    buckets: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    documents: List[Dict[str, Any]] = []
    excluded: List[Dict[str, str]] = []

    for record in records:
        path = Path(record.path)
        if not path.exists():
            excluded.append({"path": str(path), "reason": "file_missing"})
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        try:
            text, backend = extract_text(path)
        except CorpusError as error:
            excluded.append({"path": str(path), "reason": str(error)})
            continue
        if len(text.strip()) < MIN_DOCUMENT_CHARS:
            excluded.append({"path": str(path), "reason": "document_too_short"})
            continue
        try:
            measures = measure_reading(text)
        except CorpusError as error:
            excluded.append({"path": str(path), "reason": str(error)})
            continue
        sentences = split_sentences(text)
        if not sentences:
            excluded.append({"path": str(path), "reason": "no_usable_sentences"})
            continue

        level = record.level or measures.band
        for index, sentence in enumerate(sentences):
            key = (level, record.subject)
            buckets.setdefault(key, []).append(
                {
                    "id": "corpus-" + hashlib.sha256(
                        f"{digest}:{index}".encode("utf-8")
                    ).hexdigest()[:16],
                    "text": sentence,
                    "level": level,
                    "subject": record.subject,
                    "language": record.language,
                    "licence": record.licence,
                    "source": str(path).replace("\\", "/"),
                    "source_sha256": digest,
                    "origin_url": record.origin_url,
                    "title": record.title,
                }
            )
        documents.append(
            {
                "title": record.title,
                "path": str(path).replace("\\", "/"),
                "sha256": digest,
                "licence": record.licence,
                "licence_url": record.licence_url,
                "origin_url": record.origin_url,
                "subject": record.subject,
                "level_stated": record.level,
                "level_measured": measures.band,
                "reading": measures.to_dict(),
                "sentences_kept": len(sentences),
                "chars": len(text),
                "backend": backend,
                "level_agrees": None if record.level is None else record.level == measures.band,
            }
        )

    out_dir.mkdir(parents=True, exist_ok=True)
    files: List[Dict[str, Any]] = []
    for (level, subject), rows in sorted(buckets.items()):
        target = out_dir / f"{level}__{subject}.jsonl"
        payload = "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows)
        target.write_text(payload, encoding="utf-8")
        files.append(
            {
                "path": str(target).replace("\\", "/"),
                "level": level,
                "subject": subject,
                "examples": len(rows),
                "sha256": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            }
        )

    manifest = {
        "contract": "niblit.corpus.graded/1",
        "levels": list(LEVELS),
        "subjects": list(SUBJECTS),
        "documents": documents,
        "files": files,
        "excluded": excluded,
        "totals": {
            "documents": len(documents),
            "examples": sum(entry["examples"] for entry in files),
            "excluded": len(excluded),
        },
        "reading_measure": (
            "counts of words, sentence length and word length; a shelf marker, "
            "not a validated readability score and not a measure of understanding"
        ),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def build_from_file(sources_path: Path, out_dir: Path) -> Dict[str, Any]:
    payload = json.loads(Path(sources_path).read_text(encoding="utf-8"))
    if not isinstance(payload, list):
        raise CorpusError("the sources file must hold a list of sources")
    return build(payload, out_dir)
