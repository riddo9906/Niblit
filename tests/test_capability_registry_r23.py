"""R23 capability registry, resolver and structured tool-call contract tests.

These cover the invariants that failed during implementation:

* MCP SDK v2 exposes ``input_schema`` — reading only ``inputSchema`` produced an
  empty parameter schema, so every discovered tool looked identical;
* a model's structured JSON call is accepted only when it names the function the
  model itself selected (prose is never a tool call);
* registry presence is not permission: a disabled or unhealthy MCP server must
  be denied by the resolver even though its tool rows still exist;
* a skill manifest declares version/trust/required capabilities, and a skill
  cannot grant capabilities by being installed.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from modules.capability_registry import CapabilityRegistry  # noqa: E402
from modules.llm_tool_loop import LlmToolLoop  # noqa: E402

MANIFEST = {
    "server_id": "mcp.test.repository",
    "display_name": "Test Repository",
    "transport": "stdio",
    "trust_level": "first_party",
    "python": "python",
    "args": ["-m", "modules.mcp_servers.repository_server"],
    "version": "1.0.0",
    "allowed_workspaces": ["chat", "code"],
    "tools": {
        "inspect_repository": {
            "risk_class": "low",
            "side_effect_level": "read_only",
            "requires_authorization": False,
            "permissions": ["repository.read"],
            "allowed_workspaces": ["chat", "code"],
        }
    },
}


class FakeTool:
    """Stands in for mcp.types.Tool, which uses ``input_schema`` in SDK v2."""

    def __init__(self, name: str, description: str, input_schema: dict):
        self.name = name
        self.description = description
        self.input_schema = input_schema


@pytest.fixture()
def workdir():
    """Scratch directory outside pytest's ACL-restricted base temp on Windows."""
    import shutil
    import tempfile

    path = Path(tempfile.mkdtemp(prefix="niblit-r23-"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


@pytest.fixture()
def registry(workdir):
    return CapabilityRegistry(manifest_dir=workdir / "manifests", db_path=workdir / "registry.db")


def test_manifest_validation_rejects_incomplete_manifest(registry):
    problems = registry.validate_manifest({"server_id": "x"})
    assert "missing display_name" in problems
    assert "no tool policy declared" in problems
    assert registry.validate_manifest(MANIFEST) == []


def test_describe_tool_reads_v2_input_schema(registry):
    tool = FakeTool(
        "inspect_repository",
        "Inspect a repository",
        {"type": "object",
         "properties": {"repository_id": {"type": "string"}},
         "required": ["repository_id"]},
    )
    described = registry._describe_tool(MANIFEST, tool)
    parameters = described["schema"]["function"]["parameters"]
    assert parameters["properties"]["repository_id"]["type"] == "string"
    assert parameters["required"] == ["repository_id"]
    assert described["public_name"] == "mcp_repository_inspect_repository"
    assert described["policy"]["risk_class"] == "low"
    assert described["policy"]["requires_authorization"] is False


def test_distinct_tools_get_distinct_schema_hashes(registry):
    first = registry._describe_tool(
        MANIFEST, FakeTool("a", "a", {"type": "object", "properties": {"x": {"type": "string"}}}))
    second = registry._describe_tool(
        MANIFEST, FakeTool("b", "b", {"type": "object", "properties": {}}))
    assert first["schema_hash"] != second["schema_hash"]


def test_resolver_denies_unhealthy_mcp_server_even_though_tool_is_registered(registry):
    registry._record_server(MANIFEST, enabled=True, health="unavailable")
    registry._record_tool(
        "mcp_repository_inspect_repository", "mcp.test.repository",
        {"provider_type": "mcp", "risk_class": "low", "side_effect_level": "read_only",
         "requires_authorization": False, "permissions": ["repository.read"],
         "allowed_workspaces": ["chat"]},
        "deadbeef",
    )
    resolution = registry.resolve(workspace_id="chat",
                                 allowed_names=["mcp_repository_inspect_repository"])
    assert resolution["approved_count"] == 0
    assert resolution["denied"][0]["reason"] == "server_unavailable"

    registry._record_server(MANIFEST, enabled=True, health="healthy")
    resolution = registry.resolve(workspace_id="chat",
                                 allowed_names=["mcp_repository_inspect_repository"])
    assert resolution["approved_count"] == 1


def test_resolver_denies_workspace_outside_tool_allow_list(registry):
    registry._record_server(MANIFEST, enabled=True, health="healthy")
    registry._record_tool(
        "mcp_repository_inspect_repository", "mcp.test.repository",
        {"provider_type": "mcp", "requires_authorization": False,
         "allowed_workspaces": ["code"], "permissions": ["repository.read"]},
        "deadbeef",
    )
    resolution = registry.resolve(workspace_id="chat",
                                 allowed_names=["mcp_repository_inspect_repository"])
    assert resolution["denied"][0]["reason"] == "workspace_not_permitted"


def test_skill_manifest_supplies_version_and_trust(registry, workdir):
    skill_dir = workdir / "skills" / "repository-inspection"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: repo-skill\ndescription: d\n---\nBody\n",
                                        encoding="utf-8")
    (skill_dir / "manifest.json").write_text(json.dumps({
        "skill_id": "niblit.skill.repository_inspection",
        "version": "1.0.0",
        "trust_state": "first_party",
        "required_capabilities": ["mcp_repository_inspect_repository"],
        "allowed_workspaces": ["chat"],
        "constraints": ["read_only"],
    }), encoding="utf-8")
    from modules import agent_skill_registry

    agent_skill_registry._registry = agent_skill_registry.SkillRegistry(
        roots=[workdir / "skills"])
    try:
        records = registry.sync_skills()
    finally:
        agent_skill_registry._registry = None
    assert len(records) == 1
    record = registry.skills()[0]
    assert record["skill_id"] == "niblit.skill.repository_inspection"
    assert record["version"] == "1.0.0"
    assert record["trust_state"] == "first_party"
    assert record["required_capabilities"] == ["mcp_repository_inspect_repository"]


class _ExecutorStub:
    def niblit_status(self, **kwargs):
        return {"status": "ok"}


def test_structured_content_call_accepts_only_the_selected_function():
    loop = LlmToolLoop(executor=_ExecutorStub())
    good = {"content": '```json\n{"name": "inspect_repository", '
                       '"arguments": {"repository_id": "niblit-core"}}\n```'}
    call = loop._structured_content_call(good, "inspect_repository")
    assert call is not None
    assert json.loads(call["function"]["arguments"]) == {"repository_id": "niblit-core"}

    # Prose that merely mentions the tool is not a call.
    assert loop._structured_content_call(
        {"content": "I would call inspect_repository now."}, "inspect_repository") is None
    # A different function than the selected one is rejected.
    assert loop._structured_content_call(
        {"content": '{"name": "other_tool", "arguments": {}}'}, "inspect_repository") is None
    # Arguments must be an object, not a scalar.
    assert loop._structured_content_call(
        {"content": '{"name": "inspect_repository", "arguments": "niblit-core"}'},
        "inspect_repository") is None


def test_repo_inspection_ignores_branch_header(monkeypatch, workdir):
    """'## branch...origin/branch' is metadata, not a modified file."""
    from modules import desktop_commander

    repo = workdir / "repo"
    (repo / ".git").mkdir(parents=True)

    def fake_git(path, *args):
        if args[:2] == ("rev-parse", "HEAD"):
            return {"ok": True, "stdout": "abc123\n", "error": None}
        if args[:2] == ("rev-parse", "--abbrev-ref"):
            return {"ok": True, "stdout": "main\n", "error": None}
        if args[:1] == ("status",):
            return {"ok": True,
                    "stdout": "## main...origin/main\n M real_file.py\n?? new_file.py\n",
                    "error": None}
        return {"ok": True, "stdout": "", "error": None}

    monkeypatch.setattr(desktop_commander, "_git", fake_git)
    result = desktop_commander.tool_inspect_repository({"path": str(repo)})
    assert result["clean"] is False
    assert result["modified"] == ["real_file.py"]
    assert result["untracked"] == ["new_file.py"]
