"""R27: OAuth 2.1 authorization server tests (SDK handlers, real protocol)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import time

import pytest

os.environ.setdefault("NIBLIT_EXTERNAL_JWT_SECRET", "test-signing-key-not-a-secret")
os.environ.setdefault("NIBLIT_EXTERNAL_ISSUER", "http://127.0.0.1:8794")
os.environ.setdefault("NIBLIT_EXTERNAL_AUDIENCE", "niblit-mcp-gateway")


@pytest.fixture()
def oauth(tmp_path, monkeypatch):
    from modules import external_identity, external_oauth

    monkeypatch.setenv("NIBLIT_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NIBLIT_EXTERNAL_JWT_SECRET", "test-signing-key-not-a-secret")
    monkeypatch.setenv("NIBLIT_EXTERNAL_ISSUER", "http://127.0.0.1:8794")
    monkeypatch.setenv("NIBLIT_EXTERNAL_AUDIENCE", "niblit-mcp-gateway")
    monkeypatch.setenv("NIBLIT_EXTERNAL_CONSENT_CODE", "correct-horse-battery")
    monkeypatch.delenv("NIBLIT_EXTERNAL_OAUTH", raising=False)
    monkeypatch.setattr(external_oauth, "provider_singleton", None)
    assert external_identity.configured()
    return external_oauth.get_provider()


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _client(provider, redirect_uri: str = "http://127.0.0.1:33418/callback"):
    import asyncio

    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

    from modules import external_oauth

    metadata = OAuthClientMetadata.model_validate({
        "client_name": "ChatGPT",
        "redirect_uris": [redirect_uri],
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


def _authorize(provider, client, *, scope: str | None = None, resource: str | None = None):
    import asyncio

    from pydantic import AnyUrl

    from mcp.server.auth.provider import AuthorizationParams

    _verifier, challenge = _pkce()
    params = AuthorizationParams(
        state="state-123", scopes=scope.split() if scope else None,
        code_challenge=challenge, redirect_uri=AnyUrl(client.redirect_uris[0]),
        redirect_uri_provided_explicitly=True,
        resource=resource or "http://127.0.0.1:8794")
    url = asyncio.run(provider.authorize(client, params))
    request_id = url.split("request_id=")[1]
    return url, request_id, _verifier


def test_authorize_redirects_to_consent_not_a_code(oauth):
    client = _client(oauth)
    url, request_id, _ = _authorize(oauth, client)
    assert url.startswith("http://127.0.0.1:8794/consent?request_id=")
    assert "code=" not in url
    record = oauth.pending(request_id)
    assert record["status"] == "pending"
    assert record["client_id"] == client.client_id


def test_approve_issues_single_use_code_and_exchanges_for_tokens(oauth):
    import asyncio

    client = _client(oauth)
    _url, request_id, verifier = _authorize(oauth, client)
    redirect = oauth.approve(request_id)
    assert redirect.startswith(str(client.redirect_uris[0]))
    assert "code=" in redirect and "state=state-123" in redirect
    code = redirect.split("code=")[1].split("&")[0]

    auth_code = asyncio.run(oauth.load_authorization_code(client, code))
    assert auth_code is not None and auth_code.code_challenge
    token = asyncio.run(oauth.exchange_authorization_code(client, auth_code))
    assert token.access_token.startswith("niblit_at_")
    assert token.refresh_token and token.refresh_token.startswith("niblit_rt_")
    assert token.expires_in and token.expires_in > 0
    assert "niblit.read" in (token.scope or "").split()

    # Code is single use.
    again = asyncio.run(oauth.load_authorization_code(client, code))
    assert again is None


def test_consent_code_and_denial_paths(oauth):
    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    denied = oauth.deny(request_id)
    assert "error=access_denied" in denied
    with pytest.raises(LookupError):
        oauth.approve(request_id)


def test_unknown_request_expired_and_state(oauth):
    with pytest.raises(LookupError):
        oauth.pending("nope") or oauth.approve("nope")
    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    record = oauth.pending(request_id)
    assert record["state"] == "state-123"
    # Expire it.
    import sqlite3

    with sqlite3.connect(str(oauth.store.path)) as connection:
        connection.execute("UPDATE oauth_requests SET expires_at=? WHERE request_id=?",
                           (time.time() - 1, request_id))
    assert oauth.pending(request_id)["expired"] is True
    with pytest.raises(TimeoutError):
        oauth.approve(request_id)


def test_access_token_resolves_to_the_configured_subject(oauth):
    import asyncio

    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    code = oauth.approve(request_id).split("code=")[1].split("&")[0]
    auth_code = asyncio.run(oauth.load_authorization_code(client, code))
    issued = asyncio.run(oauth.exchange_authorization_code(client, auth_code))

    access = asyncio.run(oauth.load_access_token(issued.access_token))
    assert access is not None
    assert access.subject == "chatgpt.user"
    assert access.resource == "http://127.0.0.1:8794"
    from modules import external_oauth

    assert set(access.scopes).issubset(set(external_oauth.max_scopes()))

    principal = oauth.resolve(issued.access_token)
    assert principal is not None
    assert principal.principal_id == "chatgpt.user"
    assert principal.role == "niblit.engineering_operator"
    assert principal.has_scope("niblit.read")
    assert principal.has_scope("niblit.engineering")
    assert not principal.has_scope("niblit.approve")
    assert principal.may_use_workspace("research")
    assert not principal.may_use_workspace("control")


def test_refresh_rotates_and_revokes_the_family(oauth):
    import asyncio
    import sqlite3

    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    code = oauth.approve(request_id).split("code=")[1].split("&")[0]
    issued = asyncio.run(oauth.exchange_authorization_code(
        client, asyncio.run(oauth.load_authorization_code(client, code))))

    refresh = asyncio.run(oauth.load_refresh_token(client, issued.refresh_token))
    rotated = asyncio.run(oauth.exchange_refresh_token(client, refresh, []))
    assert rotated.access_token != issued.access_token
    assert rotated.refresh_token != issued.refresh_token
    # Old access token is dead. Old refresh token stays valid for the 60 s grace window.
    assert asyncio.run(oauth.load_access_token(issued.access_token)) is None
    assert asyncio.run(oauth.load_refresh_token(client, issued.refresh_token)) is not None
    assert asyncio.run(oauth.load_access_token(rotated.access_token)) is not None
    # After the grace window the old refresh token is refused.
    from modules import external_oauth
    with sqlite3.connect(str(oauth.store.path)) as connection:
        connection.execute("UPDATE oauth_tokens SET rotated_at=rotated_at-61 WHERE token_hash=?",
                           (external_oauth._digest(issued.refresh_token),))
    assert asyncio.run(oauth.load_refresh_token(client, issued.refresh_token)) is None

    asyncio.run(oauth.revoke_token(
        asyncio.run(oauth.load_access_token(rotated.access_token))))
    assert asyncio.run(oauth.load_access_token(rotated.access_token)) is None


def test_scopes_cannot_exceed_the_subject_ceiling(oauth):
    import asyncio

    from mcp.server.auth.provider import AuthorizeError

    client = _client(oauth)
    with pytest.raises(AuthorizeError) as excinfo:
        _authorize(oauth, client, scope="niblit.approve")
    assert excinfo.value.error == "invalid_scope"


def test_foreign_resource_is_refused(oauth):
    from mcp.server.auth.provider import AuthorizeError

    client = _client(oauth)
    with pytest.raises(AuthorizeError) as excinfo:
        _authorize(oauth, client, resource="https://evil.example.com/mcp")
    assert excinfo.value.error == "invalid_target"


def test_registration_refuses_unsafe_redirect_uris(oauth):
    import asyncio

    from mcp.server.auth.provider import RegistrationError
    from mcp.shared.auth import OAuthClientInformationFull, OAuthClientMetadata

    for bad in ("https://app.example.com/cb?x=1#frag", "http://evil.example.com/cb",
                "https://user:pass@example.com/cb"):
        info = OAuthClientInformationFull.model_validate({
            "client_id": "c-" + secrets.token_hex(4),
            "client_name": "bad",
            "redirect_uris": [bad],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        })
        with pytest.raises(RegistrationError):
            asyncio.run(oauth.register_client(info))


def test_registration_accepts_loopback_and_metadata_is_consistent(oauth):
    client = _client(oauth, "http://127.0.0.1:49152/callback")
    stored = oauth.store.load_client(client.client_id)
    assert stored is not None and str(stored.redirect_uris[0]) == "http://127.0.0.1:49152/callback"
    health = oauth.health()
    assert health["authorization_endpoint"].endswith("/authorize")
    assert health["token_endpoint"].endswith("/token")
    assert health["registration_endpoint"].endswith("/register")
    assert health["revocation_endpoint"].endswith("/revoke")
    assert health["clients"] >= 1
    assert "niblit.read" in health["scopes_supported"]
    assert "offline_access" in health["scopes_supported"]



def test_offline_access_only_request_gets_connector_default_scopes(oauth):
    import asyncio

    from modules import external_oauth

    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client, scope="offline_access")
    record = oauth.pending(request_id)
    assert set(record["scopes"]) == set(external_oauth.max_scopes()) | {"offline_access"}
    code = oauth.approve(request_id).split("code=")[1].split("&")[0]
    issued = asyncio.run(oauth.exchange_authorization_code(
        client, asyncio.run(oauth.load_authorization_code(client, code))))
    access = asyncio.run(oauth.load_access_token(issued.access_token))
    assert access is not None
    assert set(access.scopes) == set(external_oauth.max_scopes()) | {"offline_access"}

    refresh = asyncio.run(oauth.load_refresh_token(client, issued.refresh_token))
    rotated = asyncio.run(oauth.exchange_refresh_token(client, refresh, ["offline_access"]))
    rotated_access = asyncio.run(oauth.load_access_token(rotated.access_token))
    assert rotated_access is not None
    assert set(rotated_access.scopes) == set(external_oauth.max_scopes()) | {"offline_access"}


def test_offline_access_is_protocol_only_and_survives_refresh(oauth):
    import asyncio

    client = _client(oauth)
    _url, request_id, _ = _authorize(
        oauth, client, scope="niblit.read offline_access")
    record = oauth.pending(request_id)
    assert set(record["scopes"]) == {"niblit.read", "offline_access"}

    code = oauth.approve(request_id).split("code=")[1].split("&")[0]
    issued = asyncio.run(oauth.exchange_authorization_code(
        client, asyncio.run(oauth.load_authorization_code(client, code))))
    access = asyncio.run(oauth.load_access_token(issued.access_token))
    assert access is not None
    assert set(access.scopes) == {"niblit.read", "offline_access"}

    principal = oauth.resolve(issued.access_token)
    assert principal is not None
    assert principal.scopes == frozenset({"niblit.read"})
    assert not principal.has_scope("offline_access")

    refresh = asyncio.run(oauth.load_refresh_token(client, issued.refresh_token))
    rotated = asyncio.run(oauth.exchange_refresh_token(client, refresh, []))
    assert set(rotated.scope.split()) == {"niblit.read", "offline_access"}

def test_niblit_credentials_still_verify_through_the_same_loader(oauth):
    import asyncio

    from modules import external_identity

    token = external_identity.issue_token("freebuff.engineering_operator", ttl_seconds=120)
    access = asyncio.run(oauth.load_access_token(token))
    assert access is not None
    assert access.subject == "freebuff.engineering_operator"
    assert "niblit.engineering" in access.scopes
    assert asyncio.run(oauth.load_access_token("not-a-credential")) is None


def test_consent_is_fail_closed_without_a_code(oauth, monkeypatch):
    from modules import external_oauth

    monkeypatch.delenv("NIBLIT_EXTERNAL_CONSENT_CODE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_CONSENT_CODE_FILE", raising=False)
    monkeypatch.delenv("NIBLIT_EXTERNAL_JWT_SECRET_FILE", raising=False)
    assert external_oauth.consent_configured() is False


def test_refresh_token_lifetime_is_bounded(oauth, monkeypatch):
    from modules import external_oauth

    monkeypatch.setenv("NIBLIT_EXTERNAL_OAUTH_REFRESH_TTL", str(10**12))
    assert external_oauth.refresh_ttl() == external_oauth.MAX_REFRESH_TTL_SECONDS


def test_expired_refresh_tokens_are_not_loaded(oauth):
    import asyncio
    import sqlite3

    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    code = oauth.approve(request_id).split("code=")[1].split("&")[0]
    issued = asyncio.run(oauth.exchange_authorization_code(
        client, asyncio.run(oauth.load_authorization_code(client, code))))
    with sqlite3.connect(str(oauth.store.path)) as connection:
        connection.execute("UPDATE oauth_tokens SET expires_at=? WHERE token_hash=?",
                           (time.time() - 1, hashlib.sha256(issued.refresh_token.encode()).hexdigest()))
    assert asyncio.run(oauth.load_refresh_token(client, issued.refresh_token)) is None


def test_oauth_can_be_disabled(oauth, monkeypatch):
    from modules import external_oauth

    monkeypatch.setenv("NIBLIT_EXTERNAL_OAUTH", "off")
    assert external_oauth.enabled() is False


def test_audit_rows_record_the_flow(oauth):
    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    oauth.approve(request_id)
    import sqlite3

    with sqlite3.connect(str(oauth.store.path)) as connection:
        events = [row[0] for row in connection.execute(
            "SELECT event FROM oauth_audit ORDER BY id")]
    assert "client.registered" in events
    assert "authorize.pending" in events
    assert "authorize.approved" in events


def test_store_holds_no_plaintext_tokens(oauth):
    import asyncio
    import sqlite3

    client = _client(oauth)
    _url, request_id, _ = _authorize(oauth, client)
    code = oauth.approve(request_id).split("code=")[1].split("&")[0]
    issued = asyncio.run(oauth.exchange_authorization_code(
        client, asyncio.run(oauth.load_authorization_code(client, code))))
    blob = open(str(oauth.store.path), "rb").read()
    for secret_value in (issued.access_token, issued.refresh_token, code):
        assert secret_value.encode() not in blob
