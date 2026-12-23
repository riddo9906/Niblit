"""Governed read-only repository file-read tool for chatgpt.user.

Covers the handler policy, the Core governed declaration, the gateway wrapper,
and the chatgpt.user MCP profile boundary.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "src" / "app.py").write_text(
        "def alpha():\n    return 1\n\ndef beta():\n    return 2\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("Repository docs\n", encoding="utf-8")
    (root / "src" / "long.py").write_text("# " + "x" * 320 + "\n", encoding="utf-8")
    (root / "auth.json").write_text('{"token": "must-not-leak"}', encoding="utf-8")
    (root / ".env").write_text("SECRET=must-not-leak\n", encoding="utf-8")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("[remote]\nurl = hidden\n", encoding="utf-8")
    (root / "binary.py").write_bytes(b"abc\x00def")
    (root / "image.png").write_bytes(b"\x89PNG\r\n")
    return root


@pytest.fixture()
def fake_repository(monkeypatch, tmp_path):
    from modules.mcp_servers import repository_server

    root = _repo(tmp_path)
    monkeypatch.setattr(repository_server, "registered_repositories",
                        lambda: {"niblit-test": root})
    return repository_server, root


def test_repository_read_returns_real_bounded_content_and_metadata(fake_repository):
    server, root = fake_repository
    result = server.read_registered_repository_file(
        "niblit-test", "src/app.py", start_line=2, end_line=4,
    )
    assert result["ok"] is True
    assert result["read_only"] is True
    assert result["repository_id"] == "niblit-test"
    assert result["path"] == "src/app.py"
    assert result["content"].splitlines() == ["    return 1", "", "def beta():"]
    assert result["start_line"] == 2
    assert result["end_line"] == 4
    assert result["total_lines"] == 5
    assert result["truncated"] is False
    assert result["sha256"] == hashlib.sha256(
        (root / "src" / "app.py").read_bytes()
    ).hexdigest()
    assert (root / "src" / "app.py").read_text(encoding="utf-8").startswith("def alpha")


def test_repository_read_refuses_unknown_id_escape_and_secret_files(fake_repository):
    server, root = fake_repository
    outside = root.parent / "outside.txt"
    outside.write_text("outside\n", encoding="utf-8")

    unknown = server.read_registered_repository_file("niblit-missing", "README.md")
    assert unknown["ok"] is False
    assert unknown["reason_code"] == "unknown_repository_id"
    assert unknown["read_only"] is True
    assert "niblit-test" in unknown["registered_ids"]

    for bad_path in ("../outside.txt", str(outside), "auth.json", ".env",
                     ".git/config", "binary.py", "image.png"):
        result = server.read_registered_repository_file("niblit-test", bad_path)
        assert result["ok"] is False, bad_path
        assert result["read_only"] is True, bad_path
        assert "must-not-leak" not in json.dumps(result), bad_path


def test_repository_read_truncates_and_validates_line_ranges(fake_repository):
    server, root = fake_repository
    small = server.read_registered_repository_file(
        "niblit-test", "src/long.py", max_chars=200,
    )
    assert small["ok"] is True
    assert small["truncated"] is True
    assert small["truncated_by"] == "max_chars"
    assert small["returned_chars"] == 200

    bad_range = server.read_registered_repository_file(
        "niblit-test", "src/app.py", start_line=99,
    )
    assert bad_range["ok"] is False
    assert bad_range["reason_code"] == "start_line_out_of_range"

    reversed_range = server.read_registered_repository_file(
        "niblit-test", "src/app.py", start_line=4, end_line=2,
    )
    assert reversed_range["ok"] is False
    assert reversed_range["reason_code"] == "invalid_line_range"


def test_exposure_manifest_and_core_policy_match():
    from modules.external_capability_facade import load_exposure

    exposure = {item["tool_name"]: item for item in load_exposure()}
    entry = exposure["niblit_read_repository_file"]
    assert entry["capability_id"] == "niblit.repository.read_file"
    assert entry["governed_command"] == "mcp_repository_read_repository_file"
    assert entry["side_effect_level"] == "read_only"
    assert entry["requires_authorization"] is False
    assert entry["approval"] == "none"
    assert entry["scopes"] == ["niblit.read"]
    assert "niblit.external_agent" in entry["roles"]
    assert "chat" in entry["workspaces"]

    manifest = json.loads(
        (ROOT / "config" / "mcp_servers" / "niblit.repository.json").read_text(
            encoding="utf-8")
    )
    policy = manifest["tools"]["read_repository_file"]
    assert policy["side_effect_level"] == "read_only"
    assert policy["requires_authorization"] is False
    assert "repository.read" in policy["permissions"]
    assert "chat" in policy["allowed_workspaces"]


def test_chatgpt_profile_and_gateway_publish_the_repository_read_tool():
    from modules.mcp_profile_policy import get_profile
    from modules.mcp_servers.niblit_gateway_server import build_server, tool_names

    profile = get_profile("chatgpt.user")
    assert profile["expected_tool_count"] == 30
    assert len(profile["tool_allowlist"]) == 30
    assert "niblit_read_repository_file" in profile["tool_allowlist"]
    for other in ("gemini.collaborator", "freebuff.agent", "localmodel.agent"):
        assert "niblit_read_repository_file" not in get_profile(other)["tool_allowlist"]

    gpt = build_server(require_http_auth=False, include_desktop_tools=False,
                       client_profile_id="chatgpt.user")
    names = set(tool_names(gpt))
    assert "niblit_read_repository_file" in names
    assert len(names) == 30
    assert "niblit_shared_read" in names


def test_governed_loop_publishes_repository_read_policy():
    """The manifest policy must be enough for Core to publish a read-only command."""
    from modules.mcp_servers import repository_server

    manifest = json.loads(
        (ROOT / "config" / "mcp_servers" / "niblit.repository.json").read_text(
            encoding="utf-8")
    )
    described = repository_server.server
    assert callable(getattr(described, "list_tools", None))
    # The remote tool is declared in the manifest and is read-only. The live
    # registry publishes it as mcp_repository_read_repository_file; verify the
    # metadata contract without starting the stdio child in this unit test.
    policy = manifest["tools"]["read_repository_file"]
    assert policy["risk_class"] == "low"
    assert policy["side_effect_level"] == "read_only"
    assert policy["requires_authorization"] is False

    # The facade's authorization rule keeps the tool available to chatgpt.user.
    from modules.external_capability_facade import CapabilityFacade, load_exposure

    class Principal:
        principal_id = "chatgpt.user"
        role = "niblit.external_agent"

        def has_scope(self, *scopes):
            return "niblit.read" in scopes

        def may_use_workspace(self, workspace_id):
            return workspace_id in {"chat", "research", "market"}

    record = next(item for item in load_exposure()
                  if item["tool_name"] == "niblit_read_repository_file")
    assert CapabilityFacade._authorization_reason(Principal(), record, workspace_id="chat") is None
    assert CapabilityFacade._authorization_reason(Principal(), record, workspace_id="market") == "workspace_not_permitted"
    assert CapabilityFacade._authorization_reason(Principal(), record, workspace_id="code") == "workspace_not_permitted"
