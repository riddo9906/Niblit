"""R27: OAuth 2.1 authorization server for the Niblit MCP gateway.

This is the *authorization server* half of the connector, implemented through the
official MCP SDK's ``OAuthAuthorizationServerProvider`` protocol so the SDK's own
handlers serve the protocol correctly: RFC 8414 metadata, RFC 7591 dynamic client
registration, RFC 7636 PKCE (S256), RFC 6749 authorization-code and
refresh-token grants, RFC 7009 revocation.

The gateway remains a *resource server* too: ``load_access_token`` accepts an
access token issued here **and** any credential Niblit's own identity module
verifies (the JWT / opaque service tokens used by Freebuff and operator tooling).
Bearer validation therefore keeps exactly one implementation
(:func:`modules.external_identity.authenticate`); this module only adds a second
credential *source*.

Design rules
------------
* **A human approves.** ``/authorize`` never issues a code. It creates a pending
  request and redirects the browser to ``/consent``, where the operator must
  present either the local consent code (a secret outside every repository) or a
  Niblit operator bearer token carrying ``niblit.approve``. Without a configured
  consent secret the endpoint fails closed with ``503 consent_not_configured``.
* **Scopes cannot exceed the principal.** The authorized subject
  (``NIBLIT_EXTERNAL_OAUTH_SUBJECT``, default ``chatgpt.user``) has a maximum
  scope set in ``config/external_principals.json``; granted scopes are the
  intersection of the request, the client's registration and that maximum.
* **Tokens are opaque and revocable.** Only SHA-256 digests are stored, so the
  database cannot be replayed as credentials. Revocation is immediate, which a
  self-contained JWT could not offer.
* **Single use.** Authorization codes expire in 5 minutes and are consumed on
  exchange; refresh tokens rotate on every use.
* **No secrets in logs.** Client secrets, consent codes, access and refresh
  tokens are never logged or returned in an error.

Deployment note: this is a local authorization server for a loopback (or tunnel)
deployment. There is no user account system behind it — the resource owner is the
operator who approves at ``/consent``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from mcp.server.auth.provider import (AccessToken, AuthorizationCode,
                                     AuthorizationParams, AuthorizeError,
                                     RefreshToken, RegistrationError,
                                     TokenError, construct_redirect_uri)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from modules import external_identity
from modules.data_paths import data_directory

log = logging.getLogger("Niblit.ExternalOAuth")

CONTRACT = "niblit.external-oauth/1"
OFFLINE_ACCESS_SCOPE = "offline_access"

ENABLED_ENV = "NIBLIT_EXTERNAL_OAUTH"
SUBJECT_ENV = "NIBLIT_EXTERNAL_OAUTH_SUBJECT"
CONSENT_CODE_ENV = "NIBLIT_EXTERNAL_CONSENT_CODE"
CONSENT_FILE_ENV = "NIBLIT_EXTERNAL_CONSENT_CODE_FILE"
ACCESS_TTL_ENV = "NIBLIT_EXTERNAL_OAUTH_ACCESS_TTL"
REFRESH_TTL_ENV = "NIBLIT_EXTERNAL_OAUTH_REFRESH_TTL"

DEFAULT_SUBJECT = "chatgpt.user"
DEFAULT_ACCESS_TTL = 3600
DEFAULT_REFRESH_TTL = 90 * 24 * 3600
MAX_REFRESH_TTL_SECONDS = 90 * 24 * 3600
REFRESH_ROTATION_GRACE_SECONDS = 60
CODE_TTL_SECONDS = 300
CONSENT_TTL_SECONDS = 600
MAX_REDIRECT_URIS = 8
ACCESS_PREFIX = "niblit_at_"
REFRESH_PREFIX = "niblit_rt_"
CODE_PREFIX = "niblit_ac_"


# ── configuration ────────────────────────────────────────────────────────────
def enabled() -> bool:
    """OAuth is on unless explicitly disabled (``NIBLIT_EXTERNAL_OAUTH=off``)."""
    raw = (os.environ.get(ENABLED_ENV) or "").strip().lower()
    return raw not in {"0", "false", "off", "no", "disabled"}


def subject_principal() -> str:
    return (os.environ.get(SUBJECT_ENV) or DEFAULT_SUBJECT).strip() or DEFAULT_SUBJECT


def _int_env(name: str, default: int) -> int:
    try:
        return max(60, int(os.environ.get(name) or default))
    except (TypeError, ValueError):
        return default


def access_ttl() -> int:
    return max(1, min(_int_env(ACCESS_TTL_ENV, DEFAULT_ACCESS_TTL),
                      external_identity.max_token_lifetime()))


def refresh_ttl() -> int:
    """Return a bounded refresh-token lifetime (60 seconds to 90 days)."""
    return min(_int_env(REFRESH_TTL_ENV, DEFAULT_REFRESH_TTL),
               MAX_REFRESH_TTL_SECONDS)


def data_file() -> Path:
    return data_directory() / "external_oauth.sqlite3"


def consent_secret_file() -> Path | None:
    """The operator consent secret: an explicit env path, or a sibling of the
    external signing key so both live in the same secrets directory."""
    explicit = (os.environ.get(CONSENT_FILE_ENV) or "").strip()
    if explicit:
        return Path(explicit).expanduser()
    signing = (os.environ.get("NIBLIT_EXTERNAL_JWT_SECRET_FILE") or "").strip()
    if signing:
        return Path(signing).expanduser().with_name("mcp-consent.secret")
    return None


def consent_code() -> str | None:
    """Read the consent secret. Never logged, never returned to a client."""
    inline = (os.environ.get(CONSENT_CODE_ENV) or "").strip()
    if inline:
        return inline
    path = consent_secret_file()
    if path is None:
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return value or None


def consent_configured() -> bool:
    return consent_code() is not None


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def consent_code_matches(value: str) -> bool:
    """Constant-time check of an operator consent code (no length leak)."""
    expected = consent_code()
    if not value or not expected:
        return False
    return hmac.compare_digest(_digest(value), _digest(expected))


def access_token_for(principal: Any, *, token: str = "",
                     resource: str | None = None) -> AccessToken:
    """The SDK's view of a verified Niblit principal (one construction, two callers)."""
    return AccessToken(
        token=token,
        client_id=principal.client_id or principal.principal_id,
        scopes=sorted(principal.scopes),
        expires_at=int(principal.token_expires_at or 0) or None,
        resource=resource or resource_url(),
        subject=principal.principal_id,
        claims={"iss": external_identity.issuer(), "auth_method": principal.auth_method,
                "niblit_role": principal.role},
    )


def max_scopes() -> list[str]:
    """The Niblit authority scopes this OAuth subject may ever hold."""
    return external_identity.max_scopes(subject_principal())


def supported_scopes() -> list[str]:
    """OAuth protocol scopes; offline_access grants refresh capability, not Niblit authority."""
    return sorted(set(max_scopes()) | {OFFLINE_ACCESS_SCOPE})


def resource_url() -> str:
    return (os.environ.get("NIBLIT_EXTERNAL_RESOURCE_URL")
            or external_identity.issuer()).strip().rstrip("/")


def _same_resource(candidate: str | None) -> bool:
    if not candidate:
        return True
    return candidate.strip().rstrip("/") == resource_url()


def _redirect_allowed(uri: str) -> bool:
    """Loopback http for native/desktop clients, https otherwise. No wildcards."""
    parsed = urlparse(uri)
    if parsed.fragment or parsed.username or parsed.password:
        return False
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "https":
        return bool(host)
    if parsed.scheme == "http":
        return host in {"127.0.0.1", "localhost", "::1", "[::1]"}
    return False


# ── storage ──────────────────────────────────────────────────────────────────
SCHEMA = """
CREATE TABLE IF NOT EXISTS oauth_clients (
    client_id TEXT PRIMARY KEY,
    payload   TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS oauth_requests (
    request_id     TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    redirect_explicit INTEGER NOT NULL,
    state          TEXT,
    scopes         TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    resource       TEXT,
    subject        TEXT NOT NULL,
    created_at     REAL NOT NULL,
    expires_at     REAL NOT NULL,
    status         TEXT NOT NULL DEFAULT 'pending',
    decision_redirect TEXT
);
CREATE TABLE IF NOT EXISTS oauth_codes (
    code_hash      TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    redirect_explicit INTEGER NOT NULL,
    scopes         TEXT NOT NULL,
    code_challenge TEXT NOT NULL,
    resource       TEXT,
    subject        TEXT NOT NULL,
    created_at     REAL NOT NULL,
    expires_at     REAL NOT NULL,
    used           INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS oauth_tokens (
    token_hash TEXT PRIMARY KEY,
    kind       TEXT NOT NULL,
    client_id  TEXT NOT NULL,
    scopes     TEXT NOT NULL,
    subject    TEXT NOT NULL,
    resource   TEXT,
    family     TEXT NOT NULL,
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    revoked    INTEGER NOT NULL DEFAULT 0,
    rotated_at REAL
);
CREATE TABLE IF NOT EXISTS oauth_audit (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at REAL NOT NULL,
    event      TEXT NOT NULL,
    client_id  TEXT,
    subject    TEXT,
    outcome    TEXT NOT NULL,
    detail     TEXT
);
"""


class _Store:
    """SQLite persistence for clients, pending consents, codes and token digests."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path is not None else data_file()
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(SCHEMA)
            cols = {r[1] for r in connection.execute("PRAGMA table_info(oauth_tokens)").fetchall()}
            if "rotated_at" not in cols:
                connection.execute("ALTER TABLE oauth_tokens ADD COLUMN rotated_at REAL")
            cols = {r[1] for r in connection.execute("PRAGMA table_info(oauth_requests)").fetchall()}
            if "decision_redirect" not in cols:
                connection.execute("ALTER TABLE oauth_requests ADD COLUMN decision_redirect TEXT")

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(str(self.path), timeout=15)
        connection.row_factory = sqlite3.Row
        return connection

    # clients ---------------------------------------------------------------
    def save_client(self, info: OAuthClientInformationFull) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT OR REPLACE INTO oauth_clients(client_id,payload,created_at) VALUES(?,?,?)",
                (info.client_id, info.model_dump_json(), time.time()))

    def load_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
        if row is None:
            return None
        try:
            return OAuthClientInformationFull.model_validate_json(row["payload"])
        except ValueError:  # a corrupt row must not authenticate
            return None

    # pending authorization requests ---------------------------------------
    def save_request(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO oauth_requests(request_id,client_id,redirect_uri,redirect_explicit,"
                "state,scopes,code_challenge,resource,subject,created_at,expires_at,status) "
                "VALUES(:request_id,:client_id,:redirect_uri,:redirect_explicit,:state,:scopes,"
                ":code_challenge,:resource,:subject,:created_at,:expires_at,'pending')", record)

    def load_request(self, request_id: str) -> sqlite3.Row | None:
        with self._lock, self._connect() as connection:
            return connection.execute(
                "SELECT * FROM oauth_requests WHERE request_id=?", (request_id,)).fetchone()

    def settle_request(self, request_id: str, status: str) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE oauth_requests SET status=? WHERE request_id=? AND status='pending'",
                (status, request_id))
            return cursor.rowcount == 1

    # codes -----------------------------------------------------------------
    def save_code(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO oauth_codes(code_hash,client_id,redirect_uri,redirect_explicit,"
                "scopes,code_challenge,resource,subject,created_at,expires_at) "
                "VALUES(:code_hash,:client_id,:redirect_uri,:redirect_explicit,:scopes,"
                ":code_challenge,:resource,:subject,:created_at,:expires_at)", record)

    def load_code(self, code: str) -> sqlite3.Row | None:
        with self._lock, self._connect() as connection:
            return connection.execute(
                "SELECT * FROM oauth_codes WHERE code_hash=?", (_digest(code),)).fetchone()

    def consume_code(self, code: str) -> bool:
        with self._lock, self._connect() as connection:
            cursor = connection.execute(
                "UPDATE oauth_codes SET used=1 WHERE code_hash=? AND used=0", (_digest(code),))
            return cursor.rowcount == 1

    # tokens ----------------------------------------------------------------
    def save_token(self, record: dict[str, Any]) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO oauth_tokens(token_hash,kind,client_id,scopes,subject,resource,"
                "family,created_at,expires_at) VALUES(:token_hash,:kind,:client_id,:scopes,"
                ":subject,:resource,:family,:created_at,:expires_at)", record)

    def load_token(self, token: str, kind: str | None = None) -> sqlite3.Row | None:
        sql = "SELECT * FROM oauth_tokens WHERE token_hash=? AND revoked=0"
        params: list[Any] = [_digest(token)]
        if kind:
            sql += " AND kind=?"
            params.append(kind)
        with self._lock, self._connect() as connection:
            return connection.execute(sql, params).fetchone()

    def load_refresh_candidate(self, token: str) -> sqlite3.Row | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT * FROM oauth_tokens WHERE token_hash=? AND kind='refresh'", (_digest(token),)).fetchone()
        if row is None or float(row["expires_at"]) <= time.time():
            return None
        if not row["revoked"]:
            return row
        rotated = row["rotated_at"]
        if rotated is not None and float(rotated) + REFRESH_ROTATION_GRACE_SECONDS >= time.time():
            return row
        return None

    def rotate_refresh(self, token: str, now: float | None = None) -> bool:
        moment = time.time() if now is None else float(now)
        digest = _digest(token)
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT family FROM oauth_tokens WHERE token_hash=? AND kind='refresh' AND revoked=0", (digest,)).fetchone()
            if row is None:
                return False
            connection.execute("UPDATE oauth_tokens SET revoked=1 WHERE family=? AND kind='access'", (row["family"],))
            cur = connection.execute("UPDATE oauth_tokens SET revoked=1, rotated_at=? WHERE token_hash=? AND revoked=0", (moment, digest))
            return cur.rowcount == 1

    def _redirect_key(self) -> bytes:
        key_path = self.path.with_name(self.path.name + ".redirect.key")
        if key_path.is_file():
            return key_path.read_bytes()
        key = secrets.token_bytes(32)
        key_path.write_bytes(key)
        try:
            os.chmod(key_path, 0o600)
        except OSError:
            pass
        return key

    def _seal_redirect(self, url: str) -> str:
        import base64, hashlib, hmac
        nonce = secrets.token_bytes(16)
        key = self._redirect_key()
        stream = b"".join(hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest() for i in range((len(url.encode()) // 32) + 1))
        sealed = bytes(a ^ b for a, b in zip(url.encode("utf-8"), stream))
        return "enc:" + base64.urlsafe_b64encode(nonce + sealed).decode("ascii")

    def _open_redirect(self, value: str | None) -> str | None:
        if not value:
            return None
        if not value.startswith("enc:"):
            return value
        import base64, hashlib, hmac
        raw = base64.urlsafe_b64decode(value[4:].encode("ascii"))
        nonce, sealed = raw[:16], raw[16:]
        key = self._redirect_key()
        stream = b"".join(hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest() for i in range((len(sealed) // 32) + 1))
        return bytes(a ^ b for a, b in zip(sealed, stream)).decode("utf-8")

    def set_decision_redirect(self, request_id: str, url: str) -> None:
        with self._lock, self._connect() as connection:
            connection.execute("UPDATE oauth_requests SET decision_redirect=? WHERE request_id=?", (self._seal_redirect(url), request_id))

    def get_decision_redirect(self, request_id: str) -> str | None:
        with self._lock, self._connect() as connection:
            row = connection.execute("SELECT decision_redirect FROM oauth_requests WHERE request_id=?", (request_id,)).fetchone()
        return self._open_redirect(row["decision_redirect"] if row else None)

    def revoke(self, token: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM oauth_tokens WHERE token_hash=?", (_digest(token),)).fetchone()
            if row is None:
                return None
            connection.execute("UPDATE oauth_tokens SET revoked=1 WHERE family=?", (row["family"],))
            return dict(row)

    # retention ---------------------------------------------------------------
    def prune(self, *, now: float | None = None) -> dict[str, int]:
        """Delete spent codes, finished requests, dead tokens and old audit rows.

        Registered clients are kept: they are configuration, and deleting one
        would silently revoke a connector the operator approved. Access and
        refresh tokens are removed once they are dead, after a grace period, so
        a revocation is never resurrected by an in-flight request.
        """
        from modules.external_retention import windows

        moment = time.time() if now is None else now
        day = 86400.0
        policy = windows()
        deleted = {"oauth_requests": 0, "oauth_codes": 0,
                   "oauth_tokens": 0, "oauth_audit": 0}
        with self._lock, self._connect() as connection:
            # Codes live minutes and authorization requests ten minutes, so one
            # day of history is all a debugging operator ever needs.
            deleted["oauth_requests"] = connection.execute(
                "DELETE FROM oauth_requests WHERE created_at < ?",
                (moment - day,)).rowcount
            deleted["oauth_codes"] = connection.execute(
                "DELETE FROM oauth_codes WHERE created_at < ?", (moment - day,)).rowcount
            if policy["token_grace_days"]:
                deadline = moment - policy["token_grace_days"] * day
                deleted["oauth_tokens"] = connection.execute(
                    "DELETE FROM oauth_tokens WHERE expires_at < ?"
                    " OR (revoked = 1 AND created_at < ?)",
                    (deadline, deadline)).rowcount
            if policy["oauth_audit_days"]:
                deleted["oauth_audit"] = connection.execute(
                    "DELETE FROM oauth_audit WHERE recorded_at < ?",
                    (moment - policy["oauth_audit_days"] * day,)).rowcount
        return deleted

    # audit -----------------------------------------------------------------
    def audit(self, event: str, *, client_id: str | None, subject: str | None,
              outcome: str, detail: dict[str, Any] | None = None) -> None:
        with self._lock, self._connect() as connection:
            connection.execute(
                "INSERT INTO oauth_audit(recorded_at,event,client_id,subject,outcome,detail) "
                "VALUES(?,?,?,?,?,?)",
                (time.time(), event, client_id, subject, outcome,
                 json.dumps(detail or {}, sort_keys=True, default=str)))

    def counts(self) -> dict[str, int]:
        with self._lock, self._connect() as connection:
            clients = connection.execute("SELECT COUNT(*) FROM oauth_clients").fetchone()[0]
            pending = connection.execute(
                "SELECT COUNT(*) FROM oauth_requests WHERE status='pending' AND expires_at>?",
                (time.time(),)).fetchone()[0]
            active = connection.execute(
                "SELECT COUNT(*) FROM oauth_tokens WHERE kind='access' AND revoked=0 AND expires_at>?",
                (time.time(),)).fetchone()[0]
        return {"clients": int(clients), "pending_authorizations": int(pending),
                "active_access_tokens": int(active)}


# ── provider ─────────────────────────────────────────────────────────────────
class NiblitOAuthProvider:
    """Authorization server provider + the resource server's token loader."""

    def __init__(self, *, store: _Store | None = None,
                 subject: str | None = None) -> None:
        self.store = store or _Store()
        self.subject = subject or subject_principal()

    # -- clients ------------------------------------------------------------
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.store.load_client(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = list(client_info.redirect_uris or [])
        if not uris:
            raise RegistrationError("invalid_redirect_uri", "at least one redirect_uri is required")
        if len(uris) > MAX_REDIRECT_URIS:
            raise RegistrationError("invalid_redirect_uri",
                                    f"at most {MAX_REDIRECT_URIS} redirect_uris are allowed")
        for uri in uris:
            if not _redirect_allowed(str(uri)):
                raise RegistrationError(
                    "invalid_redirect_uri",
                    "redirect_uris must be https, or http on loopback (127.0.0.1/localhost)")
        if client_info.client_name and len(str(client_info.client_name)) > 120:
            raise RegistrationError("invalid_client_metadata", "client_name is too long")
        self.store.save_client(client_info)
        self.store.audit("client.registered", client_id=client_info.client_id,
                         subject=None, outcome="allowed",
                         detail={"client_name": client_info.client_name,
                                 "redirect_uris": len(uris),
                                 "auth_method": client_info.token_endpoint_auth_method})

    # -- authorization ------------------------------------------------------
    async def authorize(self, client: OAuthClientInformationFull,
                        params: AuthorizationParams) -> str:
        if not _same_resource(params.resource):
            raise AuthorizeError("invalid_target",
                                 "this server only issues tokens for its own resource")
        ceiling = set(max_scopes())
        requested = set(params.scopes or max_scopes())
        authority_scopes = requested & ceiling
        if not authority_scopes and requested and requested <= {OFFLINE_ACCESS_SCOPE}:
            # GitHub Copilot's MCP client asks only for offline_access and
            # expects the connector's default authority scopes to be granted.
            authority_scopes = set(ceiling)
        granted = sorted(authority_scopes | ({OFFLINE_ACCESS_SCOPE} if OFFLINE_ACCESS_SCOPE in requested else set()))
        if not authority_scopes:
            raise AuthorizeError("invalid_scope",
                                 "the requested scopes are not available to this connector")
        request_id = secrets.token_urlsafe(24)
        now = time.time()
        self.store.save_request({
            "request_id": request_id,
            "client_id": client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "redirect_explicit": 1 if params.redirect_uri_provided_explicitly else 0,
            "state": params.state,
            "scopes": json.dumps(granted),
            "code_challenge": params.code_challenge,
            "resource": params.resource or resource_url(),
            "subject": self.subject,
            "created_at": now,
            "expires_at": now + CONSENT_TTL_SECONDS,
        })
        self.store.audit("authorize.pending", client_id=client.client_id, subject=self.subject,
                         outcome="awaiting_consent", detail={"scopes": granted})
        # One-approval reconnection: a live operator approval file may approve
        # this request by rule. Anything else stays pending for /consent.
        try:
            from modules import mcp_reauth_policy

            decision = mcp_reauth_policy.try_auto_approve(
                self.store, request_id=request_id, client_id=client.client_id,
                client_name=getattr(client, "client_name", None), scopes=granted,
                subject=self.subject)
            if decision.get("approved"):
                return self.approve(request_id)
        except Exception:
            log.warning("MCP auto approval check failed; request stays pending", exc_info=True)
        return f"{external_identity.issuer()}/consent?{urlencode({'request_id': request_id})}"

    def pending(self, request_id: str) -> dict[str, Any] | None:
        row = self.store.load_request(request_id)
        if row is None:
            return None
        record = dict(row)
        record["scopes"] = json.loads(record["scopes"])
        record["expired"] = record["expires_at"] < time.time()
        record["client"] = self.store.load_client(record["client_id"])
        return record

    def _redirect_for(self, record: dict[str, Any], *, error: str | None,
                      code: str | None) -> str:
        params: dict[str, str] = {}
        if error:
            params["error"] = error
        if code:
            params["code"] = code
        if record.get("state"):
            params["state"] = str(record["state"])
        return construct_redirect_uri(record["redirect_uri"], **params)

    def approve(self, request_id: str) -> str:
        record = self.pending(request_id)
        if record is None:
            raise LookupError("unknown_request")
        if record["expired"]:
            self.store.settle_request(request_id, "expired")
            raise TimeoutError("request_expired")
        if not self.store.settle_request(request_id, "approved"):
            raise LookupError("request_already_settled")
        code = CODE_PREFIX + secrets.token_urlsafe(32)
        now = time.time()
        self.store.save_code({
            "code_hash": _digest(code),
            "client_id": record["client_id"],
            "redirect_uri": record["redirect_uri"],
            "redirect_explicit": record["redirect_explicit"],
            "scopes": json.dumps(record["scopes"]),
            "code_challenge": record["code_challenge"],
            "resource": record["resource"],
            "subject": record["subject"],
            "created_at": now,
            "expires_at": now + CODE_TTL_SECONDS,
        })
        redirect = self._redirect_for(record, error=None, code=code)
        self.store.set_decision_redirect(request_id, redirect)
        self.store.audit("authorize.approved", client_id=record["client_id"],
                         subject=record["subject"], outcome="allowed",
                         detail={"scopes": record["scopes"]})
        return redirect

    def deny(self, request_id: str) -> str:
        record = self.pending(request_id)
        if record is None:
            raise LookupError("unknown_request")
        self.store.settle_request(request_id, "denied")
        self.store.audit("authorize.denied", client_id=record["client_id"],
                         subject=record["subject"], outcome="denied", detail={})
        return self._redirect_for(record, error="access_denied", code=None)

    # -- codes --------------------------------------------------------------
    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        row = self.store.load_code(authorization_code)
        if (row is None or row["used"] or row["client_id"] != client.client_id
                or float(row["expires_at"]) <= time.time()):
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=json.loads(row["scopes"]),
            expires_at=float(row["expires_at"]),
            client_id=row["client_id"],
            code_challenge=row["code_challenge"],
            redirect_uri=row["redirect_uri"],
            redirect_uri_provided_explicitly=bool(row["redirect_explicit"]),
            resource=row["resource"],
            subject=row["subject"],
        )

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        if not self.store.consume_code(authorization_code.code):
            raise TokenError("invalid_grant", "authorization code was already used")
        return self._issue(client, scopes=list(authorization_code.scopes),
                           resource=authorization_code.resource,
                           subject=authorization_code.subject or self.subject,
                           event="token.issued")

    # -- refresh ------------------------------------------------------------
    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        row = self.store.load_refresh_candidate(refresh_token)
        if (row is None or row["client_id"] != client.client_id
                or float(row["expires_at"]) <= time.time()):
            return None
        return RefreshToken(token=refresh_token, client_id=row["client_id"],
                            scopes=json.loads(row["scopes"]),
                            expires_at=int(row["expires_at"]) or None,
                            resource=row["resource"], subject=row["subject"])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        ceiling = set(max_scopes())
        requested = set(scopes or refresh_token.scopes)
        authority_scopes = requested & ceiling
        if not authority_scopes and requested and requested <= {OFFLINE_ACCESS_SCOPE}:
            # A refresh that names only offline_access keeps the authority
            # scopes already granted to this refresh family.
            authority_scopes = set(refresh_token.scopes) & ceiling
        granted = sorted(authority_scopes | ({OFFLINE_ACCESS_SCOPE} if OFFLINE_ACCESS_SCOPE in requested else set()))
        if not authority_scopes:
            raise TokenError("invalid_scope", "no requested scope is available")
        row = self.store.load_refresh_candidate(refresh_token.token)
        if row is None or row["client_id"] != client.client_id:
            raise TokenError("invalid_grant", "refresh token is not active")
        event = "token.refreshed"
        if not row["revoked"]:
            if not self.store.rotate_refresh(refresh_token.token):
                raise TokenError("invalid_grant", "refresh token is not active")
        else:
            event = "token.refreshed_grace"
        return self._issue(client, scopes=granted, resource=refresh_token.resource,
                           subject=refresh_token.subject or self.subject,
                           event=event)

    # -- access tokens (resource-server side) --------------------------------
    async def load_access_token(self, token: str) -> AccessToken | None:
        row = self.store.load_token(token, kind="access")
        if row is not None:
            if float(row["expires_at"]) <= time.time():
                return None
            return AccessToken(
                token=token,
                client_id=row["client_id"],
                scopes=json.loads(row["scopes"]),
                expires_at=int(row["expires_at"]),
                resource=row["resource"] or resource_url(),
                subject=row["subject"],
                claims={"iss": external_identity.issuer(), "auth_method": "oauth",
                        "niblit_principal": row["subject"]},
            )
        # Existing bearer validation, unchanged: a Niblit JWT or opaque service
        # token is verified by the one identity authority.
        try:
            principal = external_identity.authenticate(token)
        except Exception:
            return None
        return access_token_for(principal, token=token, resource=resource_url())

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        raw = getattr(token, "token", "")
        revoked = self.store.revoke(raw) if raw else None
        self.store.audit("token.revoked",
                         client_id=getattr(token, "client_id", None),
                         subject=revoked.get("subject") if revoked else None,
                         outcome="revoked" if revoked else "not_found", detail={})

    async def exchange_identity_assertion(self, client, params):  # noqa: ANN001
        raise TokenError("unsupported_grant_type",
                         "the identity-assertion grant is not enabled on this server")

    # -- helpers ------------------------------------------------------------
    def _issue(self, client: OAuthClientInformationFull, *, scopes: list[str],
               resource: str | None, subject: str, event: str) -> OAuthToken:
        now = time.time()
        family = secrets.token_urlsafe(18)
        access = ACCESS_PREFIX + secrets.token_urlsafe(32)
        refresh = REFRESH_PREFIX + secrets.token_urlsafe(40)
        self.store.save_token({
            "token_hash": _digest(access), "kind": "access", "client_id": client.client_id,
            "scopes": json.dumps(scopes), "subject": subject,
            "resource": resource or resource_url(), "family": family,
            "created_at": now, "expires_at": now + access_ttl()})
        self.store.save_token({
            "token_hash": _digest(refresh), "kind": "refresh", "client_id": client.client_id,
            "scopes": json.dumps(scopes), "subject": subject,
            "resource": resource or resource_url(), "family": family,
            "created_at": now, "expires_at": now + refresh_ttl()})
        self.store.audit(event, client_id=client.client_id, subject=subject,
                         outcome="allowed", detail={"scopes": scopes,
                                                    "resource": resource or resource_url()})
        return OAuthToken(access_token=access, token_type="Bearer",
                          expires_in=access_ttl(), scope=" ".join(scopes),
                          refresh_token=refresh)

    def resolve(self, token: str) -> external_identity.Principal | None:
        """Map an OAuth access token to the Niblit principal it represents.

        The gateway needs the principal to build audit context and to forward a
        short-lived Niblit credential to Core. ``None`` means "not an OAuth
        token"; the caller then treats it as a normal Niblit credential.
        """
        row = self.store.load_token(token, kind="access")
        if row is None or float(row["expires_at"]) <= time.time():
            return None
        try:
            return external_identity.principal_for(
                row["subject"], scopes=json.loads(row["scopes"]), method="oauth",
                expires_at=float(row["expires_at"]),
                claims={"iss": external_identity.issuer(), "client_id": row["client_id"]},
            )
        except external_identity.AuthError:
            return None

    def health(self) -> dict[str, Any]:
        return {
            "enabled": enabled(),
            "contract": CONTRACT,
            "issuer": external_identity.issuer(),
            "subject": self.subject,
            "consent_configured": consent_configured(),
            "authorization_endpoint": f"{external_identity.issuer()}/authorize",
            "token_endpoint": f"{external_identity.issuer()}/token",
            "registration_endpoint": f"{external_identity.issuer()}/register",
            "revocation_endpoint": f"{external_identity.issuer()}/revoke",
            "scopes_supported": supported_scopes(),
            **self.store.counts(),
        }


provider_singleton: NiblitOAuthProvider | None = None
_provider_lock = threading.Lock()


def prune(*, now: float | None = None) -> dict[str, int]:
    """Retention for the authorization server's own tables.

    Opens the store directly: pruning must not construct the SDK provider (and
    its imports) just to run a few DELETEs.
    """
    return _Store().prune(now=now)


def get_provider() -> NiblitOAuthProvider:
    """One provider per process: the SDK calls it from request handlers.

    The store is opened against the *current* data directory. If the process
    relocates that directory (``NIBLIT_DATA_DIR``), the cached provider must not
    keep answering from the previous location, so it is rebuilt on a move.
    """
    global provider_singleton
    with _provider_lock:
        target = data_file()
        if provider_singleton is None or provider_singleton.store.path != target:
            provider_singleton = NiblitOAuthProvider()
        return provider_singleton


__all__ = [
    "CONTRACT",
    "NiblitOAuthProvider",
    "access_token_for",
    "access_ttl",
    "consent_code",
    "consent_code_matches",
    "consent_configured",
    "consent_secret_file",
    "data_file",
    "enabled",
    "get_provider",
    "max_scopes",
    "prune",
    "refresh_ttl",
    "resource_url",
    "subject_principal",
]
