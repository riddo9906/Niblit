"""Tests for the graded corpus builder.

No network here. Every document is written by the test, so the tests say what
the builder does, not what a website happened to serve today.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from modules.knowledge_corpus import (
    CorpusError,
    SourceRecord,
    build,
    measure_reading,
    split_sentences,
)

SIMPLE = (
    "The dog is a small animal. It lives with people in a house. "
    "The dog can run fast and it can jump. People feed the dog every day. "
    "A dog needs water and food to stay well."
)

DENSE = (
    "The methodological framework presupposes an epistemological commitment to "
    "structural realism, which nonetheless remains contested within contemporary "
    "philosophy of science, particularly with respect to the underdetermination of "
    "theory by observation. Consequently, the inference is provisional."
)


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _source(path: Path, **overrides) -> dict:
    record = {
        "path": str(path),
        "title": "Test document",
        "subject": "science",
        "level": "primary",
        "licence": "cc-by-sa-4.0",
        "licence_url": "https://creativecommons.org/licenses/by-sa/4.0/",
        "origin_url": "https://example.org/test",
    }
    record.update(overrides)
    return record


def test_simple_text_measures_simpler_than_dense_text():
    simple = measure_reading(SIMPLE * 4)
    dense = measure_reading(DENSE * 4)
    assert simple.words_per_sentence < dense.words_per_sentence
    assert simple.letters_per_word < dense.letters_per_word


def test_band_follows_sentence_length():
    assert measure_reading(SIMPLE * 6).band in ("preschool", "primary")
    assert measure_reading(DENSE * 6).band in ("secondary", "university")


def test_sentences_are_filtered_for_use():
    text = (
        "Too short. "
        "This sentence is long enough to keep because it holds a full thought and real words. "
        "1234567890 1234567890 1234567890 1234567890 1234567890 1234567890. "
    )
    kept = split_sentences(text)
    assert len(kept) == 1
    assert kept[0].startswith("This sentence is long enough")


def test_a_document_without_a_title_is_refused():
    with pytest.raises(CorpusError):
        SourceRecord(
            path=Path("x.txt"),
            title="  ",
            subject="science",
            licence="cc-by-sa-4.0",
            licence_url="https://example.org",
            origin_url="https://example.org/doc",
        ).validate()


def test_a_document_without_an_allowed_licence_is_refused():
    with pytest.raises(CorpusError):
        SourceRecord(
            path=Path("x.txt"),
            title="Unknown licence",
            subject="science",
            licence="all-rights-reserved",
            licence_url="https://example.org",
            origin_url="https://example.org/doc",
        ).validate()


def test_build_writes_one_file_per_level_and_subject(tmp_path: Path):
    path = _write(tmp_path / "doc.txt", (SIMPLE + " ") * 40)
    manifest = build([_source(path)], tmp_path / "out")
    assert manifest["totals"]["documents"] == 1
    assert manifest["totals"]["examples"] > 0
    assert manifest["files"][0]["level"] == "primary"
    assert manifest["files"][0]["subject"] == "science"
    written = Path(manifest["files"][0]["path"])
    assert written.exists()
    first = json.loads(written.read_text(encoding="utf-8").splitlines()[0])
    assert first["licence"] == "cc-by-sa-4.0"
    assert first["origin_url"] == "https://example.org/test"
    assert len(first["source_sha256"]) == 64


def test_a_short_document_is_excluded_with_a_reason(tmp_path: Path):
    path = _write(tmp_path / "short.txt", SIMPLE)
    manifest = build([_source(path)], tmp_path / "out")
    assert manifest["totals"]["documents"] == 0
    assert manifest["excluded"][0]["reason"] == "document_too_short"


def test_a_missing_file_is_excluded_not_crashed(tmp_path: Path):
    manifest = build([_source(tmp_path / "gone.txt")], tmp_path / "out")
    assert manifest["excluded"][0]["reason"] == "file_missing"


def test_stated_level_is_kept_and_measured_band_is_recorded(tmp_path: Path):
    path = _write(tmp_path / "doc.txt", (DENSE + " ") * 20)
    manifest = build([_source(path, level="preschool")], tmp_path / "out")
    document = manifest["documents"][0]
    assert document["level_stated"] == "preschool"
    assert document["level_measured"] in ("secondary", "university")
    assert document["level_agrees"] is False


def test_unknown_fields_from_a_sources_file_do_not_crash_the_build(tmp_path: Path):
    path = _write(tmp_path / "doc.txt", (SIMPLE + " ") * 40)
    manifest = build([_source(path, bytes=1234, downloaded_by="test")], tmp_path / "out")
    assert manifest["totals"]["documents"] == 1


def test_a_bad_subject_is_refused(tmp_path: Path):
    path = _write(tmp_path / "doc.txt", (SIMPLE + " ") * 40)
    with pytest.raises(CorpusError):
        build([_source(path, subject="cooking")], tmp_path / "out")
