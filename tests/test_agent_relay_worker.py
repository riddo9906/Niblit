import pytest

from modules import agent_collab_room as room
from modules.agent_relay_worker import RelayWorker


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(data))
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET", "relay-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    from modules.capability_registry import reset_capability_registry
    room.reset_store_cache()
    reset_capability_registry()
    yield
    room.reset_store_cache()
    reset_capability_registry()


def _post(store, body, sender="human.local_operator", role="niblit.operator",
          recipient="all", reply_to=""):
    return store.post(room.DEFAULT_ROOM_ID, sender, body, role=role,
                      client_id="test", recipient=recipient, reply_to=reply_to)["message"]


def test_worker_idles_without_new_messages_and_arms_at_latest():
    store = room.get_store()
    _post(store, "old message")
    worker = RelayWorker(store=store)
    first = worker.poll_once()
    assert first["activated"] is False and first["reason"] == "armed_at_latest_seq"
    assert worker.poll_once()["reason"] == "idle"
    assert store.list_pings(room.DEFAULT_ROOM_ID) == []


def test_human_message_pings_all_other_agents_once():
    store = room.get_store()
    worker = RelayWorker(store=store)
    worker.poll_once()
    msg = _post(store, "hello all")
    result = worker.poll_once()
    assert result["activated"] is True
    pings = store.list_pings(room.DEFAULT_ROOM_ID)
    targets = {p["target_principal_id"] for p in pings}
    assert targets == set(room.list_recipients())
    assert "human.local_operator" not in targets
    # a second poll with no new message does not duplicate
    assert worker.poll_once()["reason"] == "idle"
    assert len(store.list_pings(room.DEFAULT_ROOM_ID)) == len(pings)
    # same message pinged again is deduped by the store
    again = store.create_pings(room.DEFAULT_ROOM_ID, msg["message_id"], ["buffy.agent"],
                               requested_by="relay.worker", seq=msg["seq"])
    assert again["pings"][0]["ping_id"] in {p["ping_id"] for p in pings}


def test_agent_message_pings_only_mentions_or_named_recipient():
    store = room.get_store()
    worker = RelayWorker(store=store)
    worker.poll_once()
    _post(store, "agent talking to nobody", sender="chatgpt.user",
          role="niblit.external_agent")
    result = worker.poll_once()
    assert result["new_messages"] == 1
    assert store.list_pings(room.DEFAULT_ROOM_ID) == []
    _post(store, "@gemini.collaborator please check", sender="chatgpt.user",
          role="niblit.external_agent")
    worker.poll_once()
    pings = store.list_pings(room.DEFAULT_ROOM_ID)
    assert {p["target_principal_id"] for p in pings} == {"gemini.collaborator"}
    _post(store, "direct note", sender="chatgpt.user", role="niblit.external_agent",
          recipient="buffy.agent")
    worker.poll_once()
    assert "buffy.agent" in {p["target_principal_id"] for p in store.list_pings(room.DEFAULT_ROOM_ID)}


def test_self_echo_is_dropped():
    store = room.get_store()
    worker = RelayWorker(store=store)
    worker.poll_once()
    _post(store, "@buffy.agent from relay itself", sender="relay.worker",
          role="niblit.relay_worker")
    result = worker.poll_once()
    assert result["new_messages"] == 1
    assert result["pings_created"] == 0
    assert store.list_pings(room.DEFAULT_ROOM_ID) == []


def test_reply_chain_stops_at_max_hops():
    store = room.get_store()
    worker = RelayWorker(store=store, max_hops=2)
    worker.poll_once()
    m0 = _post(store, "start")
    worker.poll_once()
    m1 = _post(store, "@buffy.agent reply one", sender="chatgpt.user",
               role="niblit.external_agent", reply_to=m0["message_id"])
    worker.poll_once()
    m2 = _post(store, "@buffy.agent reply two", sender="buffy.agent",
               role="niblit.engineering_operator", reply_to=m1["message_id"])
    result = worker.poll_once()
    assert result["skipped_max_hops"] == 1
    assert m2["message_id"] in worker.hops
    assert worker.hops[m1["message_id"]] == 1


def test_adapter_failure_is_reported_and_does_not_break_room():
    store = room.get_store()
    calls = []

    def bad_adapter(target, message):
        calls.append((target, message["seq"]))
        raise RuntimeError("boom")

    worker = RelayWorker(store=store, adapters={"buffy.agent": bad_adapter})
    worker.poll_once()
    _post(store, "wake", recipient="buffy.agent")
    result = worker.poll_once()
    assert calls and calls[0][0] == "buffy.agent"
    assert {"target": "buffy.agent", "error": "RuntimeError"} in result["adapter_failures"]
    # failed adapter acks with adapter_empty so the ping does not loop forever
    ping = store.list_pings(room.DEFAULT_ROOM_ID)[0]
    assert ping["status"] == "acked" and ping["reason_code"] == "adapter_empty"


def test_worker_status_shape():
    store = room.get_store()
    worker = RelayWorker(store=store)
    worker.poll_once()
    status = worker.status()
    assert status["principal_id"] == "relay.worker"
    assert status["max_hops"] == 3
    assert status["adapters"] == []


def test_adapter_reply_is_posted_as_target_and_ping_acked():
    from modules.agent_codex_adapter import CodexCliAdapter
    store = room.get_store()

    def fake_adapter(target, message):
        return "reply from " + target

    worker = RelayWorker(store=store, adapters={"buffy.agent": fake_adapter})
    worker.poll_once()
    _post(store, "wake", recipient="buffy.agent")
    result = worker.poll_once()
    assert result["replies"][0]["target"] == "buffy.agent"
    reply = store.get_message(room.DEFAULT_ROOM_ID, result["replies"][0]["message_id"])["message"]
    assert reply["sender_principal_id"] == "buffy.agent"
    assert reply["client_id" if False else "sender_client_id"] == "codex-cli"
    assert reply["sender_session_id"].endswith(":codex-cli")
    assert reply["body"] == "reply from buffy.agent"
    ping = [p for p in store.list_pings(room.DEFAULT_ROOM_ID) if p["target_principal_id"] == "buffy.agent"][0]
    assert ping["status"] == "acked" and ping["reason_code"] == "adapter_replied"


def test_codex_adapter_prompt_is_bounded_and_has_no_tools():
    from modules.agent_codex_adapter import CodexCliAdapter
    adapter = CodexCliAdapter(executable="C:/nope/codex.exe")
    prompt = adapter.build_prompt("buffy.agent", {"body": "hello", "sender_principal_id": "human.local_operator", "seq": 9})
    assert "buffy.agent" in prompt and "hello" in prompt and "No tools" in prompt
    assert adapter("buffy.agent", {"body": "hello", "seq": 9}) == ""
