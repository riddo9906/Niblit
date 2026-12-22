"""Focused tests for the four Core approval routes."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import secrets
import time

import pytest

from modules import approval_authority, mcp_access_approvals, mcp_reauth_policy, training_run_approval


@pytest.fixture()
def approval_db(tmp_path, monkeypatch):
    monkeypatch.setattr(approval_authority, "_database_path", lambda: tmp_path / "core-approvals.sqlite3")
    monkeypatch.setattr(approval_authority, "_record_core_audit", lambda *args, **kwargs: True)
    return tmp_path / "core-approvals.sqlite3"


def test_training_absent_shows_none(tmp_path, monkeypatch, approval_db):
    monkeypatch.setenv("NIBLIT_TRAINING_PROPOSAL_FILE", str(tmp_path / "missing.json"))
    view = training_run_approval.view()
    assert view["present"] is False
    assert view["history"] == []
    with pytest.raises(training_run_approval.TrainingApprovalError) as exc:
        training_run_approval.issue()
    assert exc.value.code == "proposal_absent"


def test_training_issue_approve_never_consumes_or_starts(tmp_path, monkeypatch, approval_db):
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "train.jsonl").write_text('{"text":"hello"}\n', encoding="utf-8")
    proposal = tmp_path / "training-run.json"
    proposal.write_text(json.dumps({
        "dataset_path": str(dataset), "base_model": "qwen-test",
        "config": {"epochs": 1, "lr": 0.0001}, "expected_run_time": "12 minutes",
    }), encoding="utf-8")
    monkeypatch.setenv("NIBLIT_TRAINING_PROPOSAL_FILE", str(proposal))
    view = training_run_approval.view()
    assert view["present"] is True
    assert view["dataset_hash"] and len(view["dataset_hash"]) == 64
    assert view["config_hash"] and len(view["config_hash"]) == 64
    assert view["base_model"] == "qwen-test"
    issued = training_run_approval.issue()
    approval_id = issued["approval"]["approval_id"]
    digest = issued["action_digest"]
    assert issued["already_pending"] is False
    approved = training_run_approval.approve(approval_id, expected_action_digest=digest)
    assert approved["consumed"] is False and approved["run_started"] is False
    rows = training_run_approval.view()["history"]
    row = next(r for r in rows if r["id"] == approval_id)
    assert row["status"] == "approved" and row["consumed_at"] is None
    # A second decision on the same record is refused.
    with pytest.raises(training_run_approval.TrainingApprovalError):
        training_run_approval.deny(approval_id, expected_action_digest=digest)


def test_training_binding_refuses_changed_proposal(tmp_path, monkeypatch, approval_db):
    dataset = tmp_path / "dataset"
    dataset.mkdir()
    (dataset / "train.jsonl").write_text("a\n", encoding="utf-8")
    proposal = tmp_path / "training-run.json"
    proposal.write_text(json.dumps({"dataset_path": str(dataset), "base_model": "m", "config": {"epochs": 1}}), encoding="utf-8")
    monkeypatch.setenv("NIBLIT_TRAINING_PROPOSAL_FILE", str(proposal))
    issued = training_run_approval.issue()
    proposal.write_text(json.dumps({"dataset_path": str(dataset), "base_model": "m", "config": {"epochs": 2}}), encoding="utf-8")
    with pytest.raises(training_run_approval.TrainingApprovalError) as exc:
        training_run_approval.approve(issued["approval"]["approval_id"], expected_action_digest=issued["action_digest"])
    assert exc.value.code == "binding_mismatch"


def _provider(tmp_path, monkeypatch):
    from modules import external_identity, external_oauth
    monkeypatch.setenv("NIBLIT_REAUTH_POLICY_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET", "test-signing-key-not-a-secret")
    monkeypatch.setenv("NIBLIT_EXTERNAL_ISSUER", "http://127.0.0.1:8794")
    monkeypatch.setenv("NIBLIT_EXTERNAL_AUDIENCE", "niblit-mcp-gateway")
    monkeypatch.setenv("NIBLIT_EXTERNAL_CONSENT_CODE", "correct-horse-battery")
    monkeypatch.delenv("NIBLIT_EXTERNAL_OAUTH", raising=False)
    monkeypatch.setattr(external_oauth, "provider_singleton", None)
    assert external_identity.configured()
    path = tmp_path / "niblit-gateway" / "external_oauth.sqlite3"
    store = external_oauth._Store(path)
    return external_oauth.NiblitOAuthProvider(store=store)


def _pending(provider, name):
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata
    from pydantic import AnyUrl
    from mcp.server.auth.provider import AuthorizationParams
    from modules import external_oauth
    metadata = OAuthClientMetadata.model_validate({
        "client_name": name, "redirect_uris": ["http://127.0.0.1:33418/callback"],
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "token_endpoint_auth_method": "none", "scope": " ".join(external_oauth.max_scopes()),
    })
    info = OAuthClientInformationFull.model_validate({
        **metadata.model_dump(), "client_id": "client-" + secrets.token_hex(6),
        "client_id_issued_at": int(time.time()), "client_secret": None, "client_secret_expires_at": None})
    asyncio.run(provider.register_client(info))
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    params = AuthorizationParams(state="s", scopes=None, code_challenge=challenge,
                                 redirect_uri=AnyUrl(str(info.redirect_uris[0])),
                                 redirect_uri_provided_explicitly=True, resource="http://127.0.0.1:8794")
    url = asyncio.run(provider.authorize(info, params))
    request_id = url.split("request_id=")[1].split("&")[0]
    return info, request_id


def test_mcp_known_clients_and_approve_all_skips_unknown(tmp_path, monkeypatch):
    provider = _provider(tmp_path, monkeypatch)
    mcp_reauth_policy.write_approval(hours=-1, allow_clients=["ChatGPT"], max_scopes=["niblit.read"], now=time.time())
    known, known_req = _pending(provider, "ChatGPT")
    unknown, unknown_req = _pending(provider, "Unknown App")
    listing = mcp_access_approvals.list_access(tmp_path)
    assert listing["known_clients"] == ["ChatGPT"]
    pending = listing["gateways"][0]["pending"]
    assert {p["client_name"] for p in pending} == {"ChatGPT", "Unknown App"}
    result = mcp_access_approvals.approve_all(tmp_path)
    assert result["approved_count"] == 1
    assert result["skipped_count"] == 1
    assert result["skipped"][0]["client_name"] == "Unknown App"
    assert result["skipped"][0]["reason"] == "client_not_known"
    # Known request is settled; unknown stays pending.
    assert provider.pending(known_req)["status"] == "approved"
    assert provider.pending(unknown_req)["status"] == "pending"
    # Replay is refused.
    with pytest.raises(mcp_access_approvals.McpAccessError) as exc:
        mcp_access_approvals.decide("niblit-gateway", known_req, "approve",
                                    expected_client_id=known.client_id,
                                    expected_scopes=provider.pending(known_req)["scopes"], root=tmp_path)
    assert exc.value.code == "request_already_decided"


def test_mcp_afk_off_by_default_and_known_only(tmp_path, monkeypatch):
    _provider(tmp_path, monkeypatch)
    assert mcp_access_approvals.list_access(tmp_path)["afk"]["enabled"] is False
    with pytest.raises(mcp_access_approvals.McpAccessError) as exc:
        mcp_access_approvals.set_afk(True)
    assert exc.value.code == "known_clients_missing"
    mcp_reauth_policy.write_approval(hours=12, allow_clients=["ChatGPT"], max_scopes=["niblit.read"], now=time.time())
    result = mcp_access_approvals.set_afk(True, 1)
    assert result["enabled"] is True
    assert result["allow_clients"] == ["ChatGPT"]
    assert mcp_access_approvals.list_access(tmp_path)["afk"]["enabled"] is True
    off = mcp_access_approvals.set_afk(False)
    assert off["enabled"] is False


class _FakeLive:
    live_enabled = False
    def __init__(self):
        self.sent = []
        self.tickets = {}
    def status(self):
        return {"live_enabled": False, "orders": []}
    def preview(self, body):
        ticket = "ticket-" + secrets.token_hex(4)
        stored = {"ticket": ticket, "created": time.time(), "state": "preview",
                  "intent": {"symbol": body["symbol"], "action": body["action"]},
                  "request": {"symbol": body["symbol"], "volume": body["volume"], "price": 1.0},
                  "review": {"max_price_drift": 0.001}}
        self.tickets[ticket] = stored
        return {"ticket": ticket, "review": stored["review"], "expires_in": 30}
    def ticket_review(self, ticket):
        return self.tickets.get(ticket)
    def confirm(self, ticket):
        self.sent.append(ticket)
        return {"state": "filled", "mode": "live", "result": {"retcode": 10009}}


def test_live_preview_confirm_consumes_once_and_rebuilds(monkeypatch, approval_db):
    from modules import live_order_approval
    fake = _FakeLive()
    monkeypatch.setattr(live_order_approval, "_orders", lambda: fake)
    preview = live_order_approval.preview({"action": "open", "symbol": "EURUSDm", "side": "buy", "volume": 0.01})
    approval_id = preview["approval_id"]
    digest = preview["action_digest"]
    assert approval_id and digest
    # Tampered digest is refused before any approval or send.
    with pytest.raises(live_order_approval.LiveApprovalError) as exc:
        live_order_approval.confirm(approval_id, preview["ticket"], expected_action_digest="0" * 64)
    assert exc.value.code == "binding_mismatch"
    assert fake.sent == []
    result = live_order_approval.confirm(approval_id, preview["ticket"], expected_action_digest=digest)
    assert result["approval_consumed"] is True
    assert result["result"]["state"] == "filled"
    assert fake.sent == [preview["ticket"]]
    # Replay is refused and does not send again.
    with pytest.raises(live_order_approval.LiveApprovalError):
        live_order_approval.confirm(approval_id, preview["ticket"], expected_action_digest=digest)
    assert fake.sent == [preview["ticket"]]
