"""Tests for turning a document into learning evidence."""

from __future__ import annotations

from pathlib import Path

import pytest

from modules.ale_document_evidence import ingest, passages

BODY = (
    "A vector space is a set of objects that can be added together and scaled by numbers. "
    "The first modern definition of a vector space was given by Peano in eighteen eighty eight. "
    "A basis is a set of vectors that spans the space and has no redundant member. "
    "Every vector in the space is a unique combination of the basis vectors. "
    "Dimension is the number of vectors in a basis, and it does not depend on the basis chosen. "
)

REFERENCES = (
    "(1990), An Introduction to Linear Algebra, Dover Publications, ISBN 978-0-486-66434-7. "
    "(2013), Linear Algebra Done Right, Springer, ISBN 978-3-319-11080-6. "
)


def _doc(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "doc.txt"
    path.write_text(text, encoding="utf-8")
    return path


def test_passages_keep_a_citation_and_the_file_digest(tmp_path: Path):
    path = _doc(tmp_path, BODY * 4)
    items = passages(path, topic="vector space basis", limit=3)
    assert items
    assert items[0]["citation"].startswith("file://")
    assert "#chunk=" in items[0]["citation"]
    assert len(items[0]["document_sha256"]) == 64
    assert items[0]["verification"] == "unverified"


def test_topic_words_decide_which_passage_comes_first(tmp_path: Path):
    text = (
        "Cooking rice needs water and heat for a long time on a small fire. "
        "A basis is a set of vectors that spans the space with no redundant member at all. "
    ) * 3
    path = _doc(tmp_path, text)
    items = passages(path, topic="basis vectors", limit=1)
    assert "basis" in items[0]["content"]


def test_reference_lists_are_left_out(tmp_path: Path):
    path = _doc(tmp_path, (BODY + REFERENCES) * 3)
    items = passages(path, limit=5)
    assert items
    assert all("ISBN" not in item["content"] for item in items)


def test_the_same_file_and_topic_give_the_same_passages(tmp_path: Path):
    path = _doc(tmp_path, BODY * 4)
    first = passages(path, topic="basis", limit=3)
    second = passages(path, topic="basis", limit=3)
    assert [item["content"] for item in first] == [item["content"] for item in second]


def test_a_missing_document_raises(tmp_path: Path):
    with pytest.raises(FileNotFoundError):
        passages(tmp_path / "gone.pdf")


def test_unsupported_type_raises(tmp_path: Path):
    path = tmp_path / "doc.docx"
    path.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        passages(path)


def test_ingest_reports_a_gateway_that_cannot_store(tmp_path: Path):
    path = _doc(tmp_path, BODY * 4)
    items = passages(path, limit=1)
    result = ingest(object(), items)
    assert result["stored"] is False
    assert result["reason"] == "gateway_has_no_ingest"


def test_ingest_passes_segments_with_their_citations(tmp_path: Path):
    path = _doc(tmp_path, BODY * 4)
    items = passages(path, limit=2)

    class Gateway:
        def __init__(self) -> None:
            self.segments = None

        def ingest(self, segments):
            self.segments = segments
            return {"ok": True}

    gateway = Gateway()
    result = ingest(gateway, items)
    assert result["stored"] is True
    assert len(gateway.segments) == 2
    assert gateway.segments[0][1].startswith("file://")


def test_ingest_reports_a_failing_gateway(tmp_path: Path):
    path = _doc(tmp_path, BODY * 4)
    items = passages(path, limit=1)

    class Broken:
        def ingest(self, segments):
            raise RuntimeError("memory down")

    result = ingest(Broken(), items)
    assert result["stored"] is False
    assert result["reason"].startswith("ingest_failed:")
