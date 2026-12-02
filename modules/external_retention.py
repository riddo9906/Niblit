"""R27: retention and pruning for the external surface's own stores.

The connector writes three kinds of state that only ever grow: the audit trail,
idempotency keys and the authorization server's tables. This module deletes what
has aged out, on a schedule, so the SQLite files stay bounded without a second
authority owning the data.

Retention (days, ``0`` keeps forever):

* ``external_audit`` — ``NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS`` (default 90);
* ``external_idempotency`` — ``NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS``
  (default 7). After the window a replay with that key is a new call;
* ``oauth_audit`` — ``NIBLIT_EXTERNAL_OAUTH_RETENTION_DAYS`` (default 90);
* dead OAuth tokens — ``NIBLIT_EXTERNAL_OAUTH_TOKEN_RETENTION_DAYS`` (default 7
  days after expiry or revocation);
* spent authorization codes and finished authorization requests — one day, fixed.

Registered OAuth clients are never pruned: they are operator-approved
configuration.

Deleting rows leaves free pages inside the file, so a prune that removed rows is
followed by :func:`vacuum`, which reclaims them. ``VACUUM`` takes an exclusive
lock, so it is guarded three ways: it only ever runs in the retention thread
(never on a request path), only when at least ``VACUUM_MIN_FREE_PAGES`` pages are
reclaimable (checked every pass, so a skipped vacuum retries tomorrow), and with
a short busy timeout — if a request holds the database, the vacuum is skipped
rather than waiting. ``NIBLIT_EXTERNAL_VACUUM=0`` disables it.

The schedule is ``NIBLIT_EXTERNAL_RETENTION_INTERVAL_HOURS`` (default 24) with a
short initial delay so pruning never sits in the startup path.
``NIBLIT_EXTERNAL_RETENTION=0`` disables the scheduler; :func:`prune_now` still
works, so an operator can run it by hand.
"""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger("Niblit.ExternalRetention")

CONTRACT = "niblit.external-retention/1"
DISABLE_ENV = "NIBLIT_EXTERNAL_RETENTION"
INTERVAL_ENV = "NIBLIT_EXTERNAL_RETENTION_INTERVAL_HOURS"
DEFAULT_INTERVAL_HOURS = 24.0
INITIAL_DELAY_SECONDS = 30.0

#: The retention policy itself: window in days (``0`` keeps rows forever).
#: The stores own their SQL; this module owns the numbers and the schedule.
AUDIT_ENV = "NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS"
IDEMPOTENCY_ENV = "NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS"
OAUTH_AUDIT_ENV = "NIBLIT_EXTERNAL_OAUTH_RETENTION_DAYS"
TOKEN_GRACE_ENV = "NIBLIT_EXTERNAL_OAUTH_TOKEN_RETENTION_DAYS"
DEFAULT_AUDIT_DAYS = 90
DEFAULT_IDEMPOTENCY_DAYS = 7
DEFAULT_OAUTH_AUDIT_DAYS = 90
DEFAULT_TOKEN_GRACE_DAYS = 7

#: Reclaiming space: only when it is worth a lock and never by waiting for one.
VACUUM_ENV = "NIBLIT_EXTERNAL_VACUUM"
VACUUM_MIN_FREE_PAGES = 64  # ~256 KiB at the default 4 KiB page size
VACUUM_BUSY_TIMEOUT_MS = 2000

_lock = threading.RLock()
_thread: threading.Thread | None = None
_state: dict[str, Any] = {"at": None, "counts": {}, "errors": {}, "vacuum": {}}


def enabled() -> bool:
    raw = (os.environ.get(DISABLE_ENV) or "1").strip().lower()
    return raw not in {"0", "false", "off", "no", "disabled"}


def vacuum_enabled() -> bool:
    raw = (os.environ.get(VACUUM_ENV) or "1").strip().lower()
    return raw not in {"0", "false", "off", "no", "disabled"}


def interval_hours() -> float:
    raw = (os.environ.get(INTERVAL_ENV) or "").strip()
    if not raw:
        return DEFAULT_INTERVAL_HOURS
    try:
        return max(0.01, float(raw))
    except ValueError:
        return DEFAULT_INTERVAL_HOURS


def retention_days(env_name: str, default: int) -> int:
    raw = (os.environ.get(env_name) or "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def windows() -> dict[str, int]:
    """Every configured retention window, in days."""
    return {
        "audit_days": retention_days(AUDIT_ENV, DEFAULT_AUDIT_DAYS),
        "idempotency_days": retention_days(IDEMPOTENCY_ENV, DEFAULT_IDEMPOTENCY_DAYS),
        "oauth_audit_days": retention_days(OAUTH_AUDIT_ENV, DEFAULT_OAUTH_AUDIT_DAYS),
        "token_grace_days": retention_days(TOKEN_GRACE_ENV, DEFAULT_TOKEN_GRACE_DAYS),
    }


def vacuum(path: Path, *, min_free_pages: int = VACUUM_MIN_FREE_PAGES,
           busy_timeout_ms: int = VACUUM_BUSY_TIMEOUT_MS) -> dict[str, Any]:
    """Reclaim free pages from one store file, or explain why not.

    Only ``VACUUM`` returns deleted pages to the filesystem. It needs an
    exclusive lock, so this never waits long for one: where a request holds the
    database the vacuum is skipped (``reason`` says so) and the next retention
    pass retries it.
    """
    information: dict[str, Any] = {
        "vacuumed": False, "before_bytes": 0, "after_bytes": 0,
        "reclaimed_bytes": 0, "free_pages": 0, "reason": "",
    }

    def skip(reason: str) -> dict[str, Any]:
        information["reason"] = reason
        information["after_bytes"] = information["before_bytes"]
        return information

    try:
        information["before_bytes"] = path.stat().st_size
    except OSError:
        return skip("missing")
    try:
        connection = sqlite3.connect(str(path), timeout=busy_timeout_ms / 1000)
        try:
            free_pages = int(connection.execute("PRAGMA freelist_count").fetchone()[0])
            information["free_pages"] = free_pages
            if free_pages < min_free_pages:
                return skip("below_threshold")
            connection.execute("VACUUM")
        finally:
            connection.close()
    except sqlite3.Error as exc:  # including database is locked
        return skip(f"skipped:{type(exc).__name__}")
    information["vacuumed"] = True
    information["reason"] = "vacuumed"
    information["after_bytes"] = path.stat().st_size
    information["reclaimed_bytes"] = max(0, information["before_bytes"]
                                         - information["after_bytes"])
    return information


def prune_now(*, now: float | None = None) -> dict[str, Any]:
    """Prune both stores once, then reclaim space where rows were removed.

    A failure in one store never blocks the other, and a failed vacuum never
    fails the pass.
    """
    started = time.perf_counter()
    moment = time.time() if now is None else now
    counts: dict[str, Any] = {}
    errors: dict[str, str] = {}
    stores: list[tuple[str, Path]] = []
    try:
        from modules.external_capability_facade import get_facade

        facade = get_facade()
        counts["facade"] = facade.prune(now=moment)
        stores.append(("facade", facade.database_path))
    except Exception as exc:  # a failed prune is logged, never raised at startup
        errors["facade"] = type(exc).__name__
    try:
        from modules import external_oauth

        counts["oauth"] = external_oauth.prune(now=moment)
        stores.append(("oauth", external_oauth.data_file()))
    except Exception as exc:
        errors["oauth"] = type(exc).__name__
    # Check both files every pass, not only after a delete: a vacuum skipped
    # because a request held the database must get another chance tomorrow.
    reclaimed = {name: vacuum(path) for name, path in stores if vacuum_enabled()}
    result = {"at": moment, "counts": counts, "errors": errors, "vacuum": reclaimed}
    with _lock:
        _state.update(result)
    try:
        from modules import external_metrics

        external_metrics.record_retention(result, time.perf_counter() - started)
    except Exception:  # metrics must never break the retention pass
        log.debug("retention metrics unavailable", exc_info=True)
    if errors:
        log.warning("External retention incomplete: %s", errors)
    return result


def state() -> dict[str, Any]:
    """Diagnostics for the health payload; never a claim that data is gone."""
    with _lock:
        return {
            "contract": CONTRACT,
            "enabled": enabled(),
            "interval_hours": interval_hours(),
            "windows": windows(),
            "running": bool(_thread and _thread.is_alive()),
            "last_run": _state["at"],
            "last_counts": dict(_state["counts"]),
            "last_errors": dict(_state["errors"]),
            "last_vacuum": dict(_state["vacuum"]),
        }


def start() -> bool:
    """Start the daemon schedule. Returns whether this call started it."""
    global _thread
    if "pytest" in sys.modules or not enabled():
        return False
    with _lock:
        if _thread is not None and _thread.is_alive():
            return False
        _thread = threading.Thread(target=_loop, name="niblit-external-retention",
                                   daemon=True)
        _thread.start()
    return True


def _loop() -> None:
    # Keep pruning out of the startup path: Core is busy warming the surface.
    time.sleep(INITIAL_DELAY_SECONDS)
    while True:
        try:
            info = prune_now()
            log.info("External retention pruned %s", info.get("counts"))
        except Exception as exc:  # the thread must survive a bad run
            log.warning("External retention run failed: %s", type(exc).__name__)
        time.sleep(interval_hours() * 3600)


__all__ = ["CONTRACT", "enabled", "interval_hours", "prune_now", "start", "state",
           "vacuum", "vacuum_enabled", "windows"]
