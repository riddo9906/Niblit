from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "Bootstrap-Niblit-Portal-Owner.py"


def load_bootstrap(monkeypatch, tmp_path: Path):
    spec = importlib.util.spec_from_file_location("niblit_portal_owner_bootstrap", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "ROOT", tmp_path)
    monkeypatch.setattr(module, "LEGACY_CREDENTIAL_FILE", tmp_path / "legacy-owner-credentials.txt")
    monkeypatch.setattr(module.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    return module


def test_bootstrap_hashes_password_and_never_writes_plaintext(monkeypatch, tmp_path):
    module = load_bootstrap(monkeypatch, tmp_path)
    password = "Correct-Horse-Battery-Staple-2026!"
    answers = iter((password, password))
    monkeypatch.setattr(module, "getpass", lambda _prompt: next(answers))

    assert module.main() == 0

    db_path = tmp_path / "runtime" / "client-portal" / "session.sqlite3"
    with sqlite3.connect(db_path) as db:
        row = db.execute("SELECT salt, hash FROM users WHERE name=?", (module.USERNAME,)).fetchone()
    assert row is not None
    assert row[1] != password
    assert password.encode() not in db_path.read_bytes()
    assert not module.LEGACY_CREDENTIAL_FILE.exists()


def test_legacy_plaintext_file_blocks_bootstrap_without_reading_it(monkeypatch, tmp_path):
    module = load_bootstrap(monkeypatch, tmp_path)
    module.LEGACY_CREDENTIAL_FILE.write_bytes(b"do-not-read-this-legacy-secret")
    monkeypatch.setattr(module, "getpass", lambda _prompt: (_ for _ in ()).throw(AssertionError("prompt must not run")))

    try:
        module.main()
    except SystemExit as exc:
        assert "SECURITY_WARNING" in str(exc)
    else:
        raise AssertionError("legacy plaintext credential file must fail closed")
    assert not (tmp_path / "runtime" / "client-portal" / "session.sqlite3").exists()


def test_password_confirmation_mismatch_creates_no_admin(monkeypatch, tmp_path):
    module = load_bootstrap(monkeypatch, tmp_path)
    answers = iter(("Correct-Horse-Battery-Staple-2026!", "different-password-value"))
    monkeypatch.setattr(module, "getpass", lambda _prompt: next(answers))

    try:
        module.main()
    except SystemExit as exc:
        assert "does not match" in str(exc)
    else:
        raise AssertionError("mismatched passwords must fail closed")

    db_path = tmp_path / "runtime" / "client-portal" / "session.sqlite3"
    if db_path.exists():
        with sqlite3.connect(db_path) as db:
            count = db.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        assert count == 0
