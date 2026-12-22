"""One-approval MCP reconnection policy tests."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import sqlite3
import time

import pytest

os.environ.setdefault("NIBLIT_EXTERNAL_JWT_SECRET", "test-signing-key-not-a-secret")
os.environ.setdefault("NIBLIT_EXTERNAL_ISSUER", "http://127.0.0.1:8794")
os.environ.setdefault("NIBLIT_EXTERNAL_AUDIENCE", "niblit-mcp-gateway")


def _make_provider(tmp_path, monkeypatch, subject: str | None = None):
    from modules import external_identity, external_oauth

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path / "gateway"))
    monkeypatch.setenv("NIBLIT_REAUTH_POLICY_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET", "test-signing-key-not-a-secret")
    monkeypatch.setenv("NIBLIT_EXTERNAL_ISSUER", "http://127.0.0.1:8794")
    monkeypatch.setenv("NIBLIT_EXTERNAL_AUDIENCE", "niblit-mcp-gateway")
    monkeypatch.setenv("NIBLIT_EXTERNAL_CONSENT_CODE", "correct-horse-battery")
    monkeypatch.delenv("NIBLIT_EXTERNAL_OAUTH", raising=False)
    if subject:
        monkeypatch.setenv("NIBLIT_EXTERNAL_OAUTH_SUBJECT", subject)
    else:
        monkeypatch.delenv("NIBLIT_EXTERNAL_OAUTH_SUBJECT", raising=False)
    monkeypatch.setattr(external_oauth, "provider_singleton", None)
    assert external_identity.configured()
    return external_oauth.NiblitOAuthProvider()


@pytest.fixture()
def oauth(tmp_path, monkeypatch):
    return _make_provider(tmp_path, monkeypatch)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _client(provider, name: str = "ChatGPT"):
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

    from modules import external_oauth

    metadata = OAuthClientMetadata.model_validate({
        "client_name": name,
        "redirect_uris": ["http://127.0.0.1:33418/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": " ".join(external_oauth.max_scopes()),
    })
    info = OAuthClientInformationFull.model_validate({
        **metadata.model_dump(), "client_id": "client-" + secrets.token_hex(6),
        "client_id_issued_at": int(time.time()), "client_secret": None,
        "client_secret_expires_at": None})
    asyncio.run(provider.register_client(info))
    return info


def _start(provider, client, *, scope: str | None = None):
    from pydantic import AnyUrl

    from mcp.server.auth.provider import AuthorizationParams

    _verifier, challenge = _pkce()
    params = AuthorizationParams(
        state="state-123", scopes=scope.split() if scope else None,
        code_challenge=challenge, redirect_uri=AnyUrl(str(client.redirect_uris[0])),
        redirect_uri_provided_explicitly=True, resource="http://127.0.0.1:8794")
    url = asyncio.run(provider.authorize(client, params))
    return url, _verifier


def _audit(provider):
    con = sqlite3.connect(str(provider.store.path))
    rows = con.execute("SELECT event, outcome FROM oauth_audit ORDER BY id").fetchall()
    con.close()
    return rows


def test_without_policy_file_request_stays_pending(oauth):
    client = _client(oauth)
    url, _ = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")
    assert "code=" not in url


def test_boot_approval_auto_approves_listed_client(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_approval(hours=12, allow_clients=["ChatGPT"],
                                     max_scopes=["niblit.read"], now=time.time())
    client = _client(oauth)
    url, verifier = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:33418/callback")
    assert "code=" in url and "state=state-123" in url
    rows = _audit(oauth)
    assert ("authorize.auto_approved", "auto_approved_reauth") in rows
    assert ("authorize.approved", "allowed") in rows
    code = url.split("code=")[1].split("&")[0]
    auth_code = asyncio.run(oauth.load_authorization_code(client, code))
    assert auth_code is not None
    token = asyncio.run(oauth.exchange_authorization_code(client, auth_code))
    assert token.access_token.startswith("niblit_at_")


def test_unknown_client_stays_pending(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_approval(hours=12, allow_clients=["ChatGPT"],
                                     max_scopes=["niblit.read"], now=time.time())
    client = _client(oauth, name="Unknown App")
    url, _ = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")
    assert not any(event == "authorize.auto_approved" for event, _ in _audit(oauth))


def test_expired_approval_file_stays_pending(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_approval(hours=12, allow_clients=["ChatGPT"],
                                     max_scopes=["niblit.read"],
                                     now=time.time() - 13 * 3600)
    client = _client(oauth)
    url, _ = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")


def test_scope_over_cap_stays_pending(tmp_path, monkeypatch):
    from modules import mcp_reauth_policy

    provider = _make_provider(tmp_path, monkeypatch, subject="gemini.collaborator")
    mcp_reauth_policy.write_approval(hours=12, allow_clients=["Gemini"],
                                     max_scopes=["niblit.read"], now=time.time())
    client = _client(provider, name="Gemini")
    url, _ = _start(provider, client,
                    scope="niblit.read niblit.engineering offline_access")
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")
    assert not any(event == "authorize.auto_approved" for event, _ in _audit(provider))


def test_ttl_over_cap_stays_pending(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_approval(hours=12, allow_clients=["ChatGPT"],
                                     max_scopes=["niblit.read"],
                                     max_ttl_seconds=60, now=time.time())
    client = _client(oauth)
    url, _ = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")


def test_afk_switch_auto_approves_with_afk_outcome(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_afk(enabled=True, hours=8, allow_clients=["ChatGPT"],
                                max_scopes=["niblit.read"], now=time.time())
    client = _client(oauth)
    url, _ = _start(oauth, client)
    assert "code=" in url
    rows = _audit(oauth)
    assert ("authorize.auto_approved", "auto_approved_afk") in rows


def test_afk_switch_off_stays_pending(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_afk(enabled=False, hours=8, allow_clients=["ChatGPT"],
                                max_scopes=["niblit.read"], now=time.time())
    client = _client(oauth)
    url, _ = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")


def test_expired_afk_file_stays_pending(oauth):
    from modules import mcp_reauth_policy

    mcp_reauth_policy.write_afk(enabled=True, hours=8, allow_clients=["ChatGPT"],
                                max_scopes=["niblit.read"],
                                now=time.time() - 9 * 3600)
    client = _client(oauth)
    url, _ = _start(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")
