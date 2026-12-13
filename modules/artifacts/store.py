"""Artifact files and their metadata index.

Files live under one managed root. The index is a single JSON document written
atomically, so a crash never leaves a half-written registry. An artifact is
addressable only by its own 32-hex id, and a download resolves the stored path
and re-checks that it stays inside the root.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

ARTIFACT_ID = re.compile(r"^[0-9a-f]{32}$")
DEFAULT_ROOT = Path(r"D:\NiblitAIOS\artifacts")
DEFAULT_TTL_SECONDS = 24 * 60 * 60
MAX_ARTIFACT_BYTES = 25 * 1024 * 1024
INDEX_NAME = "index.json"


class ArtifactError(Exception):
    """A stable artifact failure code with an HTTP status."""

    def __init__(self, code: str, status: int = 400, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail


def artifact_root() -> Path:
    raw = (os.getenv("NIBLIT_ARTIFACT_ROOT") or "").strip()
    return Path(raw) if raw else DEFAULT_ROOT


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "", str(name or "")).strip(" .")
    if not cleaned:
        cleaned = "artifact.pdf"
    if not cleaned.lower().endswith(".pdf"):
        cleaned += ".pdf"
    return cleaned[:120]


class ArtifactStore:
    def __init__(self, root: Path | None = None) -> None:
        self.root = (root or artifact_root())
        self._lock = threading.RLock()

    # ---- index -----------------------------------------------------------
    @property
    def index_path(self) -> Path:
        return self.root / INDEX_NAME

    def _read_index(self) -> dict[str, Any]:
        try:
            raw = self.index_path.read_bytes()
        except OSError:
            return {"schema": "niblit.artifacts/1", "entries": {}}
        if len(raw) > 4 * 1024 * 1024:
            return {"schema": "niblit.artifacts/1", "entries": {}}
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return {"schema": "niblit.artifacts/1", "entries": {}}
        if not isinstance(payload, dict) or not isinstance(payload.get("entries"), dict):
            return {"schema": "niblit.artifacts/1", "entries": {}}
        return payload

    def _write_index(self, payload: dict[str, Any]) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(self.root),
            prefix=".index-",
            suffix=".tmp",
            delete=False,
        )
        try:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
            handle.close()
            os.replace(handle.name, self.index_path)
        except Exception:
            try:
                os.unlink(handle.name)
            except OSError:
                pass
            raise

    # ---- lifecycle -------------------------------------------------------
    def purge_expired(self, *, now: float | None = None) -> int:
        clock = time.time() if now is None else float(now)
        with self._lock:
            payload = self._read_index()
            entries = payload["entries"]
            expired = [
                key
                for key, entry in entries.items()
                if not isinstance(entry, dict) or float(entry.get("expires_at") or 0) <= clock
            ]
            for key in expired:
                entry = entries.pop(key, {})
                path = self._resolve(entry.get("stored_name")) if isinstance(entry, dict) else None
                if path is not None:
                    try:
                        path.unlink()
                    except OSError:
                        pass
            if expired:
                self._write_index(payload)
            return len(expired)

    def _resolve(self, stored_name: Any) -> Path | None:
        if not isinstance(stored_name, str) or not stored_name:
            return None
        candidate = (self.root / stored_name).resolve()
        root = self.root.resolve()
        if root != candidate and root not in candidate.parents:
            return None
        return candidate

    def create(
        self,
        *,
        data: bytes,
        filename: str,
        owner: str,
        content_type: str = "application/pdf",
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
    ) -> dict[str, Any]:
        if not isinstance(data, bytes) or not data:
            raise ArtifactError("artifact_empty", 400)
        if len(data) > MAX_ARTIFACT_BYTES:
            raise ArtifactError("artifact_too_large", 413)
        if not data.startswith(b"%PDF-"):
            raise ArtifactError("artifact_not_pdf", 400)
        owner = str(owner or "").strip()[:120]
        if not owner:
            raise ArtifactError("artifact_owner_required", 400)

        artifact_id = uuid.uuid4().hex
        stored_name = f"{artifact_id}.pdf"
        digest = hashlib.sha256(data).hexdigest()
        now = time.time()

        with self._lock:
            self.root.mkdir(parents=True, exist_ok=True)
            target = self.root / stored_name
            target.write_bytes(data)
            payload = self._read_index()
            payload["entries"][artifact_id] = {
                "artifact_id": artifact_id,
                "filename": _safe_filename(filename),
                "stored_name": stored_name,
                "content_type": content_type,
                "size": len(data),
                "sha256": digest,
                "created_at": now,
                "expires_at": now + max(60, int(ttl_seconds)),
                "owner_principal": owner,
            }
            self._write_index(payload)
            return dict(payload["entries"][artifact_id])

    def metadata(self, artifact_id: str, *, owner: str) -> dict[str, Any]:
        entry = self._entry(artifact_id)
        if str(entry.get("owner_principal")) != str(owner):
            raise ArtifactError("artifact_not_owned", 403)
        return dict(entry)

    def _entry(self, artifact_id: str) -> dict[str, Any]:
        if not ARTIFACT_ID.fullmatch(str(artifact_id or "")):
            raise ArtifactError("artifact_id_invalid", 400)
        with self._lock:
            payload = self._read_index()
            entry = payload["entries"].get(artifact_id)
        if not isinstance(entry, dict):
            raise ArtifactError("artifact_unknown", 404)
        if float(entry.get("expires_at") or 0) <= time.time():
            raise ArtifactError("artifact_expired", 410)
        return entry

    def open_for_download(self, artifact_id: str) -> tuple[Path, dict[str, Any]]:
        entry = self._entry(artifact_id)
        path = self._resolve(entry.get("stored_name"))
        if path is None or not path.is_file():
            raise ArtifactError("artifact_file_missing", 404)
        if path.stat().st_size != int(entry.get("size") or -1):
            raise ArtifactError("artifact_size_mismatch", 409)
        return path, dict(entry)

    def owner_of(self, artifact_id: str) -> str:
        return str(self._entry(artifact_id).get("owner_principal") or "")


_store: ArtifactStore | None = None
_store_lock = threading.Lock()


def get_store() -> ArtifactStore:
    global _store
    with _store_lock:
        if _store is None:
            _store = ArtifactStore()
        return _store
