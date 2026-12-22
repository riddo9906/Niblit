import threading
import time

import pytest

from modules import agent_collab_room as room
from modules.core_tool_runtime import command_scope


def _scope(principal_id, *, client_id="test", session_label="", scopes=None):
    principal = {
        "principal_id": principal_id,
        "role": "niblit.engineering_operator",
        "client_id": client_id,
        "scopes": ["niblit.read", "niblit.collab"] if scopes is None else scopes,
        "auth_method": "test",
    }
    if session_label:
        principal["session_label"] = session_label
    return command_scope(workspace_id="chat", actor_id=principal_id,
                         request_id="stepa-test", principal_context=principal)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(data))
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET", "stepa-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    from modules.capability_registry import reset_capability_registry
    room.reset_store_cache()
    reset_capability_registry()
    yield data
    room.reset_store_cache()
    reset_capability_registry()


def _seed(store):
    posted = store.post(room.DEFAULT_ROOM_ID, "human.local_operator", "hello",
                        role="niblit.operator", client_id="niblit.local.ui")
    return posted["message"]


def test_post_stores_ingress_session_label():
    with _scope("buffy.agent", client_id="buffy", session_label="buffy.desktop-a"):
        posted = room.collab_post_message("from session")
    assert posted["message"]["sender_session_id"] == "buffy.desktop-a"
    fetched = room.get_store().get_message(room.DEFAULT_ROOM_ID, posted["message"]["message_id"])
    assert fetched["message"]["body"] == "from session"
    assert fetched["message"]["sender_session_id"] == "buffy.desktop-a"


def test_message_get_unknown_and_missing():
    store = room.get_store()
    with pytest.raises(room.CollabError, match="unknown_message"):
        store.get_message(room.DEFAULT_ROOM_ID, "msg-nope")
    with pytest.raises(room.CollabError, match="message_id_required"):
        store.get_message(room.DEFAULT_ROOM_ID, " ")


def test_create_pings_dedups_open_ping():
    store = room.get_store()
    msg = _seed(store)
    first = store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                               requested_by="human.local_operator", seq=msg["seq"])
    second = store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                                requested_by="human.local_operator", seq=msg["seq"])
    assert len(first["pings"]) == 1
    assert second["pings"][0]["ping_id"] == first["pings"][0]["ping_id"]
    with store._connect() as db:
        count = db.execute("SELECT COUNT(*) FROM collab_pings").fetchone()[0]
    assert count == 1


def test_claim_lowest_seq_then_next_after_ack():
    store = room.get_store()
    m1 = _seed(store)
    m2 = store.post(room.DEFAULT_ROOM_ID, "human.local_operator", "second",
                    role="niblit.operator")["message"]
    for m in (m1, m2):
        store.create_pings(room.DEFAULT_ROOM_ID, m["message_id"], ["buffy.agent"],
                           requested_by="human.local_operator", seq=m["seq"])
    claimed = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "worker-1")
    assert claimed["claimed"] is True
    assert claimed["ping"]["seq"] == m1["seq"]
    assert claimed["message"]["message_id"] == m1["message_id"]
    assert claimed["ping"]["attempts"] == 1
    # same worker asking again while lease held gets the next open ping (m2)
    nxt = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "worker-1")
    assert nxt["ping"]["seq"] == m2["seq"]


def test_two_workers_race_one_win():
    store = room.get_store()
    msg = _seed(store)
    store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                       requested_by="human.local_operator", seq=msg["seq"])
    results = []
    barrier = threading.Barrier(2)

    def worker(owner):
        barrier.wait()
        results.append(store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", owner))

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    winners = [r for r in results if r["claimed"]]
    assert len(winners) == 1
    others = [r for r in results if not r["claimed"]]
    assert others[0]["reason"] == "no_open_ping"


def test_renew_and_ack_only_lease_owner():
    store = room.get_store()
    msg = _seed(store)
    store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                       requested_by="human.local_operator", seq=msg["seq"])
    claimed = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "owner-a")
    pid = claimed["ping"]["ping_id"]
    with pytest.raises(room.CollabError, match="not_lease_owner"):
        store.renew_ping(room.DEFAULT_ROOM_ID, pid, "owner-b")
    with pytest.raises(room.CollabError, match="not_lease_owner"):
        store.ack_ping(room.DEFAULT_ROOM_ID, pid, "owner-b")
    renewed = store.renew_ping(room.DEFAULT_ROOM_ID, pid, "owner-a")
    assert renewed["lease_expires_at"] > claimed["ping"]["lease_expires_at"] - 1
    acked = store.ack_ping(room.DEFAULT_ROOM_ID, pid, "owner-a", reason_code="answered")
    assert acked["status"] == "acked" and acked["idempotent"] is False
    again = store.ack_ping(room.DEFAULT_ROOM_ID, pid, "owner-a")
    assert again["idempotent"] is True
    # acked pings are not dedup targets any more: new ping gets a new row
    third = store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                               requested_by="human.local_operator", seq=msg["seq"])
    assert third["pings"][0]["ping_id"] != pid


def test_expired_ack_refused_and_lease_reclaimed_until_dlq():
    store = room.get_store()
    msg = _seed(store)
    store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                       requested_by="human.local_operator", seq=msg["seq"])
    claimed = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "owner-a", max_attempts=2)
    pid = claimed["ping"]["ping_id"]
    with store._connect() as db:
        db.execute("UPDATE collab_pings SET lease_expires_at=? WHERE ping_id=?", (time.time() - 5, pid))
    with pytest.raises(room.CollabError, match="lease_expired"):
        store.ack_ping(room.DEFAULT_ROOM_ID, pid, "owner-a")
    again = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "owner-b", max_attempts=2)
    assert again["claimed"] is True and again["ping"]["attempts"] == 2
    with store._connect() as db:
        db.execute("UPDATE collab_pings SET lease_expires_at=? WHERE ping_id=?", (time.time() - 5, pid))
    none = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "owner-c", max_attempts=2)
    assert none["claimed"] is False
    row = store.list_pings(room.DEFAULT_ROOM_ID)[0]
    assert row["status"] == "dlq"
    assert row["reason_code"] == "lease_expired"


def test_dlq_explicit_and_acked_refused():
    store = room.get_store()
    msg = _seed(store)
    store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                       requested_by="human.local_operator", seq=msg["seq"])
    claimed = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "owner-a")
    pid = claimed["ping"]["ping_id"]
    dlqd = store.dlq_ping(room.DEFAULT_ROOM_ID, pid, "model_unavailable", owner_session_id="owner-a")
    assert dlqd["status"] == "dlq"
    assert dlqd["idempotent"] is False
    assert store.dlq_ping(room.DEFAULT_ROOM_ID, pid, "model_unavailable")["idempotent"] is True
    with pytest.raises(room.CollabError, match="ping_already_acked"):
        second = _seed(store)
        store.create_pings(room.DEFAULT_ROOM_ID, second["message_id"], ["buffy.agent"],
                           requested_by="human.local_operator", seq=second["seq"])
        c2 = store.claim_ping(room.DEFAULT_ROOM_ID, "buffy.agent", "owner-a")
        store.ack_ping(room.DEFAULT_ROOM_ID, c2["ping"]["ping_id"], "owner-a")
        store.dlq_ping(room.DEFAULT_ROOM_ID, c2["ping"]["ping_id"], "late")


def test_handlers_use_ingress_session_and_refuse_strangers():
    store = room.get_store()
    msg = _seed(store)
    store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                       requested_by="human.local_operator", seq=msg["seq"])
    with _scope("buffy.agent", client_id="buffy", session_label="buffy.pc-1"):
        claimed = room.collab_ping_claim()
        assert claimed["claimed"] is True
        pid = claimed["ping"]["ping_id"]
        assert room.collab_ping_ack(pid)["status"] == "acked"
    with _scope("gemini.collaborator", client_id="gemini"):
        got = room.collab_message_get(msg["message_id"])
        assert got["message"]["body"] == "hello"
    with pytest.raises(PermissionError, match="collab_scope_required"):
        with _scope("localmodel.agent", scopes=["niblit.read"]):
            room.collab_ping_claim()


def test_duplicate_body_within_window_collapses_to_one_message():
    store = room.get_store()
    first = store.post(room.DEFAULT_ROOM_ID, "buffy.agent", "same body")
    second = store.post(room.DEFAULT_ROOM_ID, "buffy.agent", "same body")
    assert second.get("duplicate") is True
    assert second["message"]["seq"] == first["message"]["seq"]
    assert second["message"]["message_id"] == first["message"]["message_id"]
    third = store.post(room.DEFAULT_ROOM_ID, "buffy.agent", "different body")
    assert third.get("duplicate") is not True
    assert third["message"]["seq"] > first["message"]["seq"]
