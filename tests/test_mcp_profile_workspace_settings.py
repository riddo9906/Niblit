from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from modules import mcp_profile_policy, workspace_selection


def test_gemini_profile_is_exactly_legacy_18_tool_surface():
    profile = mcp_profile_policy.get_profile("gemini.collaborator")
    assert profile["expected_tool_count"] == 18
    assert len(profile["tool_allowlist"]) == 18
    assert all(name.startswith("niblit_") for name in profile["tool_allowlist"])
    assert "bountyforge_doctor" not in profile["tool_allowlist"]
    assert "bountyforge_ledger_status" not in profile["tool_allowlist"]
    assert not {"desktop_write_file", "desktop_run_bounded_command"} & set(profile["tool_allowlist"])


def test_profile_tool_filter_is_exact_and_fail_closed():
    tools = {name: object() for name in (
        "niblit_system_status", "niblit_list_capabilities", "bountyforge_doctor")}
    server = SimpleNamespace(_tool_manager=SimpleNamespace(_tools=tools))
    result = mcp_profile_policy.apply_client_profile(server, "test.profile",
        path=_profile_file(tmp_path=None, tools=["niblit_system_status"], enabled=True))
    assert result["tool_count"] == 1
    assert set(tools) == {"niblit_system_status"}


def _profile_file(tmp_path, tools, enabled=True):
    import tempfile
    from pathlib import Path

    path = Path(tempfile.gettempdir()) / "niblit-profile-test.json"
    path.write_text(json.dumps({"contract":"niblit.mcp-client-profiles/1","profiles":{
        "test.profile":{"enabled":enabled,"expected_tool_count":len(tools),
        "tool_allowlist":tools}}}), encoding="utf-8")
    return path


def test_profile_unknown_requested_tool_fails_closed():
    tools = {"niblit_system_status": object()}
    server = SimpleNamespace(_tool_manager=SimpleNamespace(_tools=tools))
    path = _profile_file(None, ["niblit_system_status", "niblit_missing"])
    with pytest.raises(mcp_profile_policy.ClientProfileError, match="profile_tools_unavailable"):
        mcp_profile_policy.apply_client_profile(server, "test.profile", path=path)


def test_disabled_profile_cannot_be_activated():
    path = _profile_file(None, ["niblit_system_status"], enabled=False)
    with pytest.raises(mcp_profile_policy.ClientProfileError, match="client_profile_disabled"):
        mcp_profile_policy.get_profile("test.profile", path=path)


def test_all_enabled_profiles_have_count_consistent_allowlists():
    profiles = mcp_profile_policy.load_profiles()
    for profile_id, profile in profiles.items():
        assert profile["expected_tool_count"] == len(profile["tool_allowlist"]), profile_id


def test_workspace_selection_precedence_explicit_then_session_then_client_then_persisted():
    settings = workspace_selection.default_settings()
    chosen = workspace_selection.resolve_workspace_selection(
        settings,
        explicit_workspace_id="research",
        session_default_workspace="planning",
        client_profile_default_workspace="architecture",
        explicit_root_id="niblit-cloud",
        session_default_root_id="niblit-lean",
        profile_allowed_root_ids=list(workspace_selection.ROOTS),
        principal_allowed_root_ids=list(workspace_selection.ROOTS),
    )
    assert chosen["workspace_id"] == "research"
    assert chosen["workspace_source"] == "explicit_step_or_tool"
    assert chosen["root_id"] == "niblit-cloud"
    assert chosen["root_source"] == "explicit_step_or_tool"


def test_workspace_selection_uses_session_then_client_then_persisted_then_fallback():
    settings = workspace_selection.default_settings()
    session = workspace_selection.resolve_workspace_selection(
        settings, session_default_workspace="planning")
    client = workspace_selection.resolve_workspace_selection(
        settings, client_profile_default_workspace="architecture")
    persisted = workspace_selection.resolve_workspace_selection(settings)
    assert (session["workspace_id"], session["workspace_source"]) == ("planning", "session_default")
    assert (client["workspace_id"], client["workspace_source"]) == ("architecture", "client_profile_default")
    assert (persisted["workspace_id"], persisted["workspace_source"]) == ("code", "persisted_default")


def test_unknown_workspace_and_unpinned_root_are_refused():
    settings = workspace_selection.default_settings()
    with pytest.raises(workspace_selection.WorkspaceSelectionError, match="workspace_not_allowed"):
        workspace_selection.resolve_workspace_selection(settings, explicit_workspace_id="root")
    with pytest.raises(workspace_selection.WorkspaceSelectionError, match="workspace_root_not_permitted"):
        workspace_selection.resolve_workspace_selection(
            settings, explicit_root_id="niblit-cloud",
            profile_allowed_root_ids=["niblit-core"])


def test_workspace_path_traversal_is_refused():
    with pytest.raises(workspace_selection.WorkspaceSelectionError, match="workspace_path_outside_root"):
        workspace_selection.resolve_workspace_path("niblit-core", "..\\..\\secrets\\x.txt")


def test_workspace_path_is_confined_to_selected_root():
    path = workspace_selection.resolve_workspace_path("niblit-core", "modules\\server.py")
    assert path == workspace_selection.ROOTS["niblit-core"] / "modules" / "server.py"


def test_settings_round_trip_is_atomic_and_validated(tmp_path):
    path = tmp_path / "workspace-selection.json"
    settings = workspace_selection.default_settings()
    saved = workspace_selection.save_workspace_settings(settings, path)
    loaded = workspace_selection.load_workspace_settings(path)
    assert saved == loaded
    assert not list(tmp_path.glob("*.tmp"))


def test_invalid_command_profile_is_refused():
    settings = workspace_selection.default_settings()
    settings["allowed_command_profiles_by_workspace"]["code"].append("powershell")
    with pytest.raises(workspace_selection.WorkspaceSelectionError, match="workspace_command_policy_invalid"):
        workspace_selection.validate_settings(settings)


def test_dirty_tree_preservation_cannot_be_disabled():
    settings = workspace_selection.default_settings()
    settings["dirty_tree_policy"]["preserve_untracked"] = False
    with pytest.raises(workspace_selection.WorkspaceSelectionError, match="dirty_tree_policy_must_preserve"):
        workspace_selection.validate_settings(settings)


def test_gateway_builds_gemini_18_gpt_20_and_freebuff_engineering_27():
    from modules.mcp_servers.niblit_gateway_server import build_server, tool_names

    gemini = build_server(require_http_auth=False, include_desktop_tools=False,
                          client_profile_id="gemini.collaborator")
    gpt = build_server(require_http_auth=False, include_desktop_tools=False,
                       client_profile_id="chatgpt.user")
    engineering = build_server(require_http_auth=False, include_desktop_tools=True,
                                client_profile_id="freebuff.engineering_operator")
    assert len(tool_names(gemini)) == 18
    assert len(tool_names(gpt)) == 20
    assert len(tool_names(engineering)) == 27
    assert "desktop_write_file" not in tool_names(gemini)
    assert "bountyforge_doctor" not in tool_names(gemini)
    assert "desktop_write_file" in tool_names(engineering)


def test_gateway_exposes_read_only_resources_and_governed_prompts():
    import asyncio
    from modules.mcp_servers.niblit_gateway_server import build_server

    server = build_server(require_http_auth=False, include_desktop_tools=False,
                          client_profile_id="gemini.collaborator")
    resources = asyncio.run(server.list_resources())
    prompts = asyncio.run(server.list_prompts())
    resource_uris = {str(item.uri) for item in resources}
    prompt_names = {item.name for item in prompts}
    assert resource_uris == {
        "niblit://governance/client-profiles",
        "niblit://governance/workspace-policy",
        "niblit://governance/memory-ownership",
    }
    assert prompt_names == {
        "governed_multi_agent_handoff",
        "bountyforge_evidence_to_package",
    }
    memory = asyncio.run(server.read_resource("niblit://governance/memory-ownership"))
    assert "dimension" in memory[0].content and "384" in memory[0].content
    prompt = asyncio.run(server.get_prompt("governed_multi_agent_handoff", {
        "goal": "inspect baseline", "workspace_id": "code",
        "repository_id": "niblit-core", "acceptance_criteria": "tests pass",
    }))
    assert "preserve all uncommitted and untracked work" in prompt.messages[0].content.text


def test_command_profiles_are_intersected_by_role_and_workspace():
    settings = workspace_selection.default_settings()
    assert workspace_selection.command_profile_allowed(
        settings, "niblit.engineering_operator", "code", "git_status")
    assert workspace_selection.command_profile_allowed(
        settings, "niblit.engineering_operator", "research", "rg")
    assert not workspace_selection.command_profile_allowed(
        settings, "niblit.engineering_operator", "research", "pytest")
    assert not workspace_selection.command_profile_allowed(
        settings, "niblit.external_agent", "code", "rg")
    assert not workspace_selection.command_profile_allowed(
        settings, "unknown.role", "command", "python_script")


def test_core_facade_binds_configured_client_profile_to_verified_principal(tmp_path):
    from pathlib import Path
    from modules.external_capability_facade import CapabilityFacade
    from modules.external_identity import Principal

    facade = CapabilityFacade(
        exposure_path=Path("config/external_exposure.json"),
        db_path=tmp_path / "profile-binding.sqlite3",
        commands=lambda: {},
    )
    facade._audit = lambda **kwargs: True
    wrong_principal = Principal(
        principal_id="freebuff.agent",
        role="niblit.external_agent",
        client_id="freebuff",
        scopes=frozenset({"niblit.read"}),
        workspaces=("chat", "research", "architecture"),
    )
    result = facade.invoke(
        wrong_principal, tool_name="niblit_system_status", arguments={},
        workspace_id="chat", client_profile_id="gemini.collaborator",
    )
    assert result["status"] == "denied"
    assert result["reason_code"] == "role_not_permitted"
    assert result["audit_recorded"] is True


def test_handler_approval_id_does_not_replace_core_operator_scope():
    from types import SimpleNamespace
    from modules.external_capability_facade import CapabilityFacade

    non_operator = SimpleNamespace(has_scope=lambda scope: False)
    operator = SimpleNamespace(has_scope=lambda scope: scope == "niblit.approve")
    desktop_write = {"approval": "operator", "tool_name": "desktop_write_file"}
    assert CapabilityFacade._requires_approval(non_operator, desktop_write, {})
    assert CapabilityFacade._requires_approval(
        non_operator, desktop_write, {"approval_id": "operator-issued-one-time-id"})
    assert not CapabilityFacade._requires_approval(operator, desktop_write, {})


def test_new_mcp_workspace_and_memory_skills_are_discoverable():
    from pathlib import Path
    from modules.agent_skill_registry import SkillRegistry

    registry = SkillRegistry(roots=[Path("skills")])
    names = {item["name"] for item in registry.discover(refresh=True)}
    assert "Multi-agent MCP routing and governance" in names
    assert "Designated workspace desktop engineering" in names
    assert "Niblit memory and RAG provenance" in names


def test_persisted_workspace_roots_bind_research_to_cloud_and_market_to_lean():
    settings = workspace_selection.default_settings()
    research = workspace_selection.resolve_workspace_selection(
        settings, explicit_workspace_id="research")
    market = workspace_selection.resolve_workspace_selection(
        settings, explicit_workspace_id="market")
    assert research["root_id"] == "niblit-cloud"
    assert market["root_id"] == "niblit-lean"
