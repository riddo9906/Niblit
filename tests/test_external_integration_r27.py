"""R27 acceptance: external identity, capability facade, REST boundary, MCP parity.

These tests do not start Core, Cloud or Lean. They exercise the integration
boundary itself with an injected dispatcher, so a failure here is a policy or
contract defect rather than an environment outage. Real end-to-end evidence is
produced separately against the live runtime.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any

import pytest

from modules import external_identity as identity
from modules.external_capability_facade import (
    CapabilityFacade,
    FacadeError,
    load_exposure,
)

ISSUER = identity.DEFAULT_ISSUER
AUDIENCE = identity.DEFAULT_AUDIENCE


# ── fixtures ─────────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def signing(monkeypatch):
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET",
                       "r27-test-signing-secret-0123456789abcdef")
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    return "r27-test-signing-secret-0123456789abcdef"


@pytest.fixture(autouse=True)
def isolated_data(tmp_path, monkeypatch):
    """Keep every store (facade, task ledger, telemetry) out of the repository."""
    data = tmp_path / "data"
    data.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("NIBLIT_DATA_DIR", str(data))
    monkeypatch.setenv("NIBLIT_AGENT_TASK_DB", str(data / "agent_tasks.sqlite3"))
    monkeypatch.delenv("NIBLIT_TRACE_JSONL", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", raising=False)
    return data


@pytest.fixture()
def fake_commands():
    """Live governed metadata that matches the declared exposure policy."""
    commands: dict[str, dict[str, Any]] = {}
    for entry in load_exposure():
        if entry["executor"] != "governed":
            continue
        commands[entry["governed_command"]] = {
            "state": "EXECUTABLE",
            "available": True,
            "risk_class": entry["risk_class"],
            "side_effect_level": entry["side_effect_level"],
            "requires_authorization": entry["requires_authorization"],
            "allowed_workspaces": entry["workspaces"],
            "permission_action": f"command.{entry['governed_command']}",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        }
    return commands


class Recorder:
    """Stand-in for execute_governed_command that records exactly what it got."""

    def __init__(self, status: str = "success", result: Any = None, error: str | None = None):
        self.calls: list[dict[str, Any]] = []
        self.status = status
        self.result = result if result is not None else {"ok": True}
        self.error = error

    def __call__(self, *, command, arguments, workspace_id, actor_id, request_id):
        self.calls.append({"command": command, "arguments": arguments,
                           "workspace_id": workspace_id, "actor_id": actor_id,
                           "request_id": request_id})
        return {"status": self.status, "result": self.result, "error": self.error,
                "duration_ms": 1.0}


@pytest.fixture()
def facade(tmp_path, fake_commands):
    recorder = Recorder()
    instance = CapabilityFacade(
        db_path=tmp_path / "external.sqlite3",
        dispatch=recorder,
        commands=lambda: fake_commands,
        core_getter=lambda: object(),
    )
    instance.recorder = recorder  # type: ignore[attr-defined]
    return instance


def token(principal_id: str, *, scopes: list[str] | None = None, ttl: int = 600,
          **claims: Any) -> str:
    return identity.issue_token(principal_id, scopes=scopes, ttl_seconds=ttl,
                                extra_claims=claims)


def principal(principal_id: str, *, scopes: list[str] | None = None):
    return identity.authenticate(token(principal_id, scopes=scopes))


# ── identity ────────────────────────────────────────────────────────────────
def test_identity_fails_closed_without_signing_material(monkeypatch):
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    assert identity.configured() is False
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate("anything")
    assert excinfo.value.code == identity.DENIED_NOT_CONFIGURED
    assert excinfo.value.status == 503


@pytest.mark.parametrize("header", [None, "", "Basic abc", "Bearer", "bearer  "])
def test_missing_or_malformed_scheme_is_refused(signing, header):
    with pytest.raises(identity.AuthError) as excinfo:
        identity.principal_from_authorization_header(header)
    assert excinfo.value.code == identity.DENIED_NO_CREDENTIAL


def test_verified_token_yields_principal_with_intersected_scopes(signing):
    verified = principal("freebuff.agent")
    assert verified.principal_id == "freebuff.agent"
    assert verified.role == "niblit.external_agent"
    assert "niblit.read" in verified.scopes
    assert "niblit.approve" not in verified.scopes


def test_token_cannot_widen_principal_scopes(signing):
    """A token asking for operator scopes does not get them."""
    verified = principal("freebuff.agent", scopes=["niblit.read", "niblit.approve"])
    assert "niblit.approve" not in verified.scopes
    assert "niblit.read" in verified.scopes


def test_expired_token_is_refused(signing):
    import jwt

    now = int(time.time())
    expired = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER, "aud": AUDIENCE,
                          "iat": now - 600, "exp": now - 1,
                          "scope": "niblit.read"},
                         "r27-test-signing-secret-0123456789abcdef", algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(expired)
    assert excinfo.value.code == identity.DENIED_EXPIRED


def test_jwt_requires_issued_at_and_uses_strict_expiry(signing):
    import jwt

    from modules import external_identity as identity

    now = int(time.time())
    test_key = "r27-test-signing-secret-0123456789abcdef"
    missing_iat = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER,
                              "aud": AUDIENCE, "exp": now + 600,
                              "scope": "niblit.read"}, test_key, algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(missing_iat)
    assert excinfo.value.code == identity.DENIED_MALFORMED

    just_expired = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER,
                               "aud": AUDIENCE, "iat": now - 60, "exp": now - 1,
                               "scope": "niblit.read"}, test_key, algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(just_expired)
    assert excinfo.value.code == identity.DENIED_EXPIRED


def test_configured_jwt_lifetime_has_a_hard_one_hour_ceiling(monkeypatch):
    from modules import external_identity as identity

    monkeypatch.setattr(identity, "policy", lambda: {"max_token_lifetime_seconds": 999999})
    assert identity.max_token_lifetime() == 3600


def test_issuer_cannot_override_reserved_identity_and_scope_claims(signing):
    forged = identity.issue_token(
        "freebuff.agent", ttl_seconds=600,
        extra_claims={
            "sub": "human.operator", "iss": "https://attacker.invalid",
            "aud": "wrong-resource", "exp": int(time.time()) + 100000,
            "iat": int(time.time()) - 100000, "scope": "niblit.approve",
            "role": "niblit.operator",
        })
    verified = identity.authenticate(forged)
    assert verified.principal_id == "freebuff.agent"
    assert verified.role != "niblit.operator"
    configured_scopes = identity.policy()["principals"]["freebuff.agent"]["scopes"]
    assert verified.scopes == frozenset(configured_scopes)
    assert "niblit.approve" not in verified.scopes
    assert verified.claims["iss"] == ISSUER


def test_wrong_issuer_is_refused(signing):
    import jwt

    now = int(time.time())
    wrong = jwt.encode({"sub": "freebuff.agent", "iss": "https://issuer.invalid",
                        "aud": AUDIENCE, "iat": now, "exp": now + 600,
                        "scope": "niblit.read"},
                       "r27-test-signing-secret-0123456789abcdef", algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(wrong)
    assert excinfo.value.code == identity.DENIED_WRONG_ISSUER


def test_wrong_audience_is_refused(signing):
    import jwt

    now = int(time.time())
    wrong = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER, "aud": "another-service",
                        "iat": now, "exp": now + 600, "scope": "niblit.read"},
                       "r27-test-signing-secret-0123456789abcdef", algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(wrong)
    assert excinfo.value.code == identity.DENIED_WRONG_AUDIENCE


def test_wrong_issuer_is_refused(signing):
    import jwt

    now = int(time.time())
    wrong = jwt.encode({"sub": "freebuff.agent", "iss": "https://evil.example",
                        "aud": AUDIENCE, "iat": now, "exp": now + 600,
                        "scope": "niblit.read"},
                       "r27-test-signing-secret-0123456789abcdef", algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(wrong)
    assert excinfo.value.code == identity.DENIED_WRONG_ISSUER


def test_bad_signature_is_refused(signing):
    import jwt

    now = int(time.time())
    forged = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER, "aud": AUDIENCE,
                         "iat": now, "exp": now + 600, "scope": "niblit.read"},
                        "not-the-real-key", algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(forged)
    assert excinfo.value.code == identity.DENIED_BAD_SIGNATURE


def test_unknown_principal_is_refused(signing):
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(token("stranger.danger"))
    assert excinfo.value.code == identity.DENIED_UNKNOWN_PRINCIPAL


def test_principal_without_scopes_is_refused(signing):
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(token("chatgpt.user", scopes=[]))
    # A credential that carries an empty scope claim has no authority; it does
    # not silently receive the principal's maximum.
    assert excinfo.value.code == identity.DENIED_NO_SCOPE


def test_overlong_lifetime_token_is_refused(signing):
    import jwt

    now = int(time.time())
    long_lived = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER, "aud": AUDIENCE,
                            "iat": now, "exp": now + 30_000, "scope": "niblit.read"},
                           "r27-test-signing-secret-0123456789abcdef", algorithm="HS256")
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate(long_lived)
    assert excinfo.value.code == identity.DENIED_LIFETIME


def test_opaque_service_token_authenticates(monkeypatch, signing):
    monkeypatch.setenv("NIBLIT_EXTERNAL_SERVICE_TOKENS",
                       json.dumps({"opaque-freebuff-token": "freebuff.agent"}))
    verified = identity.authenticate("opaque-freebuff-token")
    assert verified.principal_id == "freebuff.agent"
    assert verified.auth_method == "service_token"
    with pytest.raises(identity.AuthError):
        identity.authenticate("opaque-wrong-token")


def test_no_secret_is_echoed_in_error_detail(signing):
    with pytest.raises(identity.AuthError) as excinfo:
        identity.authenticate("abc.def.ghi")
    assert "r27-test-signing-secret" not in json.dumps(excinfo.value.as_dict())


# ── exposure policy ─────────────────────────────────────────────────────────
def test_exposure_policy_is_closed_and_unique():
    entries = load_exposure()
    names = [entry["tool_name"] for entry in entries]
    assert len(names) == len(set(names))
    for entry in entries:
        assert entry["capability_id"].startswith("niblit.")
        assert entry["scopes"], entry["tool_name"]
        assert entry["roles"], entry["tool_name"]
        assert entry["workspaces"], entry["tool_name"]


def test_no_prohibited_tool_is_exposed():
    names = {entry["tool_name"] for entry in load_exposure()}
    for forbidden in ("shell", "powershell", "execute_command", "admin", "secret",
                      "credential", "place_order", "deploy", "python_exec"):
        assert not any(forbidden in name for name in names), forbidden


# ── facade ──────────────────────────────────────────────────────────────────
def test_unknown_tool_is_denied(facade):
    envelope = facade.invoke(principal("freebuff.agent"), tool_name="niblit_do_anything")
    assert envelope["ok"] is False
    assert envelope["reason_code"] == "unknown_tool"


def test_ordinary_agent_cannot_inspect_repositories(facade):
    envelope = facade.invoke(principal("freebuff.agent"),
                             tool_name="niblit_inspect_repository",
                             arguments={"repository_id": "niblit-core"})
    assert envelope["ok"] is False
    assert envelope["reason_code"] == "role_not_permitted"
    assert facade.recorder.calls == []


def test_engineering_operator_can_inspect_repositories(facade):
    envelope = facade.invoke(principal("freebuff.engineering_operator"),
                             tool_name="niblit_inspect_repository",
                             arguments={"repository_id": "niblit-core"},
                             workspace_id="code")
    assert envelope["ok"] is True
    assert facade.recorder.calls[0]["command"] == "mcp_repository_inspect_repository"
    assert facade.recorder.calls[0]["actor_id"] == "freebuff.engineering_operator"


def test_actor_cannot_be_supplied_through_arguments(facade):
    envelope = facade.invoke(
        principal("freebuff.agent"), tool_name="niblit_system_status",
        arguments={"actor_id": "human.operator", "role": "niblit.operator",
                   "approved": True})
    assert envelope["ok"] is True
    call = facade.recorder.calls[0]
    # Identity came from the credential, not the payload.
    assert call["actor_id"] == "freebuff.agent"
    assert call["workspace_id"] in ("chat", "command", "research", "market")


def test_workspace_outside_principal_is_refused(facade):
    envelope = facade.invoke(principal("freebuff.agent"), tool_name="niblit_system_status",
                             workspace_id="code")
    assert envelope["ok"] is False
    assert envelope["reason_code"] == "workspace_not_permitted"


def test_tool_not_declared_in_workspace_is_refused(facade):
    envelope = facade.invoke(principal("freebuff.agent"),
                             tool_name="niblit_analyse_market",
                             arguments={"symbol": "BTC/USDT", "candles": []},
                             workspace_id="research")
    # research is allowed for the tool and the principal: dispatched
    assert envelope["ok"] is True
    envelope = facade.invoke(principal("freebuff.agent"),
                             tool_name="niblit_inspect_repository",
                             arguments={"repository_id": "niblit-core"},
                             workspace_id="market")
    assert envelope["ok"] is False
    assert envelope["reason_code"] in ("role_not_permitted", "workspace_not_permitted")


def test_scope_is_required_for_engineering_tools(facade):
    # A chatgpt.user token narrowed to niblit.read lacks the engineering scope.
    caller = principal("chatgpt.user", scopes=["niblit.read"])
    envelope = facade.invoke(caller, tool_name="niblit_inspect_repository",
                             arguments={"repository_id": "niblit-core"},
                             workspace_id="code")
    assert envelope["ok"] is False
    assert envelope["reason_code"] == "scope_not_granted"


def test_consequential_tool_requires_operator_approval(tmp_path, fake_commands):
    recorder = Recorder(status="authorization_required",
                        error="authorization required for 'command.run_research'")
    instance = CapabilityFacade(db_path=tmp_path / "a.sqlite3", dispatch=recorder,
                                commands=lambda: fake_commands, core_getter=lambda: object())
    # An engineering operator holds the scope but not approval authority.
    denied = instance.invoke(principal("freebuff.engineering_operator"),
                             tool_name="niblit_search_research",
                             arguments={"topic": "local gguf inference"},
                             workspace_id="research")
    assert denied["ok"] is False
    assert denied["status"] == "approval_required"
    assert denied["reason_code"] == "approval_required"
    assert denied["audit_recorded"] is True
    approval_audit = instance.recent_calls()[0]
    assert approval_audit["execution_outcome"] == "approval_required"
    assert approval_audit["reason_code"] == "approval_required"
    assert recorder.calls == [], "a self-approval refusal must never reach Core"

    # The operator is permitted, and Core's own gate is reported truthfully.
    allowed = instance.invoke(principal("human.operator"),
                              tool_name="niblit_search_research",
                              arguments={"topic": "local gguf inference"},
                              workspace_id="research")
    assert allowed["status"] == "approval_required"
    assert allowed["reason_code"] == "authorization_required"
    assert recorder.calls[0]["actor_id"] == "human.operator"


def test_task_steps_may_only_name_exposed_capabilities(facade, fake_commands):
    fake_commands["workspace_write"] = {
        "state": "EXECUTABLE", "available": True, "risk_class": "medium",
        "side_effect_level": "mutation", "requires_authorization": True,
        "allowed_workspaces": ["code"], "permission_action": "command.workspace_write",
        "parameters": {"type": "object", "properties": {}},
    }
    envelope = facade.invoke(principal("freebuff.engineering_operator"),
                             tool_name="niblit_create_task",
                             arguments={"intent": "escalate", "steps": [
                                 {"capability": "workspace_write",
                                  "arguments": {"path": "x.txt", "content": "x"}}]},
                             workspace_id="code")
    assert envelope["ok"] is False
    assert "not exposed to external clients" in (envelope["error"] or "")
    assert facade.recorder.calls == []


def test_policy_mismatch_is_not_advertised(facade, fake_commands):
    fake_commands["run_lean_analysis"]["side_effect_level"] = "mutation"
    record = facade.reconciled_by_name("niblit_analyse_market")
    assert record["executable"] is False
    assert record["state"] == "policy_mismatch"
    envelope = facade.invoke(principal("freebuff.agent"), tool_name="niblit_analyse_market",
                             arguments={"symbol": "BTC/USDT", "candles": [{}]})
    assert envelope["ok"] is False
    assert envelope["status"] == "unavailable"


def test_missing_governed_command_is_unavailable(facade, fake_commands):
    fake_commands.pop("status")
    envelope = facade.invoke(principal("freebuff.agent"), tool_name="niblit_system_status")
    assert envelope["ok"] is False
    assert envelope["status"] == "unavailable"
    assert envelope["reason_code"] == "governed_command_not_registered"


def test_failures_are_audited_without_secrets(facade):
    facade.invoke(principal("freebuff.agent"), tool_name="niblit_inspect_repository",
                  arguments={"repository_id": "niblit-core"})
    calls = facade.recent_calls()
    assert calls and calls[0]["authorization_outcome"] == "denied"
    assert calls[0]["reason_code"] == "role_not_permitted"
    assert "token" not in json.dumps(calls).lower()


def test_unknown_tool_attempt_is_audited(facade):
    envelope = facade.invoke(principal("freebuff.agent"),
                             tool_name="niblit_tool_that_is_not_exposed")
    assert envelope["status"] == "denied"
    assert envelope["reason_code"] == "unknown_tool"
    assert envelope["audit_recorded"] is True
    call = facade.recent_calls()[0]
    assert call["execution_outcome"] == "denied"
    assert call["reason_code"] == "unknown_tool"


def test_dispatch_errors_are_audited_and_exception_text_is_not_exposed(tmp_path, fake_commands):
    def broken_dispatch(**_kwargs):
        raise RuntimeError("authorization header Bearer DO_NOT_LEAK_THIS")

    instance = CapabilityFacade(db_path=tmp_path / "error-audit.sqlite3",
                                dispatch=broken_dispatch,
                                commands=lambda: fake_commands,
                                core_getter=lambda: object())
    envelope = instance.invoke(principal("freebuff.agent"),
                               tool_name="niblit_system_status")
    assert envelope["status"] == "error"
    assert envelope["error"] == "RuntimeError"
    assert "DO_NOT_LEAK_THIS" not in json.dumps(envelope)
    calls = instance.recent_calls()
    assert calls and calls[0]["execution_outcome"] == "error"
    assert calls[0]["reason_code"] == "RuntimeError"


def test_mutation_idempotency_replays_and_conflicts(facade):
    caller = principal("freebuff.agent")
    first = facade.invoke(caller, tool_name="niblit_create_task",
                          arguments={"intent": "inspect repository", "steps": [
                              {"capability": "niblit_system_status"}]},
                          workspace_id="planning", idempotency_key="key-1")
    assert first["ok"] is True
    dispatched = len(facade.recorder.calls)
    replay = facade.invoke(caller, tool_name="niblit_create_task",
                           arguments={"intent": "inspect repository", "steps": [
                               {"capability": "niblit_system_status"}]},
                           workspace_id="planning", idempotency_key="key-1")
    assert replay.get("idempotent_replay") is True
    assert replay["audit_recorded"] is True
    assert len(facade.recorder.calls) == dispatched, "a replay must not re-execute"
    conflict = facade.invoke(caller, tool_name="niblit_create_task",
                             arguments={"intent": "different work", "steps": [
                                 {"capability": "niblit_system_status"}]},
                             workspace_id="planning", idempotency_key="key-1")
    assert conflict["status"] == "conflict"
    assert conflict["reason_code"] == "idempotency_conflict"
    assert conflict["audit_recorded"] is True
    outcomes = [item["execution_outcome"] for item in facade.recent_calls()]
    assert "replay" in outcomes and "conflict" in outcomes


def test_concurrent_mutations_with_one_key_execute_once(tmp_path, fake_commands):
    """A second request with the same key must not run the mutation again."""
    dispatched: list[str] = []
    entered = threading.Event()
    release = threading.Event()

    def slow_dispatch(*, command, arguments, workspace_id, actor_id, request_id):
        dispatched.append(command)
        entered.set()
        release.wait(10)
        return {"status": "success", "result": {"ok": True}, "error": None,
                "duration_ms": 1.0}

    instance = CapabilityFacade(
        db_path=tmp_path / "concurrent.sqlite3",
        dispatch=slow_dispatch,
        commands=lambda: fake_commands,
        core_getter=lambda: object(),
    )
    caller = principal("human.operator")
    arguments = {"topic": "concurrency probe"}
    results: dict[str, dict[str, Any]] = {}

    def run(tag: str) -> None:
        results[tag] = instance.invoke(
            caller, tool_name="niblit_search_research", arguments=arguments,
            workspace_id="research", idempotency_key="race-1")

    first = threading.Thread(target=run, args=("first",))
    first.start()
    assert entered.wait(10), "the first dispatch never started"
    second = threading.Thread(target=run, args=("second",))
    second.start()
    second.join(10)

    assert results["second"]["reason_code"] == "idempotency_in_progress"
    assert len(dispatched) == 1, "the duplicate request must not be dispatched"

    release.set()
    first.join(10)
    assert results["first"]["ok"] is True

    replay = instance.invoke(caller, tool_name="niblit_search_research",
                             arguments=arguments, workspace_id="research",
                             idempotency_key="race-1")
    assert replay.get("idempotent_replay") is True
    assert len(dispatched) == 1


def test_evidence_only_authority_is_declared(facade):
    envelope = facade.invoke(principal("freebuff.agent"), tool_name="niblit_analyse_market",
                             arguments={"symbol": "BTC/USDT", "candles": [{"timestamp": 1}]},
                             workspace_id="market")
    assert envelope["authority"] == "evidence_only"
    assert envelope["version"] == "1.0.0"


def test_catalog_hides_tools_the_principal_cannot_use(facade):
    catalog = facade.catalog(principal("chatgpt.user"))
    approved = {item["tool_name"] for item in catalog["approved"]}
    denied = {item["tool_name"]: item["reason"] for item in catalog["denied"]}
    assert "niblit_analyse_market" in approved
    assert "niblit_inspect_repository" in approved
    assert "niblit_list_repositories" not in approved
    assert denied["niblit_list_repositories"] == "role_not_permitted"
    for tool_name in ("niblit_shared_list", "niblit_memory_remember",
                      "niblit_market_desk_read", "niblit_list_tasks", "niblit_list_runs"):
        assert tool_name in approved


def test_governed_identities_cannot_list_repositories(facade):
    for principal_id in ("chatgpt.user", "antigravity.user", "freebuff.user"):
        envelope = facade.invoke(principal(principal_id), tool_name="niblit_list_repositories")
        assert envelope["ok"] is False
        assert envelope["reason_code"] == "role_not_permitted"
        assert facade.recorder.calls == []


def test_task_and_run_status_are_read_only_projections(facade):
    caller = principal("chatgpt.user")
    tasks = facade.invoke(caller, tool_name="niblit_list_tasks", workspace_id="planning")
    assert tasks["ok"] is True and tasks["status"] == "success"
    assert isinstance(tasks["result"]["tasks"], list)
    runs = facade.invoke(caller, tool_name="niblit_list_runs", workspace_id="chat")
    assert runs["ok"] is True and runs["status"] == "success"
    assert isinstance(runs["result"]["runs"], list)
    assert facade.recorder.calls == []
    assert tasks["audit_recorded"] is True and runs["audit_recorded"] is True


def test_task_engine_rejects_unknown_step_capability(facade):
    envelope = facade.invoke(principal("freebuff.agent"), tool_name="niblit_create_task",
                             arguments={"intent": "do something", "steps": [
                                 {"capability": "niblit.not_a_capability"}]},
                             workspace_id="planning")
    assert envelope["ok"] is False
    assert "unknown capability" in (envelope["error"] or "")


def test_engineering_request_cannot_self_approve(facade):
    caller = principal("freebuff.engineering_operator")
    proposal = {"intent": "adjust connector",
                "steps": [{"capability": "niblit_system_status"}]}
    # The engineering operator cannot open the approval-gated request itself.
    refused = facade.invoke(caller, tool_name="niblit_request_engineering_change",
                            arguments=proposal, workspace_id="code")
    assert refused["status"] == "approval_required"

    envelope = facade.invoke(principal("human.operator"),
                             tool_name="niblit_request_engineering_change",
                             arguments=proposal, workspace_id="code")
    assert envelope["ok"] is True
    task_id = envelope["result"]["id"]
    with pytest.raises(FacadeError) as excinfo:
        facade.control_task(caller, task_id, "approve", step=0)
    assert excinfo.value.code == "role_not_permitted"
    with pytest.raises(FacadeError) as excinfo:
        facade.control_task(caller, task_id, "run")
    assert excinfo.value.code == "role_not_permitted"


# ── REST boundary ───────────────────────────────────────────────────────────
@pytest.fixture()
def api(facade, monkeypatch, signing):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import external_api

    monkeypatch.setattr(external_api, "_facade", lambda: facade)
    app = FastAPI()
    app.include_router(external_api.router)
    return TestClient(app)


def test_rest_requires_authentication(api):
    for path in ("/v1/external/health", "/v1/external/capabilities",
                 "/v1/external/security/status", "/v1/external/workspaces"):
        response = api.get(path)
        assert response.status_code == 401, path
        assert response.headers["content-type"].startswith("application/problem+json")
        assert response.json()["code"] == "authentication_required"


def test_rest_refuses_an_invalid_token(api, signing):
    import jwt

    now = int(time.time())
    forged = jwt.encode({"sub": "freebuff.agent", "iss": ISSUER, "aud": AUDIENCE,
                         "iat": now, "exp": now + 600, "scope": "niblit.read"},
                        "wrong-key", algorithm="HS256")
    response = api.get("/v1/external/health",
                       headers={"Authorization": f"Bearer {forged}"})
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_signature"


def test_rest_health_reports_the_verified_principal(api, signing):
    response = api.get("/v1/external/health",
                       headers={"Authorization": f"Bearer {token('freebuff.agent')}"})
    assert response.status_code == 200
    body = response.json()
    assert body["principal"]["principal_id"] == "freebuff.agent"
    assert body["tools"]["executable"] > 0


def test_rest_capabilities_filters_by_role(api, signing):
    response = api.get("/v1/external/capabilities",
                       headers={"Authorization": f"Bearer {token('freebuff.agent')}"})
    body = response.json()
    assert response.status_code == 200
    approved = {item["tool_name"] for item in body["approved"]}
    assert "niblit_system_status" in approved
    assert "niblit_inspect_repository" not in approved


def test_rest_invoke_success_carries_trace_and_audit(api, signing):
    response = api.post("/v1/external/invoke",
                        json={"tool": "niblit_system_status", "arguments": {}},
                        headers={"Authorization": f"Bearer {token('freebuff.agent')}"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["ok"] is True
    assert body["principal_id"] == "freebuff.agent"
    assert body["audit_recorded"] is True
    assert body["governance"]["executor"] == "core_tool_runtime.execute_governed_command"


def test_rest_invocation_extracts_w3c_trace_headers(api, signing, monkeypatch):
    from modules import telemetry

    observed = {}
    original = telemetry.use_remote_context

    from contextlib import contextmanager

    @contextmanager
    def capture(headers):
        observed["traceparent"] = headers.get("traceparent")
        observed["tracestate"] = headers.get("tracestate")
        with original(headers):
            yield

    monkeypatch.setattr(telemetry, "use_remote_context", capture)
    traceparent = "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01"
    response = api.post(
        "/v1/external/invoke",
        json={"tool": "niblit_system_status", "arguments": {}},
        headers={"Authorization": f"Bearer {token('freebuff.agent')}",
                 "traceparent": traceparent, "tracestate": "vendor=value"},
    )
    assert response.status_code == 200, response.text
    assert observed == {"traceparent": traceparent, "tracestate": "vendor=value"}


def test_rest_rejects_identity_fields_in_request_body(api, signing):
    response = api.post("/v1/external/invoke",
                        json={"tool": "niblit_system_status", "arguments": {},
                              "actor_id": "human.operator", "approved": True},
                        headers={"Authorization": f"Bearer {token('freebuff.agent')}"})
    assert response.status_code == 422
    assert response.json()["detail"][0]["type"] == "extra_forbidden"


def test_rest_denial_uses_problem_details(api, signing):
    response = api.post("/v1/external/invoke",
                        json={"tool": "niblit_inspect_repository",
                              "arguments": {"repository_id": "niblit-core"}},
                        headers={"Authorization": f"Bearer {token('freebuff.agent')}"})
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/problem+json")
    body = response.json()
    assert body["status"] == 403               # RFC 9457 status is the HTTP code
    assert body["execution_status"] == "denied"
    assert body["code"] == "role_not_permitted"
    assert body["capability_id"] == "niblit.repository.inspect"
    assert body["audit_recorded"] is True


def test_denied_external_approval_is_structured_not_execution_failed(api, facade, monkeypatch, signing):
    """A handler-enforced approval refusal stays 403/approval_denied end to end."""
    from mcp.server.mcpserver.exceptions import ToolError

    from modules.mcp_servers import niblit_gateway_server as gateway

    approval_id = "niblit-apr-denied-test"
    target_path = "D:/NiblitAIOS/workspace/ROADMAP.md"
    facade.recorder.status = "error"
    facade.recorder.error = "approval_denied"
    facade.recorder.result = {
        "ok": False, "status": "denied", "reason_code": "approval_denied",
        "error": "approval_denied", "target_path": target_path,
        "relative_path": "ROADMAP.md",
    }
    response = api.post(
        "/v1/external/invoke",
        json={"tool": "niblit_shared_edit",
              "workspace_id": "chat",
              "arguments": {"path": "ROADMAP.md", "old_text": "before",
                            "new_text": "after", "approval_id": approval_id}},
        headers={"Authorization": f"Bearer {token('chatgpt.user')}"},
    )
    assert response.status_code == 403
    body = response.json()
    assert body["code"] == "approval_denied"
    assert body["execution_status"] == "denied"
    assert body["approval_id"] == approval_id
    assert body["target_path"] == target_path
    assert body["detail"] == "approval_denied"
    assert "execution_failed" not in response.text
    audit = facade.recent_calls(1)[0]
    assert audit["execution_outcome"] == "denied"
    assert audit["reason_code"] == "approval_denied"
    assert audit["approval_id"] == approval_id
    assert audit["principal_id"] == "chatgpt.user"

    # The MCP gateway adapter receives that exact REST problem and raises a
    # clean structured ToolError instead of a generic execution failure.
    gateway_response = response
    monkeypatch.setenv("NIBLIT_EXTERNAL_TOKEN", token("chatgpt.user"))

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *args, **kwargs):
            return gateway_response

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)
    with pytest.raises(ToolError) as excinfo:
        gateway._call("niblit_shared_edit", {
            "path": "ROADMAP.md", "old_text": "before", "new_text": "after",
            "approval_id": approval_id,
        })
    mcp_body = json.loads(str(excinfo.value))
    assert mcp_body["ok"] is False
    assert mcp_body["status"] == "denied"
    assert mcp_body["reason_code"] == "approval_denied"
    assert mcp_body["http_status"] == 403
    assert mcp_body["approval_id"] == approval_id
    assert mcp_body["target_path"] == target_path
    assert mcp_body["error"] == "approval_denied"
    assert mcp_body["reason_code"] != "execution_failed"


def test_rest_refuses_unknown_origin_for_mutation(api, signing):
    response = api.post("/v1/external/invoke",
                        json={"tool": "niblit_system_status", "arguments": {}},
                        headers={"Authorization": f"Bearer {token('freebuff.agent')}",
                                 "Origin": "https://evil.example"})
    assert response.status_code == 403
    assert response.json()["code"] == "origin_refused"


def test_rest_openapi_is_31_and_scoped():
    from fastapi import FastAPI

    from modules import external_api

    app = FastAPI()
    app.include_router(external_api.router)
    document = external_api.external_openapi(app)
    assert document["openapi"] == "3.1.0"
    assert all(path.startswith("/v1/external") for path in document["paths"])
    assert document["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"


# ── MCP gateway ─────────────────────────────────────────────────────────────
def test_mcp_gateway_refuses_to_build_without_identity(monkeypatch):
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_SERVICE_TOKENS", raising=False)
    from modules.mcp_servers import niblit_gateway_server as gateway

    with pytest.raises(RuntimeError):
        gateway.build_server(require_http_auth=True)


def test_mcp_gateway_publishes_the_declared_tools(signing):
    from modules.mcp_servers import niblit_gateway_server as gateway

    server = gateway.build_server(require_http_auth=False)
    names = gateway.tool_names(server)
    # The historical R27/R28 Niblit surface is 18 tools; the separate desktop
    # control track adds four governed MCP tools to the aggregate gateway.
    expected = {entry["tool_name"] for entry in load_exposure()}
    assert set(names) == expected
    assert len([name for name in names if name.startswith("niblit_")]) >= 18
    # 14 MCP desktop tools + 10 read-only Desktop Commander gateway tools.
    assert len([name for name in names if name.startswith("desktop_")]) == 24
    assert "niblit_analyse_market" in names


def test_mcp_tool_forwards_the_verified_credential(monkeypatch, signing):
    """The gateway must use the verified token, never an identity in arguments."""
    from modules.mcp_servers import niblit_gateway_server as gateway

    monkeypatch.setenv("NIBLIT_EXTERNAL_TOKEN", token("freebuff.agent"))
    seen: dict[str, Any] = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"ready": True}, "status": "success"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json=None, headers=None):
            seen["url"] = url
            seen["json"] = json
            seen["headers"] = headers
            return FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)
    payload = gateway._call("niblit_system_status", {})
    assert payload["ok"] is True
    assert seen["url"].endswith("/v1/external/invoke")
    assert seen["headers"]["Authorization"].startswith("Bearer ")
    assert seen["json"] == {"tool": "niblit_system_status", "arguments": {}}


def test_mcp_tool_forwards_w3c_trace_context(monkeypatch, signing):
    from modules.mcp_servers import niblit_gateway_server as gateway

    monkeypatch.setenv("NIBLIT_EXTERNAL_TOKEN", token("freebuff.agent"))
    seen: dict[str, Any] = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"ok": True, "result": {"ready": True}, "status": "success"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, url, json=None, headers=None):
            seen["headers"] = headers
            return FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)
    context_token = gateway._TRACE_CONTEXT.set({
        "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
        "tracestate": "vendor=value",
    })
    try:
        gateway._call("niblit_system_status", {})
    finally:
        gateway._TRACE_CONTEXT.reset(context_token)
    assert seen["headers"]["traceparent"].startswith("00-0123456789abcdef")
    assert seen["headers"]["tracestate"] == "vendor=value"


def test_mcp_refusal_raises_tool_error_with_reason(monkeypatch, signing):
    from mcp.server.mcpserver.exceptions import ToolError

    from modules.mcp_servers import niblit_gateway_server as gateway

    monkeypatch.setenv("NIBLIT_EXTERNAL_TOKEN", token("freebuff.agent"))

    class FakeResponse:
        status_code = 403

        def json(self):
            return {"status": "denied", "reason_code": "role_not_permitted",
                    "capability_id": "niblit.repository.inspect"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def post(self, *a, **kw):
            return FakeResponse()

    import httpx

    monkeypatch.setattr(httpx, "Client", FakeClient)
    with pytest.raises(ToolError) as excinfo:
        gateway._call("niblit_inspect_repository", {"repository_id": "niblit-core"})
    body = json.loads(str(excinfo.value))
    assert body["reason_code"] == "role_not_permitted"
    assert body["status"] == "denied"


def test_mcp_refuses_without_a_credential(monkeypatch):
    from mcp.server.mcpserver.exceptions import ToolError

    from modules.mcp_servers import niblit_gateway_server as gateway

    monkeypatch.delenv("NIBLIT_EXTERNAL_TOKEN", raising=False)
    with pytest.raises(ToolError):
        gateway._call("niblit_system_status", {})


# ── R27 latency: startup warm-up and the reconciled-view cache ───────────────
def test_reconcile_ttl_is_configurable(monkeypatch):
    from modules import external_capability_facade as facade_module

    monkeypatch.delenv("NIBLIT_EXTERNAL_RECONCILE_TTL", raising=False)
    assert facade_module.reconcile_ttl_seconds() == facade_module.DEFAULT_RECONCILE_TTL
    monkeypatch.setenv("NIBLIT_EXTERNAL_RECONCILE_TTL", "0")
    assert facade_module.reconcile_ttl_seconds() == 0.0
    monkeypatch.setenv("NIBLIT_EXTERNAL_RECONCILE_TTL", "2.5")
    assert facade_module.reconcile_ttl_seconds() == 2.5
    monkeypatch.setenv("NIBLIT_EXTERNAL_RECONCILE_TTL", "not-a-number")
    assert facade_module.reconcile_ttl_seconds() == facade_module.DEFAULT_RECONCILE_TTL


def test_live_view_is_cached_then_invalidated(monkeypatch):
    """Two reads inside the TTL derive availability once, not twice."""
    from modules import core_tool_runtime, external_capability_facade as facade_module

    calls = {"available": 0}

    class _Loop:
        def allowed_tool_names(self):
            return ["status"]

        _schemas = {"status": {"function": {"parameters": {"type": "object"}}}}

    def _availability(_core):
        calls["available"] += 1
        return True

    monkeypatch.setitem(core_tool_runtime.GOVERNED_COMMAND_METADATA, "status",
                        {"availability": _availability, "side_effect_level": "read_only",
                         "requires_authorization": False, "risk_class": "low",
                         "allowed_workspaces": ["chat"]})
    monkeypatch.setattr(core_tool_runtime, "get_existing_governed_tool_loop", lambda: _Loop())

    facade = facade_module.CapabilityFacade(core_getter=lambda: object())
    monkeypatch.setenv("NIBLIT_EXTERNAL_RECONCILE_TTL", "30")
    facade.reconciled()
    facade.reconciled()
    assert calls["available"] == 1
    facade.invalidate()
    facade.reconciled()
    assert calls["available"] == 2


def test_warmup_records_stages_and_state(monkeypatch):
    from modules import core_tool_runtime, external_capability_facade as facade_module

    monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop",
                        lambda core_getter=None: None)
    facade = facade_module.CapabilityFacade(core_getter=lambda: object())
    monkeypatch.setattr(facade, "reconciled", lambda: [])

    assert facade.warmup_state()["state"] == "not_started"
    info = facade.warmup()
    assert info["state"] == "ready"
    assert {"core_ms", "governed_loop_ms", "reconciled_ms"} <= set(info["stages"])
    assert info["total_ms"] >= 0
    assert facade.warmup_state()["state"] == "ready"


def test_warmup_is_single_flight_and_reports_running_state(monkeypatch, tmp_path):
    from modules import core_tool_runtime, external_capability_facade as facade_module

    entered = threading.Event()
    release = threading.Event()
    calls = {"core": 0, "loop": 0}

    def core_getter():
        calls["core"] += 1
        return object()

    def slow_loop(core_getter=None):
        calls["loop"] += 1
        entered.set()
        assert release.wait(5), "the test did not release the warm-up"
        return object()

    monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop", slow_loop)
    facade = facade_module.CapabilityFacade(
        db_path=tmp_path / "warmup.sqlite3", core_getter=core_getter)
    monkeypatch.setattr(facade, "reconciled", lambda: [])

    results: list[dict[str, Any]] = []
    first = threading.Thread(target=lambda: results.append(facade.warmup()))
    second = threading.Thread(target=lambda: results.append(facade.warmup()))
    first.start()
    assert entered.wait(5), "the first warm-up never started"
    second.start()
    time.sleep(0.1)
    assert facade.warmup_state()["state"] == "running"
    assert facade.wait_for_warmup(0.05) is False
    assert calls == {"core": 1, "loop": 1}

    release.set()
    first.join(10)
    second.join(10)
    assert not first.is_alive() and not second.is_alive()
    assert calls == {"core": 1, "loop": 1}, "concurrent warm-up must build once"
    assert len(results) == 2
    assert all(item["state"] == "ready" for item in results)
    assert results[0]["at"] == results[1]["at"]
    assert facade.wait_for_warmup(1.0) is True
    assert facade.warmup_state()["state"] == "ready"


def test_first_shared_edit_call_waits_for_warmup_and_returns_pending_approval(
        tmp_path, monkeypatch, signing):
    """The first post-restart call must wait for warm-up outside its tool
    timeout and return the pending approval, not capability_timeout."""
    import types

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from modules import core_tool_runtime, external_api
    from modules import external_capability_facade as facade_module

    entered = threading.Event()
    release = threading.Event()
    loop = types.SimpleNamespace(
        allowed_tool_names=lambda: ["shared_edit"],
        _schemas={"shared_edit": {"type": "function", "function": {
            "parameters": {"type": "object", "properties": {},
                           "additionalProperties": False}}}},
    )

    def slow_loop(core_getter=None):
        entered.set()
        assert release.wait(5), "the test did not release the warm-up"
        return loop

    approval = {
        "ok": False, "status": "approval_required",
        "reason_code": "approval_required",
        "error": "operator approval required; approve this request in Niblit and retry the same call with approval_id",
        "approval_id": "apr-cold-start", "action_digest": "digest-1",
        "approval_expires_at": "2026-12-23T00:00:00Z",
        "target_path": "D:/NiblitAIOS/workspace/ROADMAP.md",
    }
    dispatched: list[tuple[str, dict[str, Any], str, str]] = []

    def dispatch(*, command, arguments, workspace_id, actor_id, request_id):
        dispatched.append((command, arguments, workspace_id, actor_id))
        return {"status": "error", "result": approval, "error": approval["error"],
                "duration_ms": 2.0}

    monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop", slow_loop)
    monkeypatch.setattr(core_tool_runtime, "get_existing_governed_tool_loop", lambda: loop)
    facade = facade_module.CapabilityFacade(
        db_path=tmp_path / "cold-start.sqlite3", dispatch=dispatch,
        core_getter=lambda: types.SimpleNamespace())
    original_tool = facade.tool

    def short_timeout_tool(name):
        record = original_tool(name)
        if record and record.get("tool_name") == "niblit_shared_edit":
            record = {**record, "timeout_seconds": 0.2}
        return record

    monkeypatch.setattr(facade, "tool", short_timeout_tool)
    monkeypatch.setattr(external_api, "_facade", lambda: facade)
    app = FastAPI()
    app.include_router(external_api.router)
    client = TestClient(app)

    warm_thread = threading.Thread(target=facade.warmup)
    warm_thread.start()
    assert entered.wait(5), "startup warm-up never began"

    def release_warmup_later() -> None:
        time.sleep(0.6)
        release.set()

    releaser = threading.Thread(target=release_warmup_later, daemon=True)
    releaser.start()
    response = client.post(
        "/v1/external/invoke",
        json={"tool": "niblit_shared_edit", "arguments": {
            "path": "ROADMAP.md", "old_text": "old", "new_text": "new"}},
        headers={"Authorization": f"Bearer {token('freebuff.agent')}"},
    )
    warm_thread.join(10)
    releaser.join(10)

    assert response.status_code == 409, response.text
    body = response.json()
    assert body["code"] == "approval_required"
    assert body["execution_status"] == "approval_required"
    assert body["approval_id"] == "apr-cold-start"
    assert body["action_digest"] == "digest-1"
    assert body["governance"]["governed_command"] == "shared_edit"
    assert len(dispatched) == 1
    assert dispatched[0][0] == "shared_edit"
    assert facade.warmup_state()["state"] == "ready"


def test_external_warmup_is_on_by_default_and_can_be_disabled(tmp_path):
    import os
    import subprocess
    import sys

    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    code = """
import json, sys, threading, types
import modules.external_capability_facade as f
release = threading.Event()
def warmup():
    release.wait(5)
    return {'state': 'ready', 'total_ms': 0.0, 'stages': {}}
f.get_facade = lambda: types.SimpleNamespace(warmup=warmup)
import server
print(json.dumps({
    'started': bool(server._EXTERNAL_WARMUP_STARTED),
    'threads': [t.name for t in threading.enumerate() if t.name == 'niblit-external-warmup'],
    'heavy': [m for m in ('modules.vector_store', 'modules.trading_brain',
                          'sentence_transformers') if m in sys.modules],
}))
release.set()
"""
    base_env = os.environ.copy()
    base_env["NIBLIT_DATA_DIR"] = str(tmp_path)
    base_env["NIBLIT_EXTERNAL_RETENTION"] = "0"

    default_env = dict(base_env)
    default_env.pop("NIBLIT_EXTERNAL_WARMUP", None)
    default_result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(root), env=default_env,
        capture_output=True, text=True, timeout=60)
    assert default_result.returncode == 0, default_result.stderr[-500:]
    payload = json.loads([
        row for row in default_result.stdout.splitlines() if row.startswith("{")
    ][-1])
    assert payload["started"] is True
    assert payload["threads"] == ["niblit-external-warmup"]
    assert payload["heavy"] == []

    disabled_env = dict(base_env)
    disabled_env["NIBLIT_EXTERNAL_WARMUP"] = "0"
    disabled_result = subprocess.run(
        [sys.executable, "-c", code], cwd=str(root), env=disabled_env,
        capture_output=True, text=True, timeout=60)
    assert disabled_result.returncode == 0, disabled_result.stderr[-500:]
    disabled_payload = json.loads([
        row for row in disabled_result.stdout.splitlines() if row.startswith("{")
    ][-1])
    assert disabled_payload["started"] is False
    assert disabled_payload["threads"] == []
    assert disabled_payload["heavy"] == []


def test_warmup_failure_is_recorded_not_raised(monkeypatch):
    from modules import core_tool_runtime, external_capability_facade as facade_module

    def _boom(core_getter=None):
        raise RuntimeError("loop build failed")

    monkeypatch.setattr(core_tool_runtime, "get_governed_tool_loop", _boom)
    facade = facade_module.CapabilityFacade(core_getter=lambda: object())
    info = facade.warmup()
    assert info["state"] == "failed"
    assert info["stages"]["error"] == "RuntimeError"


def test_stale_view_is_served_while_refresh_runs(monkeypatch):
    """Past the TTL a read answers from cache and refreshes in the background."""
    import threading
    import time as _time

    from modules import core_tool_runtime, external_capability_facade as facade_module

    calls = {"started": 0, "done": 0}
    armed = {"slow": False}
    refresh_running = threading.Event()
    release_refresh = threading.Event()

    class _Loop:
        def allowed_tool_names(self):
            return ["status"]

        _schemas = {"status": {"function": {"parameters": {"type": "object"}}}}

    def _availability(_core):
        calls["started"] += 1
        if armed["slow"]:
            # Hold the rebuild open: a read that waits for it cannot return
            # while ``done`` is still 1, so this proves non-blocking by
            # observation rather than by a wall-clock budget.
            refresh_running.set()
            release_refresh.wait(10)
        calls["done"] += 1
        return True

    monkeypatch.setitem(core_tool_runtime.GOVERNED_COMMAND_METADATA, "status",
                        {"availability": _availability, "side_effect_level": "read_only",
                         "requires_authorization": False, "risk_class": "low",
                         "allowed_workspaces": ["chat"]})
    monkeypatch.setattr(core_tool_runtime, "get_existing_governed_tool_loop", lambda: _Loop())
    monkeypatch.setenv("NIBLIT_EXTERNAL_RECONCILE_TTL", "0.05")

    facade = facade_module.CapabilityFacade(core_getter=lambda: object())
    facade.reconciled()
    assert calls["done"] == 1
    _time.sleep(0.1)

    armed["slow"] = True
    try:
        facade.reconciled()
        assert refresh_running.wait(2), "the background refresh must start"
        assert calls["done"] == 1, "the stale read must serve the cached view"
    finally:
        release_refresh.set()

    deadline = _time.time() + 3
    while calls["done"] < 2 and _time.time() < deadline:
        _time.sleep(0.02)
    assert calls["done"] >= 2, "the background refresh must eventually run"

def test_normalized_task_steps_resolve_core_governance_and_preserve_legacy(facade):
    operator = principal("human.operator")
    engine = facade._engine()
    normalized = facade._create_task(
        engine, operator,
        {"intent": "normalized task", "steps": [{
            "capability_id": "niblit.system.status",
            "workspace_id": "code",
            "approval_id": "",
            "metadata": {"note": "read system status"},
            "arguments": {},
        }]},
        engineering=False, default_workspace_id="planning",
    )
    assert normalized["status"] == "success"
    step = normalized["result"]["steps"][0]
    assert step["capability"] == "status"
    assert step["workspace_id"] == "code"
    assert step["governance"]["capability_id"] == "niblit.system.status"
    assert step["governance"]["side_effect_level"] == "read_only"

    rejected_override = facade._create_task(
        engine, operator,
        {"intent": "override attempt", "steps": [{
            "capability_id": "niblit.system.status",
            "workspace_id": "code",
            "metadata": {"roles": ["niblit.operator"]},
            "arguments": {},
        }]},
        engineering=False, default_workspace_id="planning",
    )
    assert rejected_override["status"] == "rejected"

    rejected_approval = facade._create_task(
        engine, operator,
        {"intent": "caller approval attempt", "steps": [{
            "capability_id": "niblit.system.status",
            "workspace_id": "code",
            "approval_id": "caller-supplied",
            "arguments": {},
        }]},
        engineering=False, default_workspace_id="planning",
    )
    assert rejected_approval["status"] == "rejected"

    legacy = facade._create_task(
        engine, operator,
        {"intent": "legacy task", "steps": [{
            "capability": "niblit_system_status", "arguments": {},
        }]},
        engineering=False, default_workspace_id="code",
    )
    assert legacy["status"] == "success"
    assert legacy["result"]["steps"][0]["workspace_id"] == "code"


def test_discovery_reads_observe_the_bound_core_without_constructing_one(monkeypatch, tmp_path):
    """External discovery/health must not boot the runtime as a side effect.

    ``core_bound`` is a status field, and availability is derived on every
    discovery read. Both must see the Core that is bound (here: none) instead
    of constructing one, so a single unauthenticated-shaped status call cannot
    start schedulers and providers.
    """
    import server
    from modules import core_tool_runtime, external_capability_facade as facade_module

    class _ExplodingCore:
        def __init__(self):
            raise AssertionError("a discovery read constructed NiblitCore")

    class _Loop:
        _schemas = {"status": {"function": {"parameters": {"type": "object",
                                                          "properties": {}}}}}

        def allowed_tool_names(self):
            return ["status"]

    seen: list[Any] = []
    monkeypatch.setattr(server, "_core", None)
    monkeypatch.setattr(server, "NiblitCore", _ExplodingCore)
    monkeypatch.setattr(core_tool_runtime, "get_existing_governed_tool_loop", lambda: _Loop())
    monkeypatch.setitem(core_tool_runtime.GOVERNED_COMMAND_METADATA, "status", {
        "availability": lambda core: seen.append(core) or core is not None,
        "side_effect_level": "read_only",
        "requires_authorization": False,
        "risk_class": "low",
        "allowed_workspaces": ["chat"],
    })

    facade = facade_module.CapabilityFacade(db_path=tmp_path / "read-only.sqlite3")

    assert facade.core_bound() is False
    items = facade.reconciled()
    assert items
    assert seen == [None]
    assert all(item["executable"] is False
               for item in items if item["executor"] == "governed")
    assert server.bound_core() is None
