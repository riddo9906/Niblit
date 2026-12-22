"""R27/R28 MCP surface parity plus the separately developed desktop tools.

The historical fixture preserves the 18-tool Niblit surface (15 R27 live captures
plus three R28 security-audit contracts discovered from the actual MCP server).
The current aggregate gateway/exposure also includes four desktop-control tools
from a separate track; their policy and annotations are checked independently.

* ``config/external_exposure.json`` — what Niblit exposes;
* Core's governed metadata, captured in
  ``tests/fixtures/r27_core_governed_surface.json`` from
  ``GET /v1/external/capabilities`` on the running Core — the schemas the governed
  command path validates arguments against;
* the MCP gateway's published tool signatures (``Tool.parameters``);
* the external OpenAPI document's ``x-niblit-tools``.

Disagreement between them is the class of defect that otherwise appears only as a
``schema_rejected`` on a live call. When Core's governed schemas intentionally
change, re-capture the fixture; every surface that was not updated with it then
fails here.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from modules import external_identity as identity
from modules.external_capability_facade import CapabilityFacade, load_exposure

FIXTURE = Path(__file__).parent / "fixtures" / "r27_core_governed_surface.json"
TOOL_COUNT = 18
DESKTOP_CONTROL_TOOLS = {
    "desktop_list_dir", "desktop_read_file",
    "desktop_search_content", "desktop_read_multiple_files", "desktop_file_metadata",
    "desktop_write_file", "desktop_edit_file",
    "desktop_create_directory", "desktop_delete_file",
    "desktop_restore_backup", "desktop_apply_changes",
    "desktop_move_file", "desktop_copy_file",
    "desktop_run_bounded_command",
}
# BountyForge is a separate control surface over the real `bfg` CLI: two
# read-only diagnostics and three approval-gated workflow tools.
BOUNTYFORGE_CONTROL_TOOLS = {
    "bountyforge_doctor", "bountyforge_ledger_status",
    "bountyforge_workspace_clean", "bountyforge_package", "bountyforge_submit",
}


# ── fixtures ─────────────────────────────────────────────────────────────────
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
    return data


@pytest.fixture(scope="module")
def core_surface() -> list[dict[str, Any]]:
    document = json.loads(FIXTURE.read_text(encoding="utf-8"))
    assert document["tools"], "the captured Core surface is empty"
    return document["tools"]


@pytest.fixture(scope="module")
def exposure() -> list[dict[str, Any]]:
    return load_exposure()


@pytest.fixture(scope="module")
def gateway() -> dict[str, Any]:
    from modules.mcp_servers.niblit_gateway_server import build_server

    return build_server(require_http_auth=False)._tool_manager._tools


def _kind(schema: dict[str, Any]) -> str:
    """The argument's type, treating ``X | null`` as ``X``.

    The gateway types an optional argument as nullable, while Core types it as its
    bare type; the gateway omits it when unset, so the two describe the same call.
    """
    options = schema.get("anyOf")
    if isinstance(options, list):
        present = [item for item in options if item.get("type") != "null"]
        if len(present) == 1:
            return str(present[0].get("type") or "")
        return "|".join(sorted(str(item.get("type") or "") for item in options))
    return str(schema.get("type") or "")


def _commands_from(core_surface: list[dict[str, Any]],
                   exposure: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Core's governed command table as the facade reconciles against it."""
    live = {tool["tool_name"]: tool for tool in core_surface}
    commands: dict[str, dict[str, Any]] = {}
    for tool in exposure:
        if tool["executor"] != "governed" or tool["tool_name"] not in live:
            # This historical Core fixture captures the 18 R27/R28 Niblit
            # tools. The separately developed desktop commands are validated
            # against their own registration and exposure contract.
            continue
        core = live[tool["tool_name"]]
        commands[tool["governed_command"]] = {
            "state": "EXECUTABLE",
            "available": True,
            "risk_class": tool["risk_class"],
            "side_effect_level": tool["side_effect_level"],
            "requires_authorization": tool["requires_authorization"],
            "allowed_workspaces": tool["workspaces"],
            "permission_action": f"command.{tool['governed_command']}",
            "parameters": core["input_schema"] or {},
        }
    return commands


# ── the surfaces agree ───────────────────────────────────────────────────────
def test_config_and_expected_core_metadata_agree(core_surface, exposure):
    declared = {tool["tool_name"]: tool for tool in exposure}
    live = {tool["tool_name"]: tool for tool in core_surface}
    mcp_declared = {name: tool for name, tool in declared.items()
                    if name.startswith("niblit_") and name != "niblit_runtime_doctor"}
    additional_desktop = set(declared) - set(live) - {"niblit_runtime_doctor"}
    doctor = declared["niblit_runtime_doctor"]
    assert doctor["executor"] == "runtime_doctor"
    assert doctor["scopes"] == ["niblit.read"]
    assert doctor["side_effect_level"] == "read_only"
    assert doctor["requires_authorization"] is False
    assert "niblit.external_agent" in doctor["roles"]
    assert len(live) == TOOL_COUNT
    assert set(live).issubset(set(mcp_declared))
    assert additional_desktop >= (DESKTOP_CONTROL_TOOLS | BOUNTYFORGE_CONTROL_TOOLS)

    # These four entries belong to the separately developed desktop-control
    # surface. Mutations require niblit.engineering and operator/engineering roles.
    for name in DESKTOP_CONTROL_TOOLS:
        assert declared[name]["executor"] == "governed"
    assert "niblit.external_agent" in declared["desktop_list_dir"]["roles"]
    assert "niblit.external_agent" in declared["desktop_read_file"]["roles"]
    assert "niblit.external_agent" not in declared["desktop_write_file"]["roles"]
    assert "niblit.external_agent" not in declared["desktop_run_bounded_command"]["roles"]
    for name in ("desktop_list_dir", "desktop_read_file"):
        assert declared[name]["scopes"] == ["niblit.read"]
        assert declared[name]["side_effect_level"] == "read_only"
        assert declared[name]["requires_authorization"] is False
    for name in ("desktop_write_file", "desktop_run_bounded_command"):
        assert "niblit.engineering" in declared[name]["scopes"]
        assert declared[name]["side_effect_level"] == "mutation"
        assert declared[name]["requires_authorization"] is True

    # BountyForge: `doctor` and the ledger summary are read-only diagnostics;
    # the workflow tools mutate the BountyForge tree and need both
    # niblit.engineering and the operator's approval.
    for name in ("bountyforge_doctor", "bountyforge_ledger_status"):
        assert declared[name]["executor"] == "governed"
        assert declared[name]["scopes"] == ["niblit.read"]
        assert declared[name]["side_effect_level"] == "read_only"
        assert declared[name]["requires_authorization"] is False
        assert "niblit.external_agent" in declared[name]["roles"]
    for name in ("bountyforge_workspace_clean", "bountyforge_package",
                 "bountyforge_submit"):
        assert declared[name]["executor"] == "governed"
        assert "niblit.engineering" in declared[name]["scopes"]
        assert declared[name]["side_effect_level"] == "mutation"
        assert declared[name]["requires_authorization"] is True
        assert declared[name]["approval"] == "operator"
        assert "niblit.external_agent" not in declared[name]["roles"]

    mismatches: list[str] = []
    for name, tool in mcp_declared.items():
        if name not in live:
            continue
        captured = live[name]
        for field in ("capability_id", "version", "risk_class", "side_effect_level",
                      "requires_authorization", "approval"):
            if tool[field] != captured[field]:
                mismatches.append(f"{name}.{field}: config={tool[field]!r} "
                                  f"core={captured[field]!r}")
        if not captured["executable"] or captured["state"] != "executable":
            mismatches.append(f"{name}: Core reports {captured['state']!r}; its governed "
                              "command is not registered or not available")
    assert not mismatches, "\n".join(mismatches)


def test_gateway_publishes_exactly_the_exposed_tools(gateway, core_surface, exposure):
    declared = {tool["tool_name"] for tool in exposure}
    captured = {tool["tool_name"] for tool in core_surface}
    assert set(gateway) == declared
    assert len(captured) == TOOL_COUNT
    assert captured <= set(gateway)
    # 14 MCP desktop tools (5 reads, 8 approval-gated mutations, 1 bounded command)
    # + 10 read-only Desktop Commander gateway tools.
    assert len([name for name in gateway if name.startswith("desktop_")]) == 24
    assert len([name for name in gateway if name.startswith("bountyforge_")]) == 5
    assert "niblit_runtime_doctor" in gateway
    assert gateway["niblit_runtime_doctor"].annotations.model_dump(by_alias=True)["readOnlyHint"] is True


def test_gateway_arguments_are_accepted_by_core(gateway, core_surface, exposure):
    """No tool may ask for an argument Core rejects, or omit one Core requires."""
    declared = {tool["tool_name"]: tool for tool in exposure}
    problems: list[str] = []
    for tool in core_surface:
        name = tool["tool_name"]
        core = tool["input_schema"] or {}
        published = gateway[name].parameters or {}

        if declared[name]["executor"] != "governed":
            # Facade-level executors (task engine, workspace and security
            # projections) validate their own arguments; Core has no governed
            # schema for them, so there is nothing here to compare against. They
            # are covered functionally by the facade tests.
            continue

        core_properties = core.get("properties") or {}
        published_properties = published.get("properties") or {}
        unsupported = sorted(set(published_properties) - set(core_properties))
        if unsupported:
            problems.append(f"{name}: gateway sends {unsupported}, which Core rejects")
        unrequired = sorted(set(core.get("required") or [])
                            - set(published.get("required") or []))
        if unrequired:
            problems.append(f"{name}: Core requires {unrequired} but the gateway "
                            "does not")
        for argument in sorted(set(core_properties) & set(published_properties)):
            core_kind, published_kind = (_kind(core_properties[argument]),
                                         _kind(published_properties[argument]))
            if core_kind != published_kind:
                problems.append(f"{name}.{argument}: gateway type {published_kind!r} "
                                f"does not match Core type {core_kind!r}")
    assert not problems, "\n".join(problems)


def test_openapi_document_publishes_the_same_schemas(tmp_path, monkeypatch,
                                                    core_surface, exposure):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    facade = CapabilityFacade(
        db_path=tmp_path / "surface.sqlite3",
        dispatch=lambda **_kwargs: {"status": "error", "result": None,
                                    "error": "not dispatched in this test"},
        commands=lambda: _commands_from(core_surface, exposure),
        core_getter=lambda: object(),
    )
    monkeypatch.setattr(external_api, "_facade", lambda: facade)
    app = FastAPI()
    app.include_router(external_api.router)
    client = TestClient(app)
    token = identity.issue_token("freebuff.agent", ttl_seconds=300)

    response = client.get("/v1/external/openapi.json",
                          headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    document = response.json()
    assert document["openapi"] == "3.1.0"
    assert all(path.startswith("/v1/external") for path in document["paths"])

    published = {tool["tool_name"]: tool
                 for tool in document.get("x-niblit-tools") or []}
    # The aggregate OpenAPI includes all 22 exposed tools. The historical Core
    # fixture covers the 18 R27/R28 Niblit tools; the four desktop tools have
    # separate registration and role/scope checks.
    assert set(published) == {tool["tool_name"] for tool in exposure}
    assert {tool["tool_name"] for tool in core_surface} <= set(published)
    for tool in core_surface:
        expected = tool["input_schema"] or {"type": "object", "properties": {}}
        assert published[tool["tool_name"]]["input_schema"] == expected, (
            f"{tool['tool_name']}: the OpenAPI document describes different arguments "
            "than Core validates")
        assert published[tool["tool_name"]]["capability_id"] == tool["capability_id"]
