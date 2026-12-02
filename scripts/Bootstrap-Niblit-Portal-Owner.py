"""Create the initial Niblit Portal admin without persisting its password.

The password is requested interactively with echo disabled. It is never written
to a credential file, command line, or environment variable. ServerManager
stores only its password hash in the portal database.
"""
from __future__ import annotations

from getpass import getpass
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from modules.server_manager import ServerManager  # noqa: E402

LEGACY_CREDENTIAL_FILE = Path(
    r"D:\NiblitAIOS\config\client-portal\owner-initial-credentials.txt"
)
PORTAL_URL = "http://127.0.0.1:8768/admin"
USERNAME = "niblit_owner"
MIN_PASSWORD_LENGTH = 20


def main() -> int:
    # Never read or overwrite the legacy plaintext file. Its presence requires
    # an operator-led password rotation and secure deletion first.
    if LEGACY_CREDENTIAL_FILE.exists():
        raise SystemExit(
            "SECURITY_WARNING: a legacy plaintext initial-credential file exists at "
            f"{LEGACY_CREDENTIAL_FILE}. This script did not read or modify it. "
            "Rotate the portal owner password, then securely delete that file "
            "before attempting a new bootstrap."
        )

    manager = ServerManager(ROOT / "runtime" / "client-portal" / "session.sqlite3")
    with manager.db() as db:
        exists = db.execute(
            "SELECT name FROM users WHERE role='admin' AND active=1 LIMIT 1"
        ).fetchone()
    if exists:
        print("EXISTING_ADMIN_PRESERVED; no credentials regenerated")
        return 0

    if not sys.stdin.isatty():
        raise SystemExit(
            "Interactive terminal required; passwords are never accepted via "
            "command-line arguments or environment variables."
        )

    password = getpass("Create portal owner password (minimum 20 characters): ")
    confirmation = getpass("Confirm portal owner password: ")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise SystemExit(f"Password must be at least {MIN_PASSWORD_LENGTH} characters.")
    if password != confirmation:
        raise SystemExit("Password confirmation does not match; no admin was created.")

    manager.add_user(USERNAME, password, "admin")
    del password, confirmation

    print("ADMIN_CREATED; password was entered interactively and was not written to disk.")
    print(f"Portal: {PORTAL_URL}")
    print(f"Username: {USERNAME}")
    print("Store the password in your password manager and change it after first sign-in.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
