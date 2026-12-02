"""R27: retention and pruning for the external audit, idempotency and OAuth tables."""

from __future__ import annotations

import sqlite3
import time
from typing import Any

import pytest

from modules import external_oauth, external_retention
from modules.external_capability_facade import CapabilityFacade, load_exposure

DAY = 86400.0


@pytest.fixture(autouse=True)
def signing(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "r27-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(data))
    monkeypatch.delenv("NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_OAUTH_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_OAUTH_TOKEN_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_RETENTION", raising=False)


@pytest.fixture()
def facade(tmp_path) -> CapabilityFacade:
    commands = {
        entry["governed_command"]: {
            "state": "EXECUTABLE", "available": True,
            "risk_class": entry["risk_class"],
            "side_effect_level": entry["side_effect_level"],
            "requires_authorization": entry["requires_authorization"],
            "allowed_workspaces": entry["workspaces"],
            "permission_action": f"command.{entry['governed_command']}",
            "parameters": {"type": "object", "properties": {}},
        }
        for entry in load_exposure()
        if entry["executor"] == "governed"
    }
    return CapabilityFacade(
        db_path=tmp_path / "external.sqlite3",
        dispatch=lambda **_kwargs: {"status": "success", "result": {}, "error": None,
                                    "duration_ms": 1.0},
        commands=lambda: commands,
        core_getter=lambda: object(),
    )


def _insert_audit(facade: CapabilityFacade, at: float, principal: str = "freebuff.agent") -> None:
    with facade._connect() as db:
        db.execute(
            "INSERT INTO external_audit(at,request_id,principal_id,authorization_outcome,"
            "execution_outcome) VALUES(?,?,?,?,?)",
            (at, "req", principal, "allowed", "success"))


def _insert_idempotency(facade: CapabilityFacade, created: float, key: str,
                        response: str = "{}") -> None:
    with facade._connect() as db:
        db.execute(
            "INSERT INTO external_idempotency(principal_id,idempotency_key,request_hash,"
            "response,created) VALUES(?,?,?,?,?)",
            ("freebuff.agent", key, "hash", response, created))


# ── facade store ──────────────────────────────────────────────────────────────
def test_prune_removes_only_rows_past_the_window(facade):
    now = time.time()
    _insert_audit(facade, now - 200 * DAY, "old")
    _insert_audit(facade, now - 10 * DAY, "recent")
    _insert_idempotency(facade, now - 30 * DAY, "old-key")
    _insert_idempotency(facade, now - 1 * DAY, "recent-key")

    deleted = facade.prune(now=now)
    assert deleted == {"external_audit": 1, "external_idempotency": 1}

    with facade._connect() as db:
        principals = {row["principal_id"] for row in
                      db.execute("SELECT principal_id FROM external_audit")}
        keys = {row["idempotency_key"] for row in
                db.execute("SELECT idempotency_key FROM external_idempotency")}
    assert principals == {"recent"}
    assert keys == {"recent-key"}


def test_prune_honours_environment_windows(facade, monkeypatch):
    now = time.time()
    monkeypatch.setenv("NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS", "1")
    monkeypatch.setenv("NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS", "365")
    _insert_audit(facade, now - 2 * DAY)
    _insert_idempotency(facade, now - 2 * DAY, "two-days-old")

    deleted = facade.prune(now=now)
    assert deleted["external_audit"] == 1
    assert deleted["external_idempotency"] == 0


def test_zero_retention_keeps_rows_forever(facade, monkeypatch):
    now = time.time()
    monkeypatch.setenv("NIBLIT_EXTERNAL_AUDIT_RETENTION_DAYS", "0")
    monkeypatch.setenv("NIBLIT_EXTERNAL_IDEMPOTENCY_RETENTION_DAYS", "0")
    _insert_audit(facade, now - 5000 * DAY)
    _insert_idempotency(facade, now - 5000 * DAY, "ancient")

    deleted = facade.prune(now=now)
    assert set(deleted.values()) == {0}
    with facade._connect() as db:
        assert db.execute("SELECT COUNT(*) AS n FROM external_audit").fetchone()["n"] == 1
        assert db.execute("SELECT COUNT(*) AS n FROM external_idempotency").fetchone()["n"] == 1


def test_pruned_idempotency_key_no_longer_replays(facade):
    """After the window the same key is a new call, which is the stated contract."""
    now = time.time()
    first = facade.invoke(_principal(), tool_name="niblit_create_task",
                          arguments={"intent": "old work", "steps": [
                              {"capability": "niblit_system_status"}]},
                          workspace_id="planning", idempotency_key="expiring")
    assert first["ok"] is True
    facade.prune(now=now + 365 * DAY)
    second = facade.invoke(_principal(), tool_name="niblit_create_task",
                           arguments={"intent": "old work", "steps": [
                               {"capability": "niblit_system_status"}]},
                           workspace_id="planning", idempotency_key="expiring")
    assert second.get("idempotent_replay") is None
    assert second["ok"] is True


def _principal():
    from modules import external_identity as identity

    token = identity.issue_token("freebuff.agent", ttl_seconds=300)
    return identity.authenticate(token)


# ── authorization-server store ────────────────────────────────────────────────
def _store():
    return external_oauth.get_provider().store


def test_oauth_prune_removes_spent_codes_old_requests_and_dead_tokens():
    store = _store()
    now = time.time()
    with store._lock, store._connect() as db:
        db.execute("INSERT INTO oauth_requests(request_id,client_id,redirect_uri,"
                   "redirect_explicit,scopes,code_challenge,subject,created_at,expires_at)"
                   " VALUES('old','c','http://127.0.0.1/cb',0,'[]','x','s',?,?)",
                   (now - 5 * DAY, now - 5 * DAY))
        db.execute("INSERT INTO oauth_requests(request_id,client_id,redirect_uri,"
                   "redirect_explicit,scopes,code_challenge,subject,created_at,expires_at)"
                   " VALUES('fresh','c','http://127.0.0.1/cb',0,'[]','x','s',?,?)",
                   (now, now + 600))
        db.execute("INSERT INTO oauth_codes(code_hash,client_id,redirect_uri,"
                   "redirect_explicit,scopes,code_challenge,subject,created_at,expires_at)"
                   " VALUES('old-code','c','http://127.0.0.1/cb',0,'[]','x','s',?,?)",
                   (now - 5 * DAY, now - 5 * DAY))
        db.execute("INSERT INTO oauth_codes(code_hash,client_id,redirect_uri,"
                   "redirect_explicit,scopes,code_challenge,subject,created_at,expires_at)"
                   " VALUES('fresh-code','c','http://127.0.0.1/cb',0,'[]','x','s',?,?)",
                   (now, now + 600))
        for token_hash, expires_at, revoked in (("dead", now - 30 * DAY, 0),
                                                ("revoked", now + DAY, 1),
                                                ("active", now + DAY, 0)):
            db.execute("INSERT INTO oauth_tokens(token_hash,kind,client_id,scopes,subject,"
                       "family,created_at,expires_at,revoked)"
                       " VALUES(?,'refresh','c','[]','s','f',?,?,?)",
                       (token_hash, now - 60 * DAY, expires_at, revoked))
        db.execute("INSERT INTO oauth_audit(recorded_at,event,outcome) VALUES(?,?,?)",
                   (now - 400 * DAY, "old", "ok"))
        db.execute("INSERT INTO oauth_audit(recorded_at,event,outcome) VALUES(?,?,?)",
                   (now - 1 * DAY, "recent", "ok"))

    deleted = store.prune(now=now)
    assert deleted["oauth_requests"] == 1
    assert deleted["oauth_codes"] == 1
    assert deleted["oauth_tokens"] == 2
    assert deleted["oauth_audit"] == 1

    with store._connect() as db:
        requests = {row["request_id"] for row in db.execute("SELECT request_id FROM oauth_requests")}
        codes = {row["code_hash"] for row in db.execute("SELECT code_hash FROM oauth_codes")}
        tokens = {row["token_hash"] for row in db.execute("SELECT token_hash FROM oauth_tokens")}
        events = {row["event"] for row in db.execute("SELECT event FROM oauth_audit")}
    assert requests == {"fresh"}
    assert codes == {"fresh-code"}
    assert tokens == {"active"}
    assert events == {"recent"}


def test_oauth_prune_keeps_registered_clients():
    store = _store()
    with store._lock, store._connect() as db:
        db.execute("INSERT OR REPLACE INTO oauth_clients(client_id,payload,created_at)"
                   " VALUES('approved-client','{}',?)", (time.time() - 900 * DAY,))
    store.prune(now=time.time())
    with store._connect() as db:
        row = db.execute("SELECT client_id FROM oauth_clients"
                         " WHERE client_id='approved-client'").fetchone()
    assert row is not None


# ── orchestration ─────────────────────────────────────────────────────────────
# ── reclaiming space ─────────────────────────────────────────────────────────
def _insert_fat_idempotency(facade: CapabilityFacade, created: float, count: int = 800) -> None:
    payload = "x" * 4096
    with facade._connect() as db:
        db.executemany(
            "INSERT INTO external_idempotency(principal_id,idempotency_key,request_hash,"
            "response,created) VALUES(?,?,?,?,?)",
            [("freebuff.agent", f"key-{index}", "hash", payload, created)
             for index in range(count)])


def test_vacuum_returns_pages_to_the_filesystem(facade):
    now = time.time()
    _insert_fat_idempotency(facade, now - 30 * DAY)
    facade.prune(now=now)

    before = facade.database_path.stat().st_size
    result = external_retention.vacuum(facade.database_path)
    after = facade.database_path.stat().st_size

    assert result["vacuumed"] is True
    assert result["free_pages"] >= external_retention.VACUUM_MIN_FREE_PAGES
    assert after < before
    assert result["before_bytes"] == before
    assert result["after_bytes"] == after
    assert result["reclaimed_bytes"] == before - after


def test_vacuum_skips_a_store_with_little_to_reclaim(facade):
    result = external_retention.vacuum(facade.database_path)
    assert result["vacuumed"] is False
    assert result["reason"] == "below_threshold"
    assert result["after_bytes"] == result["before_bytes"]


def test_vacuum_does_not_wait_for_a_writer(facade):
    now = time.time()
    _insert_fat_idempotency(facade, now - 30 * DAY)
    facade.prune(now=now)

    blocker = sqlite3.connect(str(facade.database_path), timeout=1)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        blocker.execute("UPDATE external_audit SET role = role")
        result = external_retention.vacuum(facade.database_path, busy_timeout_ms=100)
    finally:
        blocker.rollback()
        blocker.close()

    assert result["vacuumed"] is False
    assert result["reason"].startswith("skipped:")


def test_prune_now_reclaims_space_when_there_is_space_to_reclaim(facade, monkeypatch):
    now = time.time()
    monkeypatch.setattr("modules.external_capability_facade.get_facade", lambda: facade)

    # Nothing deleted yet and nothing free: the pass checks, then declines.
    quiet = external_retention.prune_now(now=now)
    assert quiet["vacuum"]["facade"]["vacuumed"] is False
    assert quiet["vacuum"]["facade"]["reason"] == "below_threshold"

    _insert_fat_idempotency(facade, now - 30 * DAY)
    result = external_retention.prune_now(now=now)
    assert result["counts"]["facade"]["external_idempotency"] == 800
    assert result["vacuum"]["facade"]["vacuumed"] is True
    assert result["vacuum"]["facade"]["reclaimed_bytes"] > 0
    assert external_retention.state()["last_vacuum"]["facade"]["vacuumed"] is True


def test_vacuum_can_be_disabled(facade, monkeypatch):
    now = time.time()
    monkeypatch.setattr("modules.external_capability_facade.get_facade", lambda: facade)
    monkeypatch.setenv("NIBLIT_EXTERNAL_VACUUM", "0")
    _insert_fat_idempotency(facade, now - 30 * DAY)

    result = external_retention.prune_now(now=now)
    assert result["counts"]["facade"]["external_idempotency"] == 800
    assert result["vacuum"] == {}


def test_prune_now_covers_both_stores(facade, monkeypatch):
    now = time.time()
    _insert_audit(facade, now - 200 * DAY)
    monkeypatch.setattr("modules.external_capability_facade.get_facade", lambda: facade)
    result = external_retention.prune_now(now=now)
    assert result["counts"]["facade"] == {"external_audit": 1,
                                          "external_idempotency": 0}
    assert set(result["counts"]["oauth"]) >= {"oauth_requests", "oauth_codes",
                                              "oauth_tokens", "oauth_audit"}
    assert result["errors"] == {}
    state = external_retention.state()
    assert state["contract"] == "niblit.external-retention/1"
    assert state["last_run"] == now
    assert state["windows"] == {"audit_days": 90, "idempotency_days": 7,
                               "oauth_audit_days": 90, "token_grace_days": 7}


def test_scheduler_does_not_start_under_pytest(monkeypatch):
    assert external_retention.start() is False
    assert external_retention.state()["running"] is False


def test_scheduler_can_be_disabled_by_environment(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_RETENTION", "0")
    assert external_retention.enabled() is False
    assert external_retention.start() is False
