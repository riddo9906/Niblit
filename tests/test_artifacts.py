from __future__ import annotations

import io
import os
import shutil
import uuid
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.artifacts import store as artifact_store
from modules.artifacts.cv import CVError, cv_blocks, normalize_cv
from modules.artifacts.pdf_writer import render_pdf
from modules.artifacts.worker import extract_cv, handle, is_artifact_request

ARTIFACT_ROOT = Path(r"D:\NiblitAIOS\tmp")


@pytest.fixture()
def store(monkeypatch):
    root = ARTIFACT_ROOT / f"artifacts-{uuid.uuid4().hex}"
    monkeypatch.setenv("NIBLIT_ARTIFACT_ROOT", str(root))
    monkeypatch.setattr(artifact_store, "_store", None, raising=False)
    try:
        yield artifact_store.get_store()
        artifact_store._store = None
    finally:
        shutil.rmtree(root, ignore_errors=True)


def sample_cv() -> dict:
    return {
        "name": "Riyaad Example",
        "headline": "Platform engineer",
        "contact": {
            "email": "riyaad@example.com",
            "phone": "+27 82 000 0000",
            "location": "Cape Town",
            "links": ["https://example.com"],
        },
        "summary": "Ten years building governed runtimes and trading systems.",
        "experience": [
            {
                "title": "Engineer",
                "organisation": "Niblit",
                "period": "2020-2026",
                "bullets": ["Built the governed execution gate.", "Cut release time in half."],
            }
        ],
        "education": [
            {"qualification": "BSc Computer Science", "organisation": "University", "period": "2012-2015"}
        ],
        "skills": ["Python", "Rust", "TypeScript"],
    }


def _client(monkeypatch, root: Path) -> TestClient:
    monkeypatch.setenv("NIBLIT_ARTIFACT_ROOT", str(root))
    from modules.artifacts.api import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def test_pdf_is_parseable_and_contains_the_name():
    from pypdf import PdfReader

    data = render_pdf(cv_blocks(normalize_cv(sample_cv())))
    assert data.startswith(b"%PDF-")
    reader = PdfReader(io.BytesIO(data))
    assert len(reader.pages) >= 1
    text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "Riyaad Example" in text
    assert "Built the governed execution gate." in text


def test_store_rejects_a_non_pdf(store):
    with pytest.raises(artifact_store.ArtifactError):
        store.create(data=b"not a pdf", filename="x.pdf", owner="desktop-local")


def test_store_expiry_and_ownership(store):
    data = render_pdf(cv_blocks(normalize_cv(sample_cv())))
    entry = store.create(data=data, filename="cv.pdf", owner="desktop-local", ttl_seconds=60)
    assert store.metadata(entry["artifact_id"], owner="desktop-local")["size"] == len(data)
    with pytest.raises(artifact_store.ArtifactError) as exc:
        store.metadata(entry["artifact_id"], owner="someone-else")
    assert exc.value.code == "artifact_not_owned"
    expired_entry = dict(entry)
    expired_entry["expires_at"] = 1.0
    store._write_index({"schema": "niblit.artifacts/1", "entries": {entry["artifact_id"]: expired_entry}})
    with pytest.raises(artifact_store.ArtifactError) as after:
        store.open_for_download(entry["artifact_id"])
    assert after.value.code == "artifact_expired"


def test_store_refuses_a_path_escape(store):
    entry = store.create(
        data=render_pdf(cv_blocks(normalize_cv(sample_cv()))),
        filename="cv.pdf",
        owner="desktop-local",
    )
    tampered = dict(entry)
    tampered["stored_name"] = "..\\..\\Windows\\System32\\drivers\\etc\\hosts"
    store._write_index({"schema": "niblit.artifacts/1", "entries": {entry["artifact_id"]: tampered}})
    with pytest.raises(artifact_store.ArtifactError) as exc:
        store.open_for_download(entry["artifact_id"])
    assert exc.value.code in {"artifact_file_missing", "artifact_size_mismatch", "artifact_expired"}


def test_invalid_artifact_id_is_refused(store):
    with pytest.raises(artifact_store.ArtifactError):
        store.metadata("../../etc/passwd", owner="desktop-local")


def test_cv_validation_rejects_a_bad_email():
    payload = sample_cv()
    payload["contact"]["email"] = "not-an-email"
    with pytest.raises(CVError):
        normalize_cv(payload)


def test_intent_detection_is_narrow():
    assert is_artifact_request("Please make me a PDF based on my CV: Name: Riyaad")
    assert not is_artifact_request("What is my CV score?")
    assert not is_artifact_request("make pdf")


def test_extract_and_render_from_a_chat_message(store):
    text = """Please make me a PDF based on my CV.

Name: Riyaad Example
Email: riyaad@example.com
Phone: +27 82 000 0000
Location: Cape Town
Headline: Platform engineer

Summary
Ten years building governed runtimes.

Experience
Engineer at Niblit (2020-2026)
- Built the governed execution gate.

Education
BSc Computer Science at University (2012-2015)

Skills
Python, Rust, TypeScript
"""
    assert is_artifact_request(text)
    result = handle(text, owner="desktop-local")
    assert result is not None
    artifact = result["artifact"]
    assert artifact["download_path"].startswith("/api/artifacts/")
    assert isinstance(artifact["expires_at"], float)
    path, entry = store.open_for_download(artifact["artifact_id"])
    assert path.is_file() and path.read_bytes().startswith(b"%PDF-")


def test_worker_declines_a_message_without_structure():
    assert handle("Please make me a PDF about quantum computing", owner="desktop-local") is None


def test_create_and_download_contract(monkeypatch):
    root = ARTIFACT_ROOT / f"artifacts-api-{uuid.uuid4().hex}"
    client = _client(monkeypatch, root)
    try:
        created = client.post("/api/artifacts/cv", json={"cv": sample_cv()})
        assert created.status_code == 200, created.text
        artifact = created.json()["artifact"]
        artifact_id = artifact["artifact_id"]

        grant = client.post(f"/api/artifacts/{artifact_id}/download-grant")
        assert grant.status_code == 200
        cookie_header = grant.headers.get("set-cookie", "")
        assert "HttpOnly" in cookie_header
        assert "Path=/api/artifacts/" in cookie_header

        download = client.get(f"/api/artifacts/{artifact_id}/download")
        assert download.status_code == 200
        assert download.headers["content-type"].startswith("application/pdf")
        assert download.headers["content-disposition"].lower().startswith("attachment")
        assert download.headers["x-content-type-options"] == "nosniff"
        assert download.headers["cache-control"] == "private, no-store"
        assert download.content.startswith(b"%PDF-")

        # The grant is single use.
        assert client.get(f"/api/artifacts/{artifact_id}/download").status_code == 200

        assert client.get("/api/artifacts/not-an-id/download").status_code == 404
        assert client.get("/api/artifacts/" + "0" * 32 + "/download").status_code == 404
    finally:
        shutil.rmtree(root, ignore_errors=True)


def test_metadata_is_owner_scoped(monkeypatch):
    root = ARTIFACT_ROOT / f"artifacts-owner-{uuid.uuid4().hex}"
    client = _client(monkeypatch, root)
    try:
        artifact = client.post("/api/artifacts/cv", json={"cv": sample_cv()}).json()["artifact"]
        foreign = TestClient(client.app, headers={"x-niblit-desktop-instance": "a" * 32})
        response = foreign.get(f"/api/artifacts/{artifact['artifact_id']}")
        assert response.status_code == 403
        assert response.json()["detail"]["code"] == "artifact_not_owned"
    finally:
        shutil.rmtree(root, ignore_errors=True)
