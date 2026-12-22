from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(autouse=True)
def signing(monkeypatch):
    """Make the identity authority deterministic for every test in this file."""
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "mcp-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)


def test_gemini_collaborator_has_scoped_read_and_proposal_write_access():
    from modules import external_identity

    principal = external_identity.principal_for("gemini.collaborator")
    assert principal.role == "niblit.engineering_operator"
    assert principal.scopes == frozenset({
        "niblit.read", "niblit.tasks.write",
        "niblit.engineering", "niblit.research.write",
        "niblit.collab",
    })
    assert not principal.has_scope("niblit.approve")
    assert "execution" not in principal.workspaces


def test_task_proposal_step_schema_matches_rest_contract_and_forbids_workspace():
    from pydantic import ValidationError

    from modules.mcp_servers.niblit_gateway_server import TaskProposalStep

    step = TaskProposalStep.model_validate({
        "capability": "niblit_system_status",
        "arguments": {},
    })
    assert step.model_dump() == {"capability": "niblit_system_status", "arguments": {}}
    assert TaskProposalStep.model_json_schema()["additionalProperties"] is False
    with pytest.raises(ValidationError):
        TaskProposalStep.model_validate({
            "capability": "niblit_system_status", "arguments": {}, "workspace": "chat",
        })


def test_gateway_trace_middleware_captures_valid_context_and_resets_after_request():
    from modules.mcp_servers import niblit_gateway_server as gateway

    observed = {}

    async def app(scope, receive, send):
        observed.update(gateway._TRACE_CONTEXT.get())

    middleware = gateway._W3CTraceContextMiddleware(app)
    scope = {
        "type": "http",
        "headers": [
            (b"traceparent", b"00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"),
            (b"tracestate", b"vendor=value"),
        ],
    }
    asyncio.run(middleware(scope, None, None))
    assert observed == {
        "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
        "tracestate": "vendor=value",
    }
    assert gateway._TRACE_CONTEXT.get() == {}


def test_gateway_trace_middleware_drops_malformed_traceparent():
    from modules.mcp_servers import niblit_gateway_server as gateway

    observed = {}

    async def app(scope, receive, send):
        observed.update(gateway._TRACE_CONTEXT.get())

    middleware = gateway._W3CTraceContextMiddleware(app)
    scope = {"type": "http", "headers": [(b"traceparent", b"not-a-trace")]}
    asyncio.run(middleware(scope, None, None))
    assert observed == {}


def test_core_remote_context_extraction_preserves_w3c_parent():
    from opentelemetry.sdk.trace import TracerProvider

    from modules import telemetry

    trace_id = "0123456789abcdef0123456789abcdef"
    parent = "00-" + trace_id + "-0123456789abcdef-01"
    tracer = TracerProvider().get_tracer("niblit.security.audit.test")
    with telemetry.use_remote_context({
        "traceparent": parent,
        "tracestate": "vendor=value",
    }):
        with tracer.start_as_current_span("child") as span:
            assert format(span.get_span_context().trace_id, "032x") == trace_id



def test_security_audit_gateway_tools_are_read_only_and_read_scoped():
    from modules.external_capability_facade import load_exposure
    from modules.mcp_servers.niblit_gateway_server import build_server

    names = {
        "niblit_security_audit_list_targets",
        "niblit_security_audit_saml_static_scan",
        "niblit_security_audit_repo_health_scan",
    }
    declared = {item["tool_name"]: item for item in load_exposure()}
    tools = build_server(require_http_auth=False)._tool_manager._tools
    assert names <= set(tools)
    for name in names:
        annotations = tools[name].annotations
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert annotations.idempotent_hint is True
        assert annotations.open_world_hint is False
        assert declared[name]["scopes"] == ["niblit.read"]
        assert "niblit.approve" not in declared[name]["scopes"]
        assert declared[name]["side_effect_level"] == "read_only"
        assert declared[name]["requires_authorization"] is False


def test_gemini_cannot_invoke_desktop_write_or_command_tools(tmp_path):
    from modules import external_identity
    from modules.external_capability_facade import CapabilityFacade, load_exposure

    desktop = [item for item in load_exposure()
               if item["tool_name"] in {"desktop_write_file", "desktop_run_bounded_command"}]
    commands = {}
    for item in desktop:
        commands[item["governed_command"]] = {
            "state": "EXECUTABLE", "available": True,
            "risk_class": item["risk_class"],
            "side_effect_level": item["side_effect_level"],
            "requires_authorization": item["requires_authorization"],
            "allowed_workspaces": item["workspaces"],
            "permission_action": "command." + item["governed_command"],
            "parameters": {"type": "object", "properties": {}},
        }
    dispatched = []
    facade = CapabilityFacade(
        db_path=tmp_path / "gemini-desktop-boundary.sqlite3",
        dispatch=lambda **kwargs: dispatched.append(kwargs),
        commands=lambda: commands,
        core_getter=lambda: object(),
    )
    gemini = external_identity.authenticate(
        external_identity.issue_token("gemini.collaborator", ttl_seconds=300))
    for name in ("desktop_write_file", "desktop_run_bounded_command"):
        result = facade.invoke(gemini, tool_name=name, arguments={}, workspace_id="code")
        assert result["status"] == "approval_required"
        assert result["reason_code"] == "approval_required"
    assert dispatched == []
