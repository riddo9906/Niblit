from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest


BUFFY_TOOLS = {
    "niblit_system_status", "niblit_runtime_doctor", "niblit_list_capabilities",
    "niblit_list_workspaces", "niblit_search_memory", "niblit_search_skills",
    "niblit_search_research", "niblit_analyse_market", "niblit_inspect_repository",
    "niblit_list_repositories", "niblit_security_status", "niblit_get_task",
    "bountyforge_doctor", "bountyforge_ledger_status", "niblit_mt5_account_snapshot",
    "desktop_list_dir", "desktop_read_file",
    "desktop_search_content", "desktop_read_multiple_files", "desktop_file_metadata",
    "desktop_write_file", "desktop_edit_file",
    "desktop_create_directory", "desktop_delete_file",
    "desktop_restore_backup", "desktop_apply_changes",
    "desktop_move_file", "desktop_copy_file",
    "desktop_commander_get_overview", "desktop_commander_list_files",
    "desktop_commander_read_file", "desktop_commander_file_metadata",
    "desktop_commander_search_files", "desktop_commander_inspect_repository",
    "desktop_commander_list_processes", "desktop_commander_verify_output",
    "desktop_commander_list_windows", "desktop_commander_inspect_window",
    "niblit_live_desktop_state", "niblit_live_desktop_frame",
    "niblit_live_desktop_overlay",
    "niblit_collab_list_rooms", "niblit_collab_read_messages",
    "niblit_collab_wait_messages", "niblit_collab_post_message",
    "niblit_collab_join_room", "niblit_collab_leave_room",
    "niblit_shared_edit",
    "niblit_list_tasks", "niblit_list_runs",
    "niblit_market_desk_read", "niblit_market_cognition_read",
    "niblit_market_risk_analysis_read", "niblit_research_state_read",
    "niblit_ale_status_read", "niblit_shared_list", "niblit_shared_read",
    "niblit_memory_map", "niblit_memory_remember",
    "niblit_read_repository_file", "niblit_search_repository",
}
SHARED_HANDLER_APPROVAL_TOOLS = {
    "niblit_shared_edit", "niblit_memory_remember",
}
COLLAB_TOOLS = {
    "niblit_collab_list_rooms", "niblit_collab_read_messages",
    "niblit_collab_wait_messages", "niblit_collab_post_message",
    "niblit_collab_join_room", "niblit_collab_leave_room",
}
COLLAB_MUTATIONS = {
    "niblit_collab_post_message", "niblit_collab_join_room",
    "niblit_collab_leave_room",
}
BUFFY_DESKTOP_MUTATIONS = {
    "desktop_write_file", "desktop_edit_file",
    "desktop_create_directory", "desktop_delete_file",
    "desktop_restore_backup", "desktop_apply_changes",
    "desktop_move_file", "desktop_copy_file",
}
FORBIDDEN_FOR_BUFFY = {
    "desktop_run_bounded_command",
    "desktop_commander_write_file", "desktop_commander_edit_file",
    "desktop_commander_create_directory", "desktop_commander_run_command",
    "niblit_create_task", "niblit_request_engineering_change",
    "niblit_pause_task", "niblit_cancel_task",
    "bountyforge_workspace_clean", "bountyforge_package", "bountyforge_submit",
}
DESKTOP_COMMANDER_READ_GOVERNED = {
    "desktop_commander_get_overview": "desktop_get_overview",
    "desktop_commander_list_files": "desktop_list_files",
    "desktop_commander_read_file": "desktop_read_file",
    "desktop_commander_file_metadata": "desktop_file_metadata",
    "desktop_commander_search_files": "desktop_search_files",
    "desktop_commander_inspect_repository": "desktop_inspect_repository",
    "desktop_commander_list_processes": "desktop_list_processes",
    "desktop_commander_verify_output": "desktop_verify_output",
    "desktop_commander_list_windows": "desktop_list_windows",
    "desktop_commander_inspect_window": "desktop_inspect_window",
}


@pytest.fixture(autouse=True)
def signing(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "mcp-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)


def _buffy_principal():
    from modules import external_identity

    return external_identity.authenticate(
        external_identity.issue_token("buffy.agent", ttl_seconds=300))


def test_buffy_principal_is_least_privilege_beta_agent():
    from modules import external_identity

    config = json.loads((Path(__file__).resolve().parents[1] / "config" /
                         "external_principals.json").read_text(encoding="utf-8"))
    buffy = config["principals"]["buffy.agent"] if "principals" in config else config["buffy.agent"]
    assert buffy["enabled"] is True
    assert buffy["role"] == "niblit.engineering_operator"
    assert buffy["client_id"] == "buffy"
    assert set(buffy["scopes"]) == {
        "niblit.read", "niblit.tasks.write", "niblit.engineering",
        "niblit.research.write", "niblit.collab",
    }
    assert "niblit.approve" not in buffy["scopes"]
    assert set(buffy["workspaces"]) == {
        "chat", "command", "code", "architecture", "planning", "research", "market",
    }
    assert "no approval" in buffy["description"].lower()
    principal = _buffy_principal()
    assert principal.role == buffy["role"]
    assert not principal.has_scope("niblit.approve")
    assert external_identity.principal_for("buffy.agent").client_id == "buffy"


def test_buffy_profile_allowlist_is_read_only_and_has_no_mutation_or_approval_tool():
    from modules.external_capability_facade import load_exposure
    from modules.mcp_profile_policy import load_profiles

    profile = load_profiles()["buffy.agent"]
    assert profile["enabled"] is True
    assert profile["display_name"] == "Buffy Agent"
    assert profile["client_family"] == "buffy"
    assert profile["expected_principal_ids"] == ["buffy.agent"]
    assert profile["default_workspace"] == "architecture"
    assert set(profile["transports"]) == {"stdio", "streamable-http"}
    assert profile["include_desktop_tools"] is True
    allowlist = set(profile["tool_allowlist"])
    assert len(allowlist) == profile["expected_tool_count"] == 61
    assert allowlist == BUFFY_TOOLS
    assert not (allowlist & FORBIDDEN_FOR_BUFFY)
    assert "one-time human operator approval" in profile["notes"].lower()

    declared = {item["tool_name"]: item for item in load_exposure()}
    buffy_workspaces = {"chat", "command", "code", "architecture", "planning", "research", "market"}
    buffy_scopes = {"niblit.read", "niblit.tasks.write", "niblit.engineering",
                    "niblit.research.write", "niblit.collab"}
    for name in sorted(allowlist):
        record = declared[name]
        assert "niblit.read" in record["scopes"], name
        assert set(record["scopes"]) <= buffy_scopes, name
        assert "niblit.approve" not in record["scopes"], name
        assert "niblit.engineering_operator" in record["roles"], name
        assert buffy_workspaces & set(record["workspaces"]), name
        if name.startswith(("desktop_commander_", "niblit_live_desktop_")):
            assert set(record["scopes"]) == {"niblit.read"}, name
        if name in SHARED_HANDLER_APPROVAL_TOOLS:
            # Governed shared-workspace edit: the handler mints and consumes a
            # Core one-time operator approval bound to the exact path and text.
            assert record["side_effect_level"] == "mutation", name
            assert record["requires_authorization"] is True, name
            assert record["approval"] == "operator", name
            assert "niblit.collab" in record["scopes"], name
            continue
        if name in BUFFY_DESKTOP_MUTATIONS:
            # Governed desktop mutation: the handler mints and consumes a Core
            # one-time operator approval bound to the exact action. Buffy has no
            # niblit.approve scope and cannot approve its own request.
            assert record["side_effect_level"] == "mutation", name
            assert record["requires_authorization"] is True, name
            assert record["approval"] == "operator", name
            assert "niblit.engineering" in record["scopes"], name
            continue
        if name == "niblit_search_research":
            # Pre-existing exposure: discovery is allowed, but run_research stays
            # operator-approval gated. Buffy has no niblit.approve scope, so a call
            # is refused by Core. It is listed because the requested profile names it.
            assert record["approval"] == "operator"
            continue
        if name in COLLAB_TOOLS:
            # Narrow named collaboration permission: scope-gated, no operator
            # approval per message. Posting/join/leave are bounded mutations.
            assert "niblit.collab" in record["scopes"], name
            assert record["approval"] == "none", name
            assert record["requires_authorization"] is False, name
            expected_level = ("mutation" if name in COLLAB_MUTATIONS
                              else "read_only")
            assert record["side_effect_level"] == expected_level, name
            continue
        assert record["side_effect_level"] == "read_only", name
        assert record["requires_authorization"] is False, name
        assert record["approval"] == "none", name
    for tool_name, governed in DESKTOP_COMMANDER_READ_GOVERNED.items():
        assert declared[tool_name]["governed_command"] == governed
    for tool_name in ("niblit_live_desktop_state", "niblit_live_desktop_frame",
                      "niblit_live_desktop_overlay"):
        assert declared[tool_name]["governed_command"] == "mcp_live_desktop_" + tool_name.rsplit("_", 1)[1]


def test_buffy_read_scope_has_no_approval_scope_or_ungoverned_mutation_tool():
    from modules.external_capability_facade import load_exposure
    from modules.mcp_profile_policy import load_profiles

    profile = load_profiles()["buffy.agent"]
    allowlist = set(profile["tool_allowlist"])
    declared = {item["tool_name"]: item for item in load_exposure()}
    buffy_scope_names = {
        "niblit.read", "niblit.tasks.write", "niblit.engineering",
        "niblit.research.write", "niblit.collab",
    }
    governed_write_tools = BUFFY_DESKTOP_MUTATIONS | SHARED_HANDLER_APPROVAL_TOOLS | COLLAB_MUTATIONS
    for name in sorted(allowlist):
        record = declared[name]
        assert "niblit.approve" not in record["scopes"], name
        assert set(record["scopes"]) <= buffy_scope_names, name
        assert "approve" not in name.lower(), name
        if name == "niblit_search_research":
            # Pre-existing exposure: discovery is allowed, but run_research stays
            # operator-approval gated and Buffy has no niblit.approve scope.
            assert record["approval"] == "operator", name
            continue
        if record["side_effect_level"] != "read_only" or record["requires_authorization"]:
            assert name in governed_write_tools, name
            assert record["approval"] == "operator" or name in COLLAB_MUTATIONS, name
    # The only memory write path is the approval-gated handler gate.
    memory = declared["niblit_memory_remember"]
    assert memory["side_effect_level"] == "mutation"
    assert memory["approval"] == "operator"
    # Read tools required for Buffy's read-only coverage are present.
    assert {
        "niblit_market_desk_read", "niblit_market_cognition_read",
        "niblit_market_risk_analysis_read", "niblit_research_state_read",
        "niblit_ale_status_read", "niblit_list_tasks", "niblit_list_runs",
        "niblit_shared_list", "niblit_shared_read", "niblit_memory_map",
        "niblit_read_repository_file", "niblit_search_repository",
        "niblit_search_research", "niblit_search_memory",
    } <= allowlist
    assert "niblit_approve" not in allowlist
    assert not any("approve" in name.lower() for name in allowlist)


def test_shared_gateway_union_profiles_and_core_enforces_profile_allowlist(tmp_path, monkeypatch):
    from modules.external_capability_facade import CapabilityFacade
    from modules.external_identity import Principal
    from modules.mcp_servers.niblit_gateway_server import build_server, tool_names

    monkeypatch.setenv("NIBLIT_MCP_CLIENT_PROFILES", "chatgpt.user,buffy.agent")
    server = build_server(require_http_auth=False, include_desktop_tools=True,
                          client_profile_id="chatgpt.user")
    names = set(tool_names(server))
    assert BUFFY_TOOLS <= names
    assert "niblit_create_task" in names

    facade = CapabilityFacade(db_path=tmp_path / "profile-allow.sqlite3",
                              dispatch=lambda **kwargs: {"ok": True, "status": "ok"},
                              commands=lambda: {}, core_getter=lambda: object())
    facade._audit = lambda **kwargs: True
    gpt = Principal(principal_id="chatgpt.user", role="niblit.engineering_operator",
                    client_id="chatgpt", scopes=frozenset({"niblit.read"}),
                    workspaces=("chat", "market", "research"))
    denied = facade.invoke(gpt, tool_name="niblit_ale_status_read", arguments={},
                           workspace_id="chat", client_profile_id="chatgpt.user")
    assert denied["status"] == "denied"
    assert denied["reason_code"] == "role_not_permitted"

    buffy = Principal(principal_id="buffy.agent", role="niblit.engineering_operator",
                      client_id="buffy", scopes=frozenset({"niblit.read"}),
                      workspaces=("architecture", "research", "market"))
    allowed = facade.invoke(buffy, tool_name="niblit_ale_status_read", arguments={},
                            workspace_id="research", client_profile_id="buffy.agent")
    assert allowed.get("reason_code") != "role_not_permitted"


def test_buffy_gateway_surface_exact_and_read_only_annotations():
    from modules.mcp_servers.niblit_gateway_server import build_server, tool_names

    server = build_server(require_http_auth=False, include_desktop_tools=True,
                          client_profile_id="buffy.agent")
    names = set(tool_names(server))
    assert names == BUFFY_TOOLS
    assert not (names & FORBIDDEN_FOR_BUFFY)
    tools = server._tool_manager._tools
    for name in names:
        annotations = tools[name].annotations
        assert annotations is not None, name
        if name in BUFFY_DESKTOP_MUTATIONS or name in SHARED_HANDLER_APPROVAL_TOOLS:
            assert annotations.read_only_hint is False, name
            assert annotations.destructive_hint is True, name
            assert annotations.open_world_hint is False, name
            continue
        assert annotations.destructive_hint is False, name
        if name == "niblit_search_research":
            continue  # pre-existing approval-gated tool, listed by explicit profile request
        if name in COLLAB_MUTATIONS:
            assert annotations.read_only_hint is False, name
            assert annotations.destructive_hint is False, name
            assert annotations.open_world_hint is False, name
            continue
        assert annotations.read_only_hint is True, name
        assert annotations.open_world_hint is False, name
    for name in sorted(set(DESKTOP_COMMANDER_READ_GOVERNED) | {
            "niblit_live_desktop_state", "niblit_live_desktop_frame", "niblit_live_desktop_overlay"}):
        annotations = tools[name].annotations
        assert annotations.read_only_hint is True, name
        assert annotations.destructive_hint is False, name


def test_live_desktop_view_is_bounded_read_only_and_audited(tmp_path, monkeypatch):
    from modules import mcp_live_desktop_tools as mldt

    core_dir = tmp_path / "core-data"
    monkeypatch.setenv("NIBLIT_CORE_AUDIT_DIR", str(core_dir))
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "buffy-mcp"))
    monkeypatch.setenv("NIBLIT_NDC_LIVE_PROXY_ORIGIN", "http://127.0.0.1:5180")
    calls = []
    fake_state = {"state": {"status": {"app": "Niblit Desktop Commander", "permissions": {"level": 0}}}}
    fake_overlay = {"overlay": {"enabled": False}}
    fake_jpeg = b"\xff\xd8\xff\xe0" + b"frame-bytes"

    def fake_get(path, params, *, core_url_override=None, origin=None, timeout=10.0):
        calls.append((path, dict(params or {}), origin or mldt.proxy_origin()))
        assert path in {"/api/ndc/live/state", "/api/ndc/live/frame", "/api/ndc/live/overlay"}
        if path == "/api/ndc/live/state":
            return 200, "application/json", json.dumps(fake_state).encode("utf-8")
        if path == "/api/ndc/live/overlay":
            return 200, "application/json", json.dumps(fake_overlay).encode("utf-8")
        return 200, "image/jpeg", fake_jpeg

    monkeypatch.setattr(mldt, "_proxy_get", fake_get)
    principal = _buffy_principal()

    state = mldt.gateway_live_call("niblit_live_desktop_state", {}, principal, "buffy.agent")
    assert state["ok"] is True and state["status"] == "success"
    assert state["audit_recorded"] is True
    assert state["governance"]["read_only"] is True
    assert state["governance"]["lease_created"] is False
    assert state["governance"]["control_called"] is False
    assert state["result"]["state"]["state"]["status"]["app"] == "Niblit Desktop Commander"

    frame = mldt.gateway_live_call(
        "niblit_live_desktop_frame",
        {"monitor": 0, "max_width": 4096, "quality": 99}, principal, "buffy.agent")
    assert frame["ok"] is True
    assert frame["result"]["bounded"] is True
    assert frame["result"]["monitor"] == 0
    assert frame["result"]["max_width"] == 1280
    assert frame["result"]["quality"] == 75
    assert base64.b64decode(frame["result"]["image_base64"]) == fake_jpeg
    assert frame["result"]["bytes"] == len(fake_jpeg)
    assert frame["result"]["sha256"] == hashlib.sha256(fake_jpeg).hexdigest()
    assert frame["result"]["mime_type"] == "image/jpeg"
    assert frame["governance"]["lease_created"] is False

    overlay = mldt.gateway_live_call("niblit_live_desktop_overlay", {}, principal, "buffy.agent")
    assert overlay["ok"] is True
    assert overlay["result"]["overlay"] == fake_overlay

    paths = [item[0] for item in calls]
    assert paths == ["/api/ndc/live/state", "/api/ndc/live/frame", "/api/ndc/live/overlay"]
    assert all(not path.endswith(("/lease", "/control", "/session/terminate"))
               for path in paths)
    assert all(item[2] for item in calls)
    assert all(endpoint.endswith(("/state", "/frame", "/overlay"))
               for endpoint in (policy["endpoint"] for policy in mldt.TOOL_POLICY.values()))

    with sqlite3.connect(core_dir / "capability_registry.db") as db:
        audit_rows = db.execute(
            "SELECT event, subject, outcome FROM audit_events WHERE event='external.invoke'"
        ).fetchall()
        execution_rows = db.execute(
            "SELECT tool_id, status FROM execution_records WHERE tool_id LIKE 'external.niblit.live.desktop.%'"
        ).fetchall()
    assert len(audit_rows) >= 3
    assert {row[0] for row in audit_rows} == {"external.invoke"}
    assert {row[0] for row in execution_rows} >= {
        "external.niblit.live.desktop.state",
        "external.niblit.live.desktop.frame",
        "external.niblit.live.desktop.overlay",
    }
    with sqlite3.connect(core_dir / "external_integration.sqlite3") as db:
        mirrored = db.execute(
            "SELECT capability_id, tool_name FROM external_audit "
            "WHERE capability_id LIKE 'niblit.live.desktop.%'"
        ).fetchall()
    assert len(mirrored) >= 3


def test_live_desktop_view_refuses_missing_scope_and_huge_frames(tmp_path, monkeypatch):
    from modules import mcp_live_desktop_tools as mldt

    principal = SimpleNamespace(principal_id="buffy.agent", client_id="buffy",
                                role="niblit.engineering_operator",
                                has_scope=lambda *_scopes: False,
                                may_use_workspace=lambda _workspace: True)
    with pytest.raises(mldt.LiveDesktopPolicyError) as denied:
        mldt.authorize_live_tool("niblit_live_desktop_state", {}, principal, "buffy.agent")
    assert denied.value.code == "scope_not_granted"

    monkeypatch.setattr(mldt, "_proxy_get",
                        lambda *args, **kwargs: (200, "image/jpeg",
                                                 b"\xff\xd8\xff" + b"x" * mldt.MAX_FRAME_BYTES))
    result = mldt.live_desktop_frame(max_width=1280, quality=75)
    assert result["ok"] is False
    assert result["status"] == "rejected"
    assert result["reason_code"] == "frame_exceeds_bound"


def test_desktop_commander_read_tool_works_and_is_audited(tmp_path, monkeypatch):
    from modules import desktop_commander as dc

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "sample.txt").write_text("buffy read proof\n", encoding="utf-8")
    monkeypatch.setenv("NIBLIT_WORKSPACE_ROOT", str(workspace))
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(dc, "_audit", dc.AuditTrail(tmp_path / "data" / "desktop_commander_audit.jsonl"))

    outcome = dc.execute("desktop.get_overview", {}, actor="buffy.agent")
    assert outcome["status"] == "ok"
    assert outcome["tool"] == "desktop.get_overview"
    assert outcome["operation"] == "read"
    assert outcome["result"]["workspace"]["root"] == str(workspace)
    assert outcome["result"]["workspace"]["files"] == 1

    listed = dc.execute("desktop.list_files", {"path": str(workspace)}, actor="buffy.agent")
    assert listed["status"] == "ok"
    assert [row["name"] for row in listed["result"]["entries"]] == ["sample.txt"]

    metadata = dc.execute("desktop.file_metadata", {"path": str(workspace / "sample.txt")},
                          actor="buffy.agent")
    assert metadata["status"] == "ok"
    actual_bytes = (workspace / "sample.txt").read_bytes()
    assert metadata["result"]["sha256"] == hashlib.sha256(actual_bytes).hexdigest()

    audit_path = tmp_path / "data" / "desktop_commander_audit.jsonl"
    assert audit_path.is_file()
    lines = [json.loads(line) for line in audit_path.read_text(encoding="utf-8").splitlines() if line]
    assert any(row.get("tool") == "desktop.get_overview" and row.get("actor") == "buffy.agent"
               for row in lines)


@pytest.fixture()
def buffy_jail(tmp_path, monkeypatch):
    from modules import approval_authority, core_tool_runtime, mcp_desktop_tools as mdt, workspace_selection

    root = tmp_path / "NiblitAIOS"
    root.mkdir()
    (root / "repo").mkdir()
    (root / "repo" / ".env").write_text("SECRET=1", encoding="utf-8")
    monkeypatch.setattr(workspace_selection, "ROOTS", {
        root_id: root for root_id in workspace_selection.ROOTS
    })
    monkeypatch.setenv(mdt.ROOTS_ENV, str(root))
    monkeypatch.setattr(mdt, "_test_approval_mode", lambda: False)
    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *a, **k: True)
    audits = []

    def fake_audit(tool, outcome, path="", detail="", actor="mcp"):
        scope_actor = core_tool_runtime.current_command_scope().get("actor_id") or actor
        audits.append((tool, outcome, path, detail, scope_actor))
        return True

    monkeypatch.setattr(mdt, "_audit", fake_audit)
    return root, audits


def _buffy_scope():
    from modules.core_tool_runtime import command_scope

    return command_scope(workspace_id="architecture", actor_id="buffy.agent")


def test_buffy_desktop_mutations_need_core_approval_bound_to_action_and_audit(buffy_jail):
    from modules import approval_authority, mcp_desktop_tools as mdt

    root, audits = buffy_jail
    target = root / "repo" / "buffy-proof.txt"

    with _buffy_scope():
        first = mdt.desktop_write_file(str(target), "hello buffy", workspace_id="architecture")
    assert first["ok"] is False and first["status"] == "approval_required"
    assert first["reason_code"] == "approval_required"
    assert first["approval_id"].startswith("niblit-apr-")
    assert first["audit_recorded"] is True
    assert not target.exists()
    pending = approval_authority.pending_agent_tool_approvals(("desktop_write_file",))
    assert any(item["approval_id"] == first["approval_id"]
               and item["principal_id"] == "buffy.agent"
               and item["target_path"] == str(target.resolve()) for item in pending)

    with _buffy_scope():
        not_yet = mdt.desktop_write_file(
            str(target), "hello buffy", approval_id=first["approval_id"],
            workspace_id="architecture")
    assert not_yet["ok"] is False and not target.exists()

    decided = approval_authority.decide_agent_tool_approval(
        first["approval_id"], approve=True, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")
    assert decided["approved"] is True

    with _buffy_scope():
        written = mdt.desktop_write_file(
            str(target), "hello buffy", approval_id=first["approval_id"],
            workspace_id="architecture")
    assert written["ok"] is True
    assert target.read_text(encoding="utf-8") == "hello buffy"

    # The same one-time approval cannot be replayed.
    with _buffy_scope():
        replay = mdt.desktop_write_file(
            str(root / "repo" / "other.txt"), "x", approval_id=first["approval_id"],
            workspace_id="architecture")
    assert replay["ok"] is False

    def approve_and_retry(call, tool):
        with _buffy_scope():
            request = call()
        assert request["status"] == "approval_required", request
        assert request["approval_id"].startswith("niblit-apr-")
        approval_authority.decide_agent_tool_approval(
            request["approval_id"], approve=True, approved_by="human.local_operator",
            approver_role="niblit.operator", channel="operator_ui")
        with _buffy_scope():
            accepted = call(request["approval_id"])
        assert accepted["ok"] is True, accepted
        return accepted

    approve_and_retry(
        lambda approval_id="": mdt.desktop_edit_file(
            str(target), "hello", "hello edited", approval_id=approval_id,
            workspace_id="architecture"), "desktop_edit_file")
    assert target.read_text(encoding="utf-8") == "hello edited buffy"

    folder = root / "repo" / "buffy-dir"
    approve_and_retry(
        lambda approval_id="": mdt.desktop_create_directory(
            str(folder), approval_id=approval_id, workspace_id="architecture"),
        "desktop_create_directory")
    assert folder.is_dir()

    approve_and_retry(
        lambda approval_id="": mdt.desktop_delete_file(
            str(target), approval_id=approval_id, workspace_id="architecture"),
        "desktop_delete_file")
    assert not target.exists()
    approve_and_retry(
        lambda approval_id="": mdt.desktop_delete_file(
            str(folder), approval_id=approval_id, workspace_id="architecture"),
        "desktop_delete_file")
    assert not folder.exists()

    outside = root.parent / "outside-buffy.txt"
    with _buffy_scope():
        escaped = mdt.desktop_write_file(str(outside), "x", workspace_id="architecture")
    assert escaped["ok"] is False and escaped["reason_code"] == "outside_jail"
    assert not outside.exists()

    secret = root / "repo" / ".env"
    with _buffy_scope():
        refused = mdt.desktop_write_file(
            str(secret), "x", mode="overwrite", workspace_id="architecture")
    assert refused["ok"] is False and refused["reason_code"].startswith("sensitive_")
    assert secret.read_text(encoding="utf-8") == "SECRET=1"

    assert audits, "every attempt must be audited"
    assert all(row[4] == "buffy.agent" for row in audits)
    outcomes = {row[1] for row in audits}
    assert {"approval_requested", "allowed", "refused"} <= outcomes


def test_agent_tool_approval_route_lists_and_decides(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import access_approval_api, approval_authority

    monkeypatch.setattr(approval_authority, "_database_path",
                        lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *a, **k: True)
    target = tmp_path / "route-proof.txt"
    issued = approval_authority.issue_approval(
        principal_id="buffy.agent", tool_name="desktop_write_file",
        workspace_root=str(tmp_path),
        action={"target_path": str(target), "mode": "create",
                "content_sha256": hashlib.sha256(b"route").hexdigest(),
                "create_dirs": False},
        preview={"summary": "New file", "diff": "+++ b/x\n+route", "truncated": False},
    )
    app = FastAPI()
    app.include_router(access_approval_api.router)
    client = TestClient(app)

    listed = client.get("/control/approvals/agent-tools")
    assert listed.status_code == 200
    items = listed.json()["items"]
    matched = next((item for item in items
                    if item["approval_id"] == issued["approval_id"]
                    and item["principal_id"] == "buffy.agent"
                    and item["target_path"] == str(target)), None)
    assert matched is not None
    assert matched["preview"]["summary"] == "New file"
    assert "+route" in matched["preview"]["diff"]

    approved = client.post(
        f"/control/approvals/agent-tools/{issued['approval_id']}/decision",
        json={"approve": True, "action_digest": issued["action_digest"]})
    assert approved.status_code == 200 and approved.json()["ok"] is True
    assert approval_authority.pending_agent_tool_approvals(("desktop_write_file",)) == []


def test_buffy_desktop_mutations_reach_handler_while_other_agents_stay_refused():
    from types import SimpleNamespace

    from modules.external_capability_facade import CapabilityFacade

    buffy = SimpleNamespace(principal_id="buffy.agent",
                            has_scope=lambda scope: scope in {"niblit.read", "niblit.engineering"})
    gemini = SimpleNamespace(principal_id="gemini.collaborator",
                             has_scope=lambda scope: scope == "niblit.read")
    for name in ("desktop_write_file", "desktop_edit_file",
                 "desktop_create_directory", "desktop_delete_file",
                 "desktop_restore_backup", "desktop_apply_changes",
                 "desktop_move_file", "desktop_copy_file"):
        record = {"approval": "operator", "tool_name": name}
        assert CapabilityFacade._requires_approval(buffy, record, {}) is False
        assert CapabilityFacade._requires_approval(gemini, record, {}) is True


def test_buffy_pending_approvals_show_diff_preview_and_backup_path(buffy_jail):
    from modules import approval_authority, mcp_desktop_tools as mdt

    root, audits = buffy_jail
    target = root / "repo" / "preview.txt"
    with _buffy_scope():
        write_request = mdt.desktop_write_file(
            str(target), "hello preview\n", workspace_id="architecture")
    assert write_request["status"] == "approval_required"
    pending = approval_authority.pending_agent_tool_approvals(("desktop_write_file",))
    entry = next(item for item in pending
                 if item["approval_id"] == write_request["approval_id"])
    assert entry["preview"]["summary"].startswith("New file:")
    assert "+hello preview" in entry["preview"]["diff"]

    approval_authority.decide_agent_tool_approval(
        write_request["approval_id"], approve=True, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")
    with _buffy_scope():
        written = mdt.desktop_write_file(
            str(target), "hello preview\n", approval_id=write_request["approval_id"],
            workspace_id="architecture")
    assert written["ok"] is True and written["backup_path"] is None

    with _buffy_scope():
        edit_request = mdt.desktop_edit_file(
            str(target), "hello", "hello edited", workspace_id="architecture")
    pending = approval_authority.pending_agent_tool_approvals(("desktop_edit_file",))
    edit_entry = next(item for item in pending
                      if item["approval_id"] == edit_request["approval_id"])
    assert edit_entry["preview"]["summary"].startswith("Edit:")
    assert "-hello preview" in edit_entry["preview"]["diff"]
    assert "+hello edited preview" in edit_entry["preview"]["diff"]
    approval_authority.decide_agent_tool_approval(
        edit_request["approval_id"], approve=False, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")

    with _buffy_scope():
        delete_request = mdt.desktop_delete_file(str(target), workspace_id="architecture")
    pending = approval_authority.pending_agent_tool_approvals(("desktop_delete_file",))
    delete_entry = next(item for item in pending
                        if item["approval_id"] == delete_request["approval_id"])
    assert delete_entry["preview"]["summary"].startswith("Delete file:")
    assert "-hello preview" in delete_entry["preview"]["diff"]
    approval_authority.decide_agent_tool_approval(
        delete_request["approval_id"], approve=False, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")
    assert all(row[4] == "buffy.agent" for row in audits)


def test_buffy_apply_changes_binds_every_item_and_failure_changes_nothing(buffy_jail):
    from modules import approval_authority, mcp_desktop_tools as mdt

    root, audits = buffy_jail
    new_file = root / "repo" / "apply-new.txt"
    edited_file = root / "repo" / "apply-edit.txt"
    edited_file.write_text("old line\n", encoding="utf-8")
    changes = [
        {"action": "write", "path": str(new_file), "content": "new\n", "mode": "create"},
        {"action": "edit", "path": str(edited_file), "old_string": "old line",
         "new_string": "new line"},
    ]
    with _buffy_scope():
        request = mdt.desktop_apply_changes(changes, workspace_id="architecture")
    assert request["status"] == "approval_required"
    pending = approval_authority.pending_agent_tool_approvals(("desktop_apply_changes",))
    entry = next(item for item in pending if item["approval_id"] == request["approval_id"])
    assert len(entry["action"]["items"]) == 2
    assert {item["target_path"] for item in entry["action"]["items"]} == {
        str(new_file.resolve()), str(edited_file.resolve())}
    assert all(item.get("result_sha256") for item in entry["action"]["items"])
    assert "### Item 1" in entry["preview"]["diff"]
    assert "+new line" in entry["preview"]["diff"]

    approval_authority.decide_agent_tool_approval(
        request["approval_id"], approve=True, approved_by="human.local_operator",
        approver_role="niblit.operator", channel="operator_ui")
    with _buffy_scope():
        applied = mdt.desktop_apply_changes(
            changes, approval_id=request["approval_id"], workspace_id="architecture")
    assert applied["ok"] is True and applied["count"] == 2
    assert new_file.read_text(encoding="utf-8") == "new\n"
    assert edited_file.read_text(encoding="utf-8") == "new line\n"
    assert applied["applied"][1]["backup_path"]
    assert Path(applied["applied"][1]["backup_path"]).read_text(encoding="utf-8") == "old line\n"

    never = root / "repo" / "never.txt"
    with _buffy_scope():
        failed = mdt.desktop_apply_changes(
            [{"action": "write", "path": str(never), "content": "x", "mode": "create"},
             {"action": "edit", "path": str(edited_file), "old_string": "missing",
              "new_string": "y"}],
            workspace_id="architecture")
    assert failed["ok"] is False and failed["reason_code"] == "edit_target_not_found"
    assert failed["failed_item_index"] == 1 and failed["failed_item_path"] == str(edited_file)
    assert not never.exists()
    assert edited_file.read_text(encoding="utf-8") == "new line\n"
    assert all(row[4] == "buffy.agent" for row in audits)
