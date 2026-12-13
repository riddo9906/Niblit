from __future__ import annotations

import asyncio
import json
from pathlib import Path

from modules.mcp_servers.niblit_gateway_server import build_server
from modules.workspace_selection import ROOTS, WORKSPACES


ROOT = Path(__file__).resolve().parents[1]


def _json(path: str):
    return json.loads((ROOT / path).read_text(encoding="utf-8"))


def test_local_model_principal_is_least_privilege_and_workspace_scoped():
    principals = _json("config/external_principals.json")["principals"]
    principal = principals["localmodel.agent"]
    assert principal["enabled"] is True
    assert principal["client_id"] == "localmodel"
    assert set(principal["scopes"]) == {
        "niblit.read",
        "niblit.tasks.write",
        "niblit.engineering",
        "niblit.research.write",
    }
    assert "niblit.approve" not in principal["scopes"]
    assert "niblit.trading" not in principal["scopes"]
    assert {"ui", "integrations", "bountyforge"} <= set(principal["workspaces"])


def test_local_model_profile_matches_actual_core_tool_registry():
    profiles = _json("config/mcp_client_profiles.v1.json")["profiles"]
    profile = profiles["localmodel.agent"]
    assert profile["enabled"] is True
    assert profile["include_desktop_tools"] is True
    assert profile["expected_tool_count"] == 23
    assert set(profile["allowed_root_ids"]) <= set(ROOTS)
    assert {"ui", "integrations", "bountyforge"} <= set(WORKSPACES)

    server = build_server(
        require_http_auth=False,
        include_desktop_tools=True,
        client_profile_id="localmodel.agent",
    )
    tools = asyncio.run(server.list_tools())
    names = {tool.name for tool in tools}
    assert len(names) == profile["expected_tool_count"] == 23
    assert set(profile["tool_allowlist"]) == names
    assert {
        "niblit_search_skills",
        "desktop_list_dir",
        "desktop_read_file",
        "desktop_write_file",
    } <= names
    assert "desktop_run_bounded_command" not in names
    assert "niblit_mt5_account_snapshot" not in names
    assert "niblit_gguf_inference" not in names


def test_local_model_workspace_roots_exclude_secrets_data_and_models():
    assert ROOTS["niblit-ui"] == Path(r"D:\NiblitAIOS\repositories\niblit-ui")
    assert ROOTS["niblit-integrations"] == Path(r"D:\NiblitAIOS\integrations")
    assert ROOTS["bountyforge"] == Path(r"D:\BountyForge")
    selection = _json("config/workspace_selection.v1.json")
    assert selection["workspace_roots"]["ui"] == "niblit-ui"
    assert selection["workspace_roots"]["integrations"] == "niblit-integrations"
    assert selection["workspace_roots"]["bountyforge"] == "bountyforge"
    assert selection["workspace_roots"]["chat"] == "niblit-workspace"
    assert {"niblit-ui", "niblit-integrations", "bountyforge", "niblit-workspace"} <= set(selection["allowed_root_ids"])
    local_profile = _json("config/mcp_client_profiles.v1.json")["profiles"]["localmodel.agent"]
    assert "niblit-workspace" in local_profile["allowed_root_ids"]
    repositories = _json("config/repositories.json")["repositories"]
    assert repositories["niblit-ui"]["path"].replace("/", "\\") == r"D:\NiblitAIOS\repositories\niblit-ui"
    assert all("secrets" not in str(path).lower() for path in ROOTS.values())
    assert all("\\data" not in str(path).lower() for path in ROOTS.values())
    assert all("\\models" not in str(path).lower() for path in ROOTS.values())
