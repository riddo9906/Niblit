"""Agent collaboration room: one Core-owned shared transcript over MCP tools.

Covers the named-principal permission, authenticated sender identity, cursor
and bounded long-poll wait behaviour, message/rate/history/wait limits, Core
audit entries, persistence across restart, Layer 8 policy and gateway profile
exposure.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from modules import agent_collab_room as room
from modules.core_tool_runtime import command_scope


NAMED = {
    "buffy.agent": ("niblit.engineering_operator", "buffy"),
    "gemini.collaborator": ("niblit.engineering_operator", "gemini"),
    "chatgpt.user": ("niblit.engineering_operator", "chatgpt"),
    "gordon.collaborator": ("niblit.engineering_operator", "gordon"),
    "freebuff.agent": ("niblit.external_agent", "freebuff"),
    "freebuff.user": ("niblit.engineering_operator", "freebuff"),
    "antigravity.user": ("niblit.engineering_operator", "antigravity"),
    "claude-svc-01": ("niblit.engineering_operator", "claude"),
    "unity.agent": ("niblit.engineering_operator", "unity"),
    "copilot.agent": ("niblit.external_agent", "copilot"),
}
READ_ONLY = {
    "localmodel.agent": "niblit.engineering_operator",
}
COLLAB_TOOLS = {
    "niblit_collab_list_rooms", "niblit_collab_read_messages",
    "niblit_collab_wait_messages", "niblit_collab_post_message",
    "niblit_collab_join_room", "niblit_collab_leave_room",
}


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(data))
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "collab-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    from modules.capability_registry import reset_capability_registry

    room.reset_store_cache()
    reset_capability_registry()
    yield data
    room.reset_store_cache()
    reset_capability_registry()


def _scope(principal_id: str, *, role: str = "niblit.engineering_operator",
           scopes: list[str] | None = None, client_id: str = "test"):
    principal = {
        "principal_id": principal_id,
        "role": role,
        "client_id": client_id,
        "scopes": ["niblit.read", "niblit.collab"] if scopes is None else scopes,
        "workspaces": ["chat", "architecture", "research", "command", "code",
                       "planning", "market"],
        "auth_method": "test",
    }
    return command_scope(workspace_id="chat", actor_id=principal_id,
                         request_id="collab-test", principal_context=principal)


def _fake_commands() -> dict[str, dict[str, Any]]:
    from modules.external_capability_facade import load_exposure

    commands: dict[str, dict[str, Any]] = {}
    for entry in load_exposure():
        if entry["executor"] != "governed":
            continue
        commands[entry["governed_command"]] = {
            "state": "EXECUTABLE", "available": True,
            "risk_class": entry["risk_class"],
            "side_effect_level": entry["side_effect_level"],
            "requires_authorization": entry["requires_authorization"],
            "allowed_workspaces": entry["workspaces"],
            "permission_action": f"command.{entry['governed_command']}",
            "parameters": {"type": "object", "properties": {},
                           "additionalProperties": False},
        }
    return commands


# ── permission model ─────────────────────────────────────────────────────────
def test_collab_scope_is_held_only_by_the_named_principals():
    config = json.loads((Path(__file__).resolve().parents[1] / "config" /
                         "external_principals.json").read_text(encoding="utf-8"))
    principals = config["principals"]
    holders = {pid for pid, record in principals.items()
               if "niblit.collab" in record.get("scopes", [])}
    assert holders == set(NAMED)
    # chatgpt.user is a governed engineering operator with collab scope and no approve scope.
    assert set(principals["chatgpt.user"]["scopes"]) == {
        "niblit.read", "niblit.tasks.write", "niblit.engineering",
        "niblit.research.write", "niblit.collab"}
    assert "niblit.approve" not in principals["chatgpt.user"]["scopes"]
    for pid in READ_ONLY:
        assert "niblit.collab" not in principals[pid]["scopes"], pid


# ── identity and posting ─────────────────────────────────────────────────────
@pytest.mark.parametrize("principal_id", list(NAMED))
def test_named_principals_can_join_post_and_read_as_themselves(principal_id):
    role, client_id = NAMED[principal_id]
    with _scope(principal_id, role=role, client_id=client_id):
        joined = room.collab_join_room()
        assert joined["ok"] is True and joined["joined"] is True
        assert joined["audit_recorded"] is True
        posted = room.collab_post_message(message=f"hello from {principal_id}")
        assert posted["ok"] is True and posted["audit_recorded"] is True
        message = posted["message"]
        assert message["sender_principal_id"] == principal_id
        assert message["sender_role"] == role
        assert message["sender_client_id"] == client_id
        read = room.collab_read_messages(after=0, limit=50)
        assert read["ok"] is True
        assert any(item["message_id"] == message["message_id"]
                   and item["sender_principal_id"] == principal_id
                   for item in read["messages"])
        rooms = room.collab_list_rooms()["rooms"]
        assert rooms[0]["room_id"] == "agent-collab"
        assert rooms[0]["owner"] == "core"
        assert principal_id in {m["principal_id"] for m in rooms[0]["members"]}
        assert room.collab_leave_room()["ok"] is True


def test_sender_identity_cannot_be_supplied_as_an_argument():
    with _scope("gemini.collaborator"):
        with pytest.raises(TypeError):
            room.collab_post_message(message="spoof", sender="buffy.agent")


@pytest.mark.parametrize("principal_id", list(READ_ONLY))
def test_read_only_identities_cannot_post_or_join(principal_id):
    with _scope(principal_id, role=READ_ONLY[principal_id], scopes=["niblit.read"]):
        with pytest.raises(PermissionError, match="collab_scope_required"):
            room.collab_post_message(message="should not post")
        with pytest.raises(PermissionError, match="collab_scope_required"):
            room.collab_join_room()
        with pytest.raises(PermissionError, match="collab_scope_required"):
            room.collab_list_rooms()


def test_unauthenticated_call_is_refused():
    # No command scope bound at all.
    with pytest.raises(room.CollabError, match="authenticated_principal_required"):
        room.collab_post_message(message="anonymous")


# ── cursor and long-poll wait ────────────────────────────────────────────────
def test_cursor_returns_only_messages_after_the_cursor():
    with _scope("gordon.collaborator"):
        first = room.collab_post_message(message="one")["message"]
        second = room.collab_post_message(message="two")["message"]
        page = room.collab_read_messages(after=0, limit=1)
        assert [m["message_id"] for m in page["messages"]] == [first["message_id"]]
        assert page["cursor"] == first["seq"]
        assert page["has_more"] is True
        rest = room.collab_read_messages(after=page["cursor"], limit=10)
        assert [m["message_id"] for m in rest["messages"]] == [second["message_id"]]
        assert rest["cursor"] == second["seq"]
        assert rest["has_more"] is False
        empty = room.collab_read_messages(after=rest["cursor"], limit=10)
        assert empty["messages"] == []
        assert empty["cursor"] == rest["cursor"]


def test_wait_returns_early_when_a_message_arrives():
    with _scope("chatgpt.user", role="niblit.external_agent", client_id="chatgpt"):
        base = room.collab_post_message(message="seed")["cursor"]

    errors: list[BaseException] = []

    def poster():
        try:
            time.sleep(0.3)
            with _scope("gemini.collaborator", client_id="gemini"):
                room.collab_post_message(message="arrived while waiting")
        except BaseException as exc:  # pragma: no cover - surfaced in assertion
            errors.append(exc)

    thread = threading.Thread(target=poster, daemon=True)
    thread.start()
    with _scope("buffy.agent", client_id="buffy"):
        result = room.collab_wait_messages(after=base, wait_seconds=5, limit=5)
    thread.join(timeout=5)
    assert not errors
    assert result["timed_out"] is False
    assert result["count"] == 1
    assert result["messages"][0]["body"] == "arrived while waiting"
    assert result["messages"][0]["sender_principal_id"] == "gemini.collaborator"
    assert result["waited_ms"] < 4000


def test_wait_is_bounded_and_times_out():
    with _scope("gemini.collaborator"):
        cursor = room.collab_post_message(message="only")["cursor"]
        started = time.monotonic()
        result = room.collab_wait_messages(after=cursor, wait_seconds=1, limit=5)
        elapsed = time.monotonic() - started
    assert result["timed_out"] is True
    assert result["messages"] == []
    assert 0.9 <= elapsed < 3.0


# ── bounds ───────────────────────────────────────────────────────────────────
def test_message_wait_cursor_and_room_bounds_fail_closed(monkeypatch):
    with _scope("buffy.agent"):
        with pytest.raises(room.CollabError, match="message_required"):
            room.collab_post_message(message="   ")
        with pytest.raises(room.CollabError, match="message_too_large"):
            room.collab_post_message(message="x" * (room.MAX_MESSAGE_CHARS + 1))
        with pytest.raises(room.CollabError, match="unknown_room"):
            room.collab_post_message(message="hi", room_id="other-room")
        with pytest.raises(room.CollabError, match="wait_seconds_out_of_range"):
            room.collab_wait_messages(wait_seconds=room.MAX_WAIT_SECONDS + 1)
        with pytest.raises(room.CollabError, match="wait_seconds_out_of_range"):
            room.collab_wait_messages(wait_seconds=0)
        with pytest.raises(room.CollabError, match="limit_out_of_range"):
            room.collab_read_messages(limit=room.MAX_MESSAGES_PER_READ + 1)
        with pytest.raises(room.CollabError, match="limit_out_of_range"):
            room.collab_wait_messages(limit=room.MAX_MESSAGES_PER_WAIT + 1)
        with pytest.raises(room.CollabError, match="after_must_be_non_negative_integer"):
            room.collab_read_messages(after=-1)


def test_message_rate_limit_is_enforced(monkeypatch):
    monkeypatch.setattr(room, "RATE_LIMIT_MESSAGES", 2)
    with _scope("gemini.collaborator"):
        room.collab_post_message(message="one")
        room.collab_post_message(message="two")
        with pytest.raises(room.CollabError, match="message_rate_limited"):
            room.collab_post_message(message="three")


def test_room_history_is_capped_and_cursor_reports_oldest_retained(monkeypatch):
    monkeypatch.setattr(room, "MAX_ROOM_HISTORY", 3)
    monkeypatch.setattr(room, "RATE_LIMIT_MESSAGES", 100)
    with _scope("gordon.collaborator"):
        for index in range(5):
            room.collab_post_message(message=f"message {index}")
        result = room.collab_read_messages(after=0, limit=50)
    assert [m["body"] for m in result["messages"]] == [
        "message 2", "message 3", "message 4",
    ]
    assert result["oldest_available_seq"] == result["messages"][0]["seq"]


# ── audit and persistence ────────────────────────────────────────────────────
def test_audit_trail_records_sender_time_room_and_message_id(isolated):
    with _scope("buffy.agent", client_id="buffy"):
        posted = room.collab_post_message(message="audited message")
        joined = room.collab_join_room()
    message = posted["message"]
    db_path = isolated / "capability_registry.db"
    assert db_path.exists()
    with sqlite3.connect(str(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT event,subject,outcome,detail FROM audit_events"
            " WHERE event='collab.message.posted' ORDER BY id DESC").fetchall()
    assert rows, "posting must write a Core audit row"
    row = rows[0]
    assert row["subject"] == "buffy.agent"
    assert row["outcome"] == "ok"
    detail = json.loads(row["detail"])
    assert detail["sender_principal_id"] == "buffy.agent"
    assert detail["room_id"] == "agent-collab"
    assert detail["message_id"] == message["message_id"]
    assert detail["sent_at"] == message["sent_at"]
    assert detail["seq"] == message["seq"]
    with sqlite3.connect(str(db_path)) as connection:
        events = {r[0] for r in connection.execute(
            "SELECT event FROM audit_events WHERE subject='buffy.agent'")}
    assert {"collab.message.posted", "collab.room.joined"} <= events
    assert joined["audit_recorded"] is True


def test_transcript_persists_across_store_restart(isolated):
    with _scope("chatgpt.user", role="niblit.external_agent", client_id="chatgpt"):
        posted = room.collab_post_message(message="survives restart")["message"]
    assert (isolated / "agent_collab_room.sqlite3").exists()
    room.reset_store_cache()  # simulate a Core process restart
    with _scope("gemini.collaborator"):
        result = room.collab_read_messages(after=0, limit=10)
    assert [m["message_id"] for m in result["messages"]] == [posted["message_id"]]
    assert result["messages"][0]["body"] == "survives restart"
    # The read-only Core UI view reads the same store without a room scope.
    transcript = room.read_room_transcript()
    assert transcript["room_id"] == "agent-collab"
    assert transcript["messages"][0]["message_id"] == posted["message_id"]


# ── external facade and Layer 8 policy ───────────────────────────────────────
def test_facade_lets_named_identities_post_and_refuses_read_only_identities(tmp_path):
    from modules import external_identity as identity
    from modules.external_capability_facade import CapabilityFacade

    dispatched: list[dict[str, Any]] = []

    def dispatch(**kwargs):
        dispatched.append(kwargs)
        return {"status": "success", "result": {"ok": True}, "error": None,
                "duration_ms": 1.0}

    commands = _fake_commands()
    facade = CapabilityFacade(
        db_path=tmp_path / "facade.sqlite3", dispatch=dispatch,
        commands=lambda: commands, core_getter=lambda: object(),
    )
    for principal_id in NAMED:
        token = identity.issue_token(principal_id, ttl_seconds=300)
        caller = identity.authenticate(token)
        for tool_name, arguments in (
            ("niblit_collab_post_message", {"message": f"hi from {principal_id}"}),
            ("niblit_collab_read_messages", {"after": 0, "limit": 10}),
        ):
            envelope = facade.invoke(caller, tool_name=tool_name, arguments=arguments,
                                     workspace_id="chat")
            assert envelope["ok"] is True, (principal_id, tool_name, envelope)
            assert dispatched[-1]["actor_id"] == principal_id
    allowed_calls = len(dispatched)

    for principal_id, role in READ_ONLY.items():
        token = identity.issue_token(principal_id, ttl_seconds=300)
        caller = identity.authenticate(token)
        envelope = facade.invoke(
            caller, tool_name="niblit_collab_post_message",
            arguments={"message": "should be refused"}, workspace_id="chat")
        assert envelope["ok"] is False
        assert envelope["reason_code"] == "scope_not_granted", (principal_id, envelope)
    # A narrowed chatgpt.user token loses the room permission too.
    narrowed = identity.authenticate(identity.issue_token(
        "chatgpt.user", scopes=["niblit.read"], ttl_seconds=300))
    envelope = facade.invoke(
        narrowed, tool_name="niblit_collab_post_message",
        arguments={"message": "narrow token"}, workspace_id="chat")
    assert envelope["reason_code"] == "scope_not_granted"
    assert len(dispatched) == allowed_calls


def test_layer8_policy_allows_named_collab_scope_and_denies_read_only(tmp_path,
                                                                      monkeypatch):
    from modules import capability_registry
    from modules.agent_collab_room import COLLAB_SCOPE
    from modules.core_tool_runtime import evaluate_layer8_tool

    monkeypatch.setattr(capability_registry, "_registry", None)
    calls: list[str] = []

    def run(principal_id: str, role: str, scopes: list[str], tool_name: str):
        principal = {
            "principal_id": principal_id, "role": role,
            "client_id": "test", "scopes": scopes,
            "workspaces": ["chat"], "auth_method": "jwt",
        }
        with command_scope(workspace_id="chat", actor_id=principal_id,
                           request_id="trace-collab-policy",
                           principal_context=principal):
            return evaluate_layer8_tool(tool_name, {"message": "hello"},
                                        audit_sink=lambda event: calls.append(
                                            event.get("decision", "")))

    allowed = run("gemini.collaborator", "niblit.engineering_operator",
                  ["niblit.read", "niblit.engineering", COLLAB_SCOPE],
                  "collab_post_message")
    assert allowed is not None and allowed.allow is True
    allowed_read = run("gemini.collaborator", "niblit.engineering_operator",
                       ["niblit.read", "niblit.engineering", COLLAB_SCOPE],
                       "collab_read_messages")
    assert allowed_read is not None and allowed_read.allow is True
    denied = run("freebuff.agent", "niblit.external_agent",
                 ["niblit.read"], "collab_post_message")
    assert denied is not None and denied.allow is False
    assert denied.reason == "scope_not_permitted" or denied.reason == "principal_action_denied"


def test_gateway_profiles_publish_collab_tools_only_on_named_edges():
    from modules.mcp_profile_policy import load_profiles
    from modules.mcp_servers.niblit_gateway_server import build_server, tool_names

    profiles = load_profiles()
    for profile_id in NAMED:
        assert COLLAB_TOOLS <= set(profiles[profile_id]["tool_allowlist"]), profile_id
    for profile_id in ("freebuff.engineering_operator",
                       "localmodel.agent", "niblit.gguf.local",
                       "external.readonly"):
        assert not (COLLAB_TOOLS & set(profiles[profile_id]["tool_allowlist"])), profile_id

    gemini = build_server(require_http_auth=False, include_desktop_tools=False,
                          client_profile_id="gemini.collaborator")
    names = set(tool_names(gemini))
    assert COLLAB_TOOLS <= names
    tools = gemini._tool_manager._tools
    for name in ("niblit_collab_list_rooms", "niblit_collab_read_messages",
                 "niblit_collab_wait_messages"):
        assert tools[name].annotations.read_only_hint is True, name
    for name in ("niblit_collab_post_message", "niblit_collab_join_room",
                 "niblit_collab_leave_room"):
        assert tools[name].annotations.read_only_hint is False, name
        assert tools[name].annotations.destructive_hint is False, name


# ── human operator room messages and pings ───────────────────────────────────
CORE_HEADERS = {"Origin": "http://127.0.0.1:8801"}


@pytest.fixture
def core_client():
    from fastapi.testclient import TestClient
    import server

    return TestClient(server.app, base_url="http://127.0.0.1:8801",
                      client=("127.0.0.1", 45000), raise_server_exceptions=False)


def test_operator_posts_from_room_page_as_human_operator_with_audit(isolated, core_client):
    page = core_client.get("/collab")
    assert page.status_code == 200
    html = page.text
    assert "Message as" in html
    assert "Ping agents to come and check the room" in html
    assert "relay worker from the v2 spec" in html
    assert "/api/collab/messages" in html

    response = core_client.post(
        "/api/collab/messages",
        json={"message": "Operator hello from the room page",
              "recipient": "buffy.agent", "reply_to": "", "ping_targets": [],
              # A browser must not be able to claim an agent principal.
              "sender_principal_id": "buffy.agent",
              "sender_role": "niblit.engineering_operator",
              "principal_id": "buffy.agent"},
        headers=CORE_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    message = body["message"]
    assert message["sender_principal_id"] == "human.local_operator"
    assert message["sender_role"] == "niblit.operator"
    assert message["sender_client_id"] == "niblit.local.ui"
    assert message["recipient"] == "buffy.agent"
    assert body["audit_recorded"] is True

    view = core_client.get("/api/collab/room", headers=CORE_HEADERS).json()
    assert any(item["message_id"] == message["message_id"]
               and item["sender_principal_id"] == "human.local_operator"
               and item["recipient"] == "buffy.agent"
               for item in view["messages"])
    assert set(view["recipients"]) == set(NAMED)
    assert view["operator"]["principal_id"] == "human.local_operator"

    db_path = isolated / "capability_registry.db"
    with sqlite3.connect(str(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        row = connection.execute(
            "SELECT event,subject,outcome,detail FROM audit_events"
            " WHERE event='collab.message.posted' ORDER BY id DESC LIMIT 1").fetchone()
    assert row["subject"] == "human.local_operator"
    assert row["outcome"] == "ok"
    detail = json.loads(row["detail"])
    assert detail["sender_principal_id"] == "human.local_operator"
    assert detail["sender_role"] == "niblit.operator"
    assert detail["sender_client_id"] == "niblit.local.ui"
    assert detail["recipient"] == "buffy.agent"
    assert detail["message_id"] == message["message_id"]
    assert detail["seq"] == message["seq"]


def test_room_post_refuses_foreign_origin_and_operator_helpers_refuse_agents(core_client):
    foreign = core_client.post(
        "/api/collab/messages", json={"message": "cross-site"},
        headers={"Origin": "https://evil.example"})
    assert foreign.status_code == 403
    assert foreign.json()["detail"]["code"] == "origin_refused"
    with pytest.raises(PermissionError, match="operator_identity_required"):
        room.post_operator_message("spoof", principal_id="buffy.agent",
                                   role="niblit.engineering_operator")
    with pytest.raises(PermissionError, match="operator_identity_required"):
        room.post_operator_message("spoof", principal_id="human.local_operator",
                                   role="niblit.external_agent")


def test_operator_ping_is_pending_then_agent_read_delivers_and_audits(isolated, core_client):
    response = core_client.post(
        "/api/collab/messages",
        json={"message": "Please check the room", "recipient": "all",
              "ping_targets": ["buffy.agent", "gemini.collaborator"]},
        headers=CORE_HEADERS)
    assert response.status_code == 200, response.text
    body = response.json()
    message = body["message"]
    pings = body["pings"]
    assert len(pings) == 2
    assert {item["target_principal_id"] for item in pings} == {
        "buffy.agent", "gemini.collaborator"}
    assert all(item["status"] == "pending"
               and item["message_id"] == message["message_id"]
               and item["seq"] == message["seq"]
               and item["room_id"] == "agent-collab"
               and item["requested_by"] == "human.local_operator"
               for item in pings)

    transcript = core_client.get("/api/collab/room", headers=CORE_HEADERS).json()
    statuses = {item["target_principal_id"]: item["status"]
                for item in transcript["pings"]
                if item["message_id"] == message["message_id"]}
    assert statuses == {"buffy.agent": "pending", "gemini.collaborator": "pending"}

    with _scope("buffy.agent", client_id="buffy"):
        read = room.collab_read_messages(after=0, limit=10)
    assert [item["target_principal_id"] for item in read["pings"]] == ["buffy.agent"]
    assert read["pings"][0]["status"] == "delivered"
    assert read["pings"][0]["delivered_at"]
    assert read["messages"][0]["message_id"] == message["message_id"]

    with _scope("chatgpt.user", role="niblit.external_agent", client_id="chatgpt"):
        other = room.collab_read_messages(after=0, limit=10)
    assert other["pings"] == []

    transcript = core_client.get("/api/collab/room", headers=CORE_HEADERS).json()
    statuses = {item["target_principal_id"]: item["status"]
                for item in transcript["pings"]
                if item["message_id"] == message["message_id"]}
    assert statuses == {"buffy.agent": "delivered", "gemini.collaborator": "pending"}

    with _scope("gemini.collaborator", client_id="gemini"):
        second = room.collab_read_messages(after=message["seq"], limit=10)
    assert second["messages"] == []
    assert [item["target_principal_id"] for item in second["pings"]] == ["gemini.collaborator"]
    assert second["pings"][0]["status"] == "delivered"

    with _scope("buffy.agent", client_id="buffy"):
        again = room.collab_read_messages(after=0, limit=10)
    assert again["pings"] == []

    db_path = isolated / "capability_registry.db"
    with sqlite3.connect(str(db_path)) as connection:
        connection.row_factory = sqlite3.Row
        created = connection.execute(
            "SELECT subject,detail FROM audit_events"
            " WHERE event='collab.ping.created' ORDER BY id DESC LIMIT 1").fetchone()
        delivered = connection.execute(
            "SELECT subject,detail FROM audit_events"
            " WHERE event='collab.ping.delivered' ORDER BY id DESC").fetchall()
    assert created["subject"] == "human.local_operator"
    created_detail = json.loads(created["detail"])
    assert created_detail["message_id"] == message["message_id"]
    assert created_detail["seq"] == message["seq"]
    assert set(created_detail["targets"]) == {"buffy.agent", "gemini.collaborator"}
    delivered_subjects = [row["subject"] for row in delivered]
    assert "buffy.agent" in delivered_subjects
    assert "gemini.collaborator" in delivered_subjects
    for row in delivered:
        detail = json.loads(row["detail"])
        assert detail["message_ids"] == [message["message_id"]]
        assert detail["seqs"] == [message["seq"]]


def test_operator_ping_existing_message_wakes_wait_and_returns_early(core_client):
    posted = core_client.post(
        "/api/collab/messages",
        json={"message": "Roadmap sync note", "recipient": "all"},
        headers=CORE_HEADERS)
    assert posted.status_code == 200, posted.text
    message = posted.json()["message"]
    ping = core_client.post(
        "/api/collab/ping",
        json={"message_id": message["message_id"], "targets": ["claude-svc-01"]},
        headers=CORE_HEADERS)
    assert ping.status_code == 200, ping.text
    data = ping.json()
    assert data["targets"] == ["claude-svc-01"]
    assert data["message_id"] == message["message_id"]
    assert data["seq"] == message["seq"]
    assert data["pings"][0]["status"] == "pending"

    started = time.monotonic()
    with _scope("claude-svc-01", client_id="claude"):
        waited = room.collab_wait_messages(after=message["seq"], wait_seconds=5, limit=5)
    elapsed = time.monotonic() - started
    assert waited["timed_out"] is False
    assert elapsed < 4.0
    assert waited["messages"] == []
    assert [item["target_principal_id"] for item in waited["pings"]] == ["claude-svc-01"]
    assert waited["pings"][0]["status"] == "delivered"


def test_operator_room_rejects_unknown_recipient_and_ping_targets(core_client):
    bad_recipient = core_client.post(
        "/api/collab/messages",
        json={"message": "bad recipient", "recipient": "localmodel.agent"},
        headers=CORE_HEADERS)
    assert bad_recipient.status_code == 400
    assert bad_recipient.json()["error"] == "unknown_recipient"

    bad_target = core_client.post(
        "/api/collab/messages",
        json={"message": "bad target", "recipient": "all",
              "ping_targets": ["localmodel.agent"]},
        headers=CORE_HEADERS)
    assert bad_target.status_code == 400
    assert bad_target.json()["error"] == "unknown_recipient"

    view = core_client.get("/api/collab/room", headers=CORE_HEADERS).json()
    assert view["messages"] == []

    posted = core_client.post(
        "/api/collab/messages", json={"message": "valid message"},
        headers=CORE_HEADERS).json()
    empty_ping = core_client.post(
        "/api/collab/ping",
        json={"message_id": posted["message"]["message_id"], "targets": []},
        headers=CORE_HEADERS)
    assert empty_ping.status_code == 400
    assert empty_ping.json()["error"] == "ping_targets_required"
    missing = core_client.post(
        "/api/collab/ping",
        json={"message_id": "msg-does-not-exist", "targets": ["buffy.agent"]},
        headers=CORE_HEADERS)
    assert missing.status_code == 404
    assert missing.json()["error"] == "unknown_message"
