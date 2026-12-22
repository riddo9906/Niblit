"""Saved-password vault backed by the Windows OS secure store (DPAPI).

What is stored and where
------------------------
* Metadata (site origin, username, timestamps) and the encrypted password blob
  live in ``<NIBLIT_DATA_DIR>/browser/vault.sqlite3``.
* The password is encrypted with Windows DPAPI (CurrentUser scope) via
  ``CryptProtectData`` before it is written. Plaintext never touches disk.
* Listing entries never decrypts or returns a password.
* A password is decrypted only for an explicit fill request: Core issues a
  short-lived one-time fill ticket for one entry, and consumes it once.

On non-Windows systems the default protector reports the OS store as
unavailable instead of falling back to plaintext.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import secrets
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Protocol

from modules.data_paths import data_directory

FILL_TICKET_TTL_SECONDS = 120


class VaultError(Exception):
    def __init__(self, code: str, detail: str, *, status: int = 422) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status


class Protector(Protocol):
    name: str

    def protect(self, plaintext: bytes) -> bytes: ...

    def unprotect(self, ciphertext: bytes) -> bytes: ...


class DpapiProtector:
    """Windows DPAPI, CurrentUser scope. No plaintext fallback."""

    name = "windows-dpapi-currentuser"

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _call(self, data: bytes, *, protect: bool) -> bytes:
        if not hasattr(ctypes, "windll") or not hasattr(ctypes.windll, "crypt32"):
            raise VaultError("os_store_unavailable", "Windows DPAPI is not available on this platform")
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        buffer = ctypes.create_string_buffer(data, len(data))
        blob_in = self._Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
        blob_out = self._Blob()
        flags = 0x01  # CRYPTPROTECT_UI_FORBIDDEN
        if protect:
            ok = crypt32.CryptProtectData(ctypes.byref(blob_in), None, None, None, None, flags, ctypes.byref(blob_out))
        else:
            ok = crypt32.CryptUnprotectData(ctypes.byref(blob_in), None, None, None, None, flags, ctypes.byref(blob_out))
        if not ok:
            raise VaultError("os_store_failed", "Windows DPAPI operation failed")
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)

    def protect(self, plaintext: bytes) -> bytes:
        return self._call(plaintext, protect=True)

    def unprotect(self, ciphertext: bytes) -> bytes:
        return self._call(ciphertext, protect=False)


def origin_of(site_url: str) -> str:
    text = str(site_url or "").strip()
    parts = urllib.parse.urlsplit(text)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise VaultError("invalid_origin", "site_url must be an http(s) URL")
    host = parts.hostname.lower()
    netloc = host if not parts.port else f"{host}:{parts.port}"
    return f"{parts.scheme.lower()}://{netloc}"


class BrowserVault:
    def __init__(self, path: Path | None = None, protector: Protector | None = None) -> None:
        self.path = Path(path) if path else data_directory() / "browser" / "vault.sqlite3"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.protector: Protector = protector or DpapiProtector()
        self._lock = threading.RLock()
        self._tickets: dict[str, dict[str, Any]] = {}
        with self._connect() as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS browser_vault ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "origin TEXT NOT NULL, username TEXT NOT NULL,"
                "password_cipher BLOB NOT NULL, protector TEXT NOT NULL,"
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL,"
                "UNIQUE(origin, username))"
            )

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _now() -> str:
        from datetime import datetime, timezone
        return datetime.now(tz=timezone.utc).isoformat().replace("+00:00", "Z")

    def list_entries(self) -> list[dict[str, Any]]:
        with self._lock:
            db = self._connect()
            try:
                rows = db.execute(
                    "SELECT id, origin, username, protector, created_at, updated_at "
                    "FROM browser_vault ORDER BY updated_at DESC"
                ).fetchall()
            finally:
                db.close()
        return [{**dict(row), "password_set": True} for row in rows]

    def save(self, *, site_url: str, username: str, password: str) -> dict[str, Any]:
        origin = origin_of(site_url)
        user = str(username or "").strip()[:200]
        if not user:
            raise VaultError("username_required", "a username is required")
        if not isinstance(password, str) or not password or len(password) > 1024:
            raise VaultError("password_required", "a password is required")
        protected = self.protector.protect(password.encode("utf-8"))
        now = self._now()
        with self._lock:
            db = self._connect()
            try:
                existing = db.execute(
                    "SELECT id, created_at FROM browser_vault WHERE origin=? AND username=?",
                    (origin, user),
                ).fetchone()
                if existing:
                    db.execute(
                        "UPDATE browser_vault SET password_cipher=?, protector=?, updated_at=? WHERE id=?",
                        (sqlite3.Binary(protected), self.protector.name, now, existing["id"]),
                    )
                    entry_id, created = existing["id"], existing["created_at"]
                else:
                    cursor = db.execute(
                        "INSERT INTO browser_vault(origin, username, password_cipher, protector, created_at, updated_at) "
                        "VALUES(?,?,?,?,?,?)",
                        (origin, user, sqlite3.Binary(protected), self.protector.name, now, now),
                    )
                    entry_id, created = cursor.lastrowid, now
                db.commit()
            finally:
                db.close()
        return {"id": entry_id, "origin": origin, "username": user, "protector": self.protector.name,
                "created_at": created, "updated_at": now, "password_set": True}

    def delete(self, entry_id: int) -> bool:
        with self._lock:
            db = self._connect()
            try:
                cursor = db.execute("DELETE FROM browser_vault WHERE id=?", (int(entry_id),))
                db.commit()
                return cursor.rowcount > 0
            finally:
                db.close()

    def issue_fill_ticket(self, entry_id: int, *, origin_url: str = "") -> dict[str, Any]:
        now = time.time()
        with self._lock:
            db = self._connect()
            try:
                row = db.execute(
                    "SELECT id, origin, username, password_cipher FROM browser_vault WHERE id=?",
                    (int(entry_id),),
                ).fetchone()
            finally:
                db.close()
            if row is None:
                raise VaultError("vault_entry_not_found", "no saved login with that id", status=404)
            if origin_url:
                current = origin_of(origin_url)
                if current != row["origin"]:
                    raise VaultError("origin_mismatch", "the saved login does not match the active site")
            for key in [key for key, item in self._tickets.items() if item["expires_at"] <= now]:
                self._tickets.pop(key, None)
            ticket = "niblit-fill-" + secrets.token_urlsafe(24)
            self._tickets[ticket] = {
                "entry_id": row["id"],
                "origin": row["origin"],
                "username": row["username"],
                "password_cipher": bytes(row["password_cipher"]),
                "expires_at": now + FILL_TICKET_TTL_SECONDS,
            }
        return {"ticket": ticket, "origin": row["origin"], "username": row["username"],
                "expires_in": FILL_TICKET_TTL_SECONDS, "single_use": True}

    def consume_fill_ticket(self, ticket: str) -> dict[str, Any]:
        supplied = str(ticket or "").strip()
        with self._lock:
            item = self._tickets.pop(supplied, None)
        if item is None:
            raise VaultError("fill_ticket_unavailable", "the fill ticket is unknown or already used", status=404)
        if item["expires_at"] <= time.time():
            raise VaultError("fill_ticket_expired", "the fill ticket has expired", status=410)
        try:
            password = self.protector.unprotect(item["password_cipher"]).decode("utf-8")
        except VaultError:
            raise
        except Exception as exc:
            raise VaultError("os_store_failed", type(exc).__name__) from exc
        return {"origin": item["origin"], "username": item["username"], "password": password}


def get_browser_vault() -> BrowserVault:
    from modules.browser.history import _cached
    return _cached("vault", BrowserVault)


def fingerprint(text: str) -> str:
    """Non-reversible label helper; never use for secrets."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]
