from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from modules.security_audit import scan_repo_health, scan_saml_static
from modules.mcp_servers.security_audit_server import registered_targets

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "security_audit"


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_saml_static_scan_reports_expected_heuristic_findings_without_writes():
    target = FIXTURES / "saml-vulnerable"
    source = target / "handler.js"
    before = _digest(source)
    mtime = source.stat().st_mtime_ns
    result = scan_saml_static(target)
    assert result["read_only"] is True
    assert result["side_effect_level"] == "NONE"
    assert result["candidate_files"] == 1
    ids = {item["id"] for item in result["findings"]}
    assert {
        "SAML_XML_PARSER_UNSAFE", "SAML_XSW_NODE_BINDING",
        "SAML_SIGNATURE_VALIDATION_MISSING", "SAML_CLAIM_BINDING_REVIEW",
        "SAML_REPLAY_PROTECTION_MISSING", "SAML_TIME_WINDOW_MISSING",
        "SAML_ACS_DESTINATION_REVIEW",
    } <= ids
    assert all("text" not in item for item in result["findings"])
    assert _digest(source) == before
    assert source.stat().st_mtime_ns == mtime


def test_saml_scan_rejects_absolute_and_parent_traversal_subpaths():
    target = FIXTURES / "saml-vulnerable"
    with pytest.raises(ValueError, match="inside"):
        scan_saml_static(target, str(target))
    with pytest.raises(ValueError, match="inside"):
        scan_saml_static(target, "..")


def test_repo_health_inventory_does_not_read_environment_file_contents():
    target = FIXTURES / "repo-health"
    env_file = target / ".env"
    credential_file = target / "credentials.json"
    before = _digest(env_file)
    credential_before = _digest(credential_file)
    result = scan_repo_health(target)
    assert result["read_only"] is True
    assert result["side_effect_level"] == "NONE"
    ids = {item["id"] for item in result["findings"]}
    assert {
        "DEPENDENCY_LOCKFILE_MISSING", "DOCKERIGNORE_MISSING",
        "TEST_INVENTORY_EMPTY", "CI_CONFIG_NOT_FOUND", "ENV_IGNORE_RULE_REVIEW",
    } <= ids
    serialized = json.dumps(result)
    assert "SECRET_SENTINEL_DO_NOT_READ" not in serialized
    assert "CREDENTIAL_SENTINEL_DO_NOT_READ" not in serialized
    assert result["skipped"]["sensitive_path"] >= 3
    assert _digest(env_file) == before
    assert _digest(credential_file) == credential_before


def test_registered_targets_are_explicit_and_include_bountyforge():
    targets = registered_targets()
    assert {"niblit-core", "niblit-cloud", "bountyforge"} <= set(targets)
    assert all(path.is_absolute() and path.is_dir() for path in targets.values())


def test_mcp_manifest_is_valid_and_official_stdio_tools_execute():
    from modules.capability_registry import CapabilityRegistry
    from modules.mcp_agent_bridge import _MCPServerConnection

    manifest_path = ROOT / "config" / "mcp_servers" / "niblit.security_audit.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    registry = object.__new__(CapabilityRegistry)
    assert registry.validate_manifest(manifest) == []

    connection = _MCPServerConnection({
        "name": "niblit_security_audit_test",
        "command": "python",
        "args": ["-m", "modules.mcp_servers.security_audit_server"],
        "cwd": str(ROOT),
        "env": {},
    })
    try:
        names = {tool.name for tool in connection.tools}
        assert {"saml_static_scan", "repo_health_scan", "list_audit_targets"} <= names
        response = connection.call("saml_static_scan", {
            "repository_id": "niblit-core",
            "sub_path": "tests/fixtures/security_audit/saml-vulnerable",
            "max_files": 100,
            "max_findings": 20,
        })
        assert not getattr(response, "isError", False)
        payload = json.loads(response.content[0].text)
        assert payload["read_only"] is True
        assert payload["side_effect_level"] == "NONE"
        assert payload["candidate_files"] == 1
        assert "SAML_SIGNATURE_VALIDATION_MISSING" in {
            finding["id"] for finding in payload["findings"]
        }
    finally:
        connection.close()


def test_gemini_external_gateway_exposes_only_the_read_only_security_audit_tools():
    from modules.mcp_servers.niblit_gateway_server import build_server, tool_names

    gateway = build_server(require_http_auth=False)
    names = set(tool_names(gateway))
    expected = {
        "niblit_security_audit_saml_static_scan",
        "niblit_security_audit_repo_health_scan",
        "niblit_security_audit_list_targets",
    }
    assert expected <= names

    exposure = json.loads((ROOT / "config" / "external_exposure.json").read_text(encoding="utf-8"))
    records = {item["tool_name"]: item for item in exposure["tools"]}
    for name in expected:
        record = records[name]
        assert record["side_effect_level"] == "read_only"
        assert record["requires_authorization"] is False
        assert record["scopes"] == ["niblit.read"]
        assert record["executor"] == "governed"
        assert record["governed_command"].startswith("mcp_security_audit_")


def test_mcp_python_sdk_v2_stateless_2026_protocol_over_stdio():
    import asyncio
    from mcp import Client, StdioServerParameters

    async def exercise():
        parameters = StdioServerParameters(
            command="python",
            args=["-m", "modules.mcp_servers.security_audit_server"],
            cwd=str(ROOT),
            env={},
        )
        async with Client(parameters) as client:
            assert client.protocol_version == "2026-07-28"
            listed = await client.list_tools()
            assert listed.ttl_ms == 0
            assert listed.cache_scope == "private"
            tool_map = {tool.name: tool for tool in listed.tools}
            assert {"saml_static_scan", "repo_health_scan", "list_audit_targets"} <= set(tool_map)
            assert tool_map["saml_static_scan"].output_schema is not None
            assert tool_map["saml_static_scan"].annotations.read_only_hint is True
            assert tool_map["saml_static_scan"].annotations.destructive_hint is False
            response = await client.call_tool("saml_static_scan", {
                "repository_id": "niblit-core",
                "sub_path": "tests/fixtures/security_audit/saml-vulnerable",
                "max_files": 100,
                "max_findings": 20,
            })
            assert response.is_error is False
            payload = response.structured_content
            assert isinstance(payload, dict)
            assert payload == json.loads(response.content[0].text)
            assert payload["read_only"] is True
            assert payload["side_effect_level"] == "NONE"
            assert payload["candidate_files"] == 1
            targets_response = await client.call_tool("list_audit_targets", {})
            targets = targets_response.structured_content
            assert isinstance(targets, dict)
            target_ids = {item["repository_id"] for item in targets["targets"]}
            assert {"niblit-core", "niblit-cloud", "bountyforge"} <= target_ids
            assert all("path" not in item for item in targets["targets"])
            traversal = await client.call_tool("saml_static_scan", {
                "repository_id": "niblit-core", "sub_path": "../..",
            })
            assert traversal.is_error is True
            assert "D:\\" not in traversal.content[0].text
            invalid_schema = await client.call_tool("saml_static_scan", {
                "repository_id": "niblit-core", "max_files": 9999,
            })
            assert invalid_schema.is_error is True
            return client.protocol_version

    assert asyncio.run(exercise()) == "2026-07-28"



def test_capability_registry_publication_maps_mcp_tools_into_core_governed_loop():
    from modules.capability_registry import CapabilityRegistry
    from modules.core_tool_runtime import GOVERNED_COMMAND_METADATA
    from modules.mcp_agent_bridge import _MCPServerConnection

    manifest = json.loads((ROOT / "config" / "mcp_servers" / "niblit.security_audit.json").read_text(encoding="utf-8"))
    registry = object.__new__(CapabilityRegistry)
    registry._published = {}
    registry._record_tool = lambda *args, **kwargs: None
    registry._audit = lambda *args, **kwargs: None

    class FakeLoop:
        def __init__(self):
            self._schemas = {}
            self._tool_metadata = {}
            self._tool_map = {}

        def register_capability(self, name, handler, schema, metadata=None):
            self._schemas[name] = schema
            self._tool_metadata[name] = metadata or {}
            self._tool_map[name] = handler

    connection = _MCPServerConnection({
        "name": "niblit_security_audit_publish_test",
        "command": "python",
        "args": ["-m", "modules.mcp_servers.security_audit_server"],
        "cwd": str(ROOT),
        "env": {},
    })
    loop = FakeLoop()
    try:
        discovered = [registry._describe_tool(manifest, tool) for tool in connection.tools]
        published = registry.publish(manifest, discovered, loop)
        expected = {
            "mcp_security_audit_saml_static_scan",
            "mcp_security_audit_repo_health_scan",
            "mcp_security_audit_list_audit_targets",
        }
        assert expected <= set(published)
        assert expected <= set(loop._schemas)
        for name in expected:
            metadata = GOVERNED_COMMAND_METADATA[name]
            assert metadata["side_effect_level"] == "read_only"
            assert metadata["requires_authorization"] is False
            assert metadata["permissions"] == ["repository.read"]
            assert loop._schemas[name]["function"]["parameters"]["additionalProperties"] is False
    finally:
        connection.close()
        for name in (
            "mcp_security_audit_saml_static_scan",
            "mcp_security_audit_repo_health_scan",
            "mcp_security_audit_list_audit_targets",
        ):
            GOVERNED_COMMAND_METADATA.pop(name, None)

def test_saml_scan_flags_unclear_response_vs_assertion_signature_coverage():
    result = scan_saml_static(FIXTURES / "saml-generic")
    ids = {item["id"] for item in result["findings"]}
    assert "SAML_RESPONSE_ASSERTION_SIGNATURE_COVERAGE_REVIEW" in ids
    assert "SAML_SIGNATURE_VALIDATION_MISSING" not in ids


def test_security_audit_manifests_declare_explicit_read_only_authority():
    first_party = json.loads((ROOT / "config" / "mcp_servers" / "niblit.security_audit.json").read_text(encoding="utf-8"))
    for tool in first_party["tools"].values():
        assert tool["read_only"] is True
        assert tool["side_effect_level"] == "read_only"
        assert tool["requires_authorization"] is False
    exposure = json.loads((ROOT / "config" / "external_exposure.json").read_text(encoding="utf-8"))
    external = {item["tool_name"]: item for item in exposure["tools"]}
    for name in (
        "niblit_security_audit_saml_static_scan",
        "niblit_security_audit_repo_health_scan",
        "niblit_security_audit_list_targets",
    ):
        assert external[name]["read_only"] is True
        assert external[name]["side_effect_level"] == "read_only"
        assert external[name]["scopes"] == ["niblit.read"]

def test_saml_scan_flags_weak_sha1_signature_algorithm():
    result = scan_saml_static(FIXTURES / "saml-weak-algorithm")
    assert "SAML_WEAK_SIGNATURE_ALGORITHM" in {item["id"] for item in result["findings"]}


def test_niblit_skill_registry_discovers_security_and_cross_repo_playbooks():
    from modules.agent_skill_registry import SkillRegistry

    registry = SkillRegistry(roots=[ROOT / "skills"])
    names = {item["name"] for item in registry.discover(refresh=True)}
    assert "security-audit" in names
    assert "cross-repo-runtime-audit" in names
    loaded = registry.load_skill("cross-repo-runtime-audit")
    assert loaded["name"] == "cross-repo-runtime-audit"
    assert "niblit_security_status" in loaded["content"]

