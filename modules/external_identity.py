"""R27: external identity and credential verification for Niblit connectors.

This module is the *only* place an external caller's identity is established.
MCP tool arguments, request bodies and model output never carry authority: a
principal exists only after a bearer credential has been verified against a
configured issuer, audience and signing key.

Design rules
------------
* **Fail closed.** With no signing material configured every protected call is
  refused with ``identity_not_configured``. There is no anonymous mode and no
  implicit loopback bypass for the external surface (loopback is how the
  cockpit calls Core, not how a third-party connector authenticates).
* **The token can never exceed the principal.** The effective scope set is the
  intersection of the token's scopes and the maximum scopes recorded for that
  principal in ``config/external_principals.json``. A token minted with more
  scopes does not gain them.
* **Short-lived.** ``max_token_lifetime_seconds`` bounds ``exp - iat``;
  ``exp``, ``iss`` and ``aud`` are mandatory.
* **No secrets in files, logs or errors.** Signing material is read from
  ``NIBLIT_EXTERNAL_JWT_SECRET`` (or a file named by
  ``NIBLIT_EXTERNAL_JWT_SECRET_FILE``). Values are never echoed; denial reasons
  are stable codes.

The RFC 9728 protected-resource metadata document this module advertises is
served by the MCP gateway; the authorization server itself (token issuance for
ChatGPT's OAuth flow) is a deployment component, not something this local build
pretends to be.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

log = logging.getLogger("Niblit.ExternalIdentity")

CONTRACT = "niblit.external-identity/1"
PRINCIPALS_PATH = Path(__file__).resolve().parents[1] / "config" / "external_principals.json"

SECRET_ENV = "NIBLIT_EXTERNAL_JWT_SECRET"
SECRET_FILE_ENV = "NIBLIT_EXTERNAL_JWT_SECRET_FILE"
ALGORITHMS_ENV = "NIBLIT_EXTERNAL_JWT_ALGORITHMS"
SERVICE_TOKENS_ENV = "NIBLIT_EXTERNAL_SERVICE_TOKENS"
ISSUER_ENV = "NIBLIT_EXTERNAL_ISSUER"
AUDIENCE_ENV = "NIBLIT_EXTERNAL_AUDIENCE"

DEFAULT_ISSUER = "http://127.0.0.1:8794"
DEFAULT_AUDIENCE = "niblit-mcp-gateway"
MAX_TOKEN_LIFETIME_SECONDS = 3600

#: Codes are part of the contract: callers branch on them, so they are stable.
DENIED_NO_CREDENTIAL = "authentication_required"
DENIED_MALFORMED = "malformed_credential"
DENIED_EXPIRED = "credential_expired"
DENIED_NOT_YET_VALID = "credential_not_yet_valid"
DENIED_BAD_SIGNATURE = "invalid_signature"
DENIED_WRONG_ISSUER = "invalid_issuer"
DENIED_WRONG_AUDIENCE = "invalid_audience"
DENIED_UNKNOWN_PRINCIPAL = "unknown_principal"
DENIED_PRINCIPAL_DISABLED = "principal_disabled"
DENIED_NO_SCOPE = "scope_not_granted"
DENIED_NOT_CONFIGURED = "identity_not_configured"
DENIED_LIFETIME = "credential_lifetime_exceeded"


class AuthError(Exception):
    """A verification failure with a stable code and an HTTP status."""

    def __init__(self, code: str, *, status: int = 401, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.status = status
        self.detail = detail

    def as_dict(self) -> dict[str, Any]:
        payload = {"code": self.code, "http_status": self.status}
        if self.detail:
            payload["detail"] = self.detail
        return payload


@dataclass(frozen=True)
class Principal:
    """A verified external caller."""

    principal_id: str
    role: str
    client_id: str
    scopes: frozenset[str]
    workspaces: tuple[str, ...]
    token_issued_at: float | None = None
    token_expires_at: float | None = None
    auth_method: str = "jwt"
    claims: Mapping[str, Any] = field(default_factory=dict)

    def has_scope(self, *required: str) -> bool:
        return all(scope in self.scopes for scope in required if scope)

    def may_use_workspace(self, workspace_id: str) -> bool:
        return not workspace_id or workspace_id in self.workspaces

    def as_dict(self) -> dict[str, Any]:
        return {
            "principal_id": self.principal_id,
            "role": self.role,
            "client_id": self.client_id,
            "scopes": sorted(self.scopes),
            "workspaces": list(self.workspaces),
            "auth_method": self.auth_method,
            "token_expires_at": self.token_expires_at,
        }


# ── policy ───────────────────────────────────────────────────────────────────
_policy_lock = threading.RLock()
_policy_cache: dict[str, Any] = {"path": None, "mtime": None, "payload": None}


def policy() -> dict[str, Any]:
    """Load the principal/scope policy, reloading when the file changes."""
    with _policy_lock:
        path = Path(PRINCIPALS_PATH)
        try:
            mtime = path.stat().st_mtime
        except OSError as exc:
            raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                            detail="principal policy file is missing") from exc
        cached = _policy_cache
        if cached["path"] == str(path) and cached["mtime"] == mtime and cached["payload"]:
            return cached["payload"]
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                            detail="principal policy file is unreadable") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("principals"), dict):
            raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                            detail="principal policy declares no principals")
        _policy_cache.update({"path": str(path), "mtime": mtime, "payload": payload})
        return payload


def issuer() -> str:
    return (os.environ.get(ISSUER_ENV) or policy().get("issuer") or DEFAULT_ISSUER).strip().rstrip("/")


def audience() -> str:
    return (os.environ.get(AUDIENCE_ENV) or policy().get("audience") or DEFAULT_AUDIENCE).strip()


def max_token_lifetime() -> int:
    """Enforce the operator policy, with a hard one-hour ceiling."""
    try:
        raw = policy().get("max_token_lifetime_seconds")
        configured = 3600 if raw is None else int(raw)
    except (TypeError, ValueError):
        configured = 3600
    return max(1, min(configured, MAX_TOKEN_LIFETIME_SECONDS))


def _algorithm_list() -> list[str]:
    configured = (os.environ.get(ALGORITHMS_ENV) or "HS256").strip()
    allowed = {"HS256", "HS384", "HS512", "RS256", "RS384", "RS512", "ES256", "ES384"}
    values = [part.strip().upper() for part in configured.split(",") if part.strip()]
    selected = [value for value in values if value in allowed]
    return selected or ["HS256"]


def _signing_key() -> Any | None:
    """Read signing/verification material. Never logged, never returned to a caller."""
    file_path = (os.environ.get(SECRET_FILE_ENV) or "").strip()
    if file_path:
        try:
            raw = Path(file_path).expanduser().read_text(encoding="utf-8").strip()
        except OSError:
            return None
        if not raw:
            return None
        return raw
    inline = (os.environ.get(SECRET_ENV) or "").strip()
    return inline or None


def configured() -> bool:
    """True only when a usable verifier exists. The caller must refuse otherwise."""
    try:
        policy()
    except AuthError:
        return False
    if _signing_key():
        return True
    return bool(_service_tokens())


def _service_tokens() -> dict[str, str]:
    """Opaque service tokens: ``{"<token>": "<principal_id>"}`` from the environment."""
    raw = (os.environ.get(SERVICE_TOKENS_ENV) or "").strip()
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError:
        log.warning("NIBLIT_EXTERNAL_SERVICE_TOKENS is not valid JSON; ignored")
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(token): str(principal) for token, principal in parsed.items()
            if isinstance(token, str) and isinstance(principal, str)}


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def _principal_record(principal_id: str) -> dict[str, Any]:
    record = (policy().get("principals") or {}).get(principal_id)
    if not isinstance(record, dict):
        raise AuthError(DENIED_UNKNOWN_PRINCIPAL, detail="credential names no configured principal")
    if not record.get("enabled", True):
        raise AuthError(DENIED_PRINCIPAL_DISABLED, status=403,
                        detail="this principal is disabled by operator policy")
    return record


def _build_principal(record: Mapping[str, Any], principal_id: str, *,
                     granted: set[str] | None, method: str,
                     issued_at: float | None = None,
                     expires_at: float | None = None,
                     claims: Mapping[str, Any] | None = None) -> Principal:
    maximum = {str(scope) for scope in (record.get("scopes") or [])}
    # ``granted is None`` means an opaque service token that carries no scope
    # claim: it receives the principal's declared maximum. A token that *does*
    # carry a scope claim is intersected with the maximum, so an empty claim
    # means no authority rather than every authority.
    effective = (set(maximum) if granted is None else maximum & set(granted))
    if not effective:
        raise AuthError(DENIED_NO_SCOPE, status=403,
                        detail="the credential grants no scope this principal may hold")
    return Principal(
        principal_id=principal_id,
        role=str(record.get("role") or "niblit.external_agent"),
        client_id=str(record.get("client_id") or ""),
        scopes=frozenset(effective),
        workspaces=tuple(str(item) for item in (record.get("workspaces") or [])),
        token_issued_at=issued_at,
        token_expires_at=expires_at,
        auth_method=method,
        claims=dict(claims or {}),
    )


# ── verification ─────────────────────────────────────────────────────────────
def _extract_scopes(claims: Mapping[str, Any]) -> set[str]:
    raw = claims.get("scope")
    if isinstance(raw, str):
        return {part for part in raw.split() if part}
    if isinstance(raw, list):
        return {str(part) for part in raw if str(part).strip()}
    return set()


def _verify_jwt(token: str) -> Principal:
    key = _signing_key()
    if not key:
        raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                        detail="no external signing key is configured")
    try:
        import jwt
    except ImportError as exc:  # pragma: no cover - dependency is pinned
        raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                        detail="PyJWT is not installed") from exc

    try:
        claims = jwt.decode(
            token,
            key,
            algorithms=_algorithm_list(),
            audience=audience(),
            issuer=issuer(),
            leeway=0,
            options={"require": ["exp", "iat", "iss", "aud", "sub"], "verify_signature": True,
                     "verify_exp": True, "verify_nbf": True,
                     "verify_iat": True, "verify_aud": True, "verify_iss": True},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError(DENIED_EXPIRED, detail="the credential has expired") from exc
    except jwt.ImmatureSignatureError as exc:
        raise AuthError(DENIED_NOT_YET_VALID, detail="the credential is not yet valid") from exc
    except jwt.InvalidAudienceError as exc:
        raise AuthError(DENIED_WRONG_AUDIENCE, status=403,
                        detail="the credential was not issued for this resource") from exc
    except jwt.InvalidIssuerError as exc:
        raise AuthError(DENIED_WRONG_ISSUER, status=403,
                        detail="the credential issuer is not trusted") from exc
    except jwt.InvalidSignatureError as exc:
        raise AuthError(DENIED_BAD_SIGNATURE, detail="the credential signature is invalid") from exc
    except jwt.MissingRequiredClaimError as exc:
        raise AuthError(DENIED_MALFORMED, detail=f"missing required claim {exc.claim}") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthError(DENIED_MALFORMED,
                        detail=f"the credential could not be verified ({type(exc).__name__})") from exc

    issued_at = float(claims.get("iat") or 0) or None
    expires_at = float(claims.get("exp") or 0) or None
    if issued_at and expires_at and (expires_at - issued_at) > max_token_lifetime():
        raise AuthError(DENIED_LIFETIME, status=403,
                        detail="the credential lifetime exceeds the configured maximum")
    if issued_at and issued_at > time.time() + 60:
        raise AuthError(DENIED_NOT_YET_VALID, detail="the credential was issued in the future")

    principal_id = str(claims.get("sub") or "").strip()
    if not principal_id:
        raise AuthError(DENIED_MALFORMED, detail="the credential has no subject")
    record = _principal_record(principal_id)
    return _build_principal(record, principal_id, granted=_extract_scopes(claims),
                            method="jwt", issued_at=issued_at, expires_at=expires_at,
                            claims={key: claims.get(key) for key in ("iss", "aud", "jti")
                                    if claims.get(key) is not None})


def _verify_opaque(token: str) -> Principal:
    tokens = _service_tokens()
    if not tokens:
        # The verifier itself is configured (otherwise ``authenticate`` would
        # already have refused with identity_not_configured); this credential is
        # simply not a JWT and no opaque tokens exist. That is a bad credential,
        # not a broken deployment.
        raise AuthError(DENIED_MALFORMED, detail="the credential is not a signed token")
    supplied = _digest(token)
    matched: str | None = None
    # Constant-time comparison over every configured token: no early exit and no
    # dependence on the caller's token length.
    for candidate, principal_id in tokens.items():
        if hmac.compare_digest(supplied, _digest(candidate)):
            matched = principal_id
    if matched is None:
        raise AuthError(DENIED_BAD_SIGNATURE, detail="the credential is not recognised")
    record = _principal_record(matched)
    return _build_principal(record, matched, granted=None, method="service_token")


def looks_like_jwt(token: str) -> bool:
    return token.count(".") == 2


def authenticate(token: str | None) -> Principal:
    """Verify a bearer credential and return its principal.

    Raises :class:`AuthError` for every failure path. There is no fallback to an
    anonymous or loopback identity.
    """
    value = (token or "").strip()
    if not value:
        raise AuthError(DENIED_NO_CREDENTIAL)
    if not configured():
        raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                        detail="external authentication is not configured; refusing to serve")
    if looks_like_jwt(value):
        return _verify_jwt(value)
    return _verify_opaque(value)


def principal_from_authorization_header(header: str | None) -> Principal:
    """Parse ``Authorization: Bearer <token>`` and verify it."""
    scheme, _, value = (header or "").partition(" ")
    if scheme.lower() != "bearer":
        raise AuthError(DENIED_NO_CREDENTIAL,
                        detail="an Authorization: Bearer credential is required")
    return authenticate(value)


# ── principal catalogue (for discovery, not authority) ───────────────────────
def describe_principal(principal_id: str) -> dict[str, Any] | None:
    record = (policy().get("principals") or {}).get(principal_id)
    if not isinstance(record, dict):
        return None
    return {"principal_id": principal_id,
            "role": record.get("role"),
            "client_id": record.get("client_id"),
            "description": record.get("description"),
            "scopes": list(record.get("scopes") or []),
            "workspaces": list(record.get("workspaces") or []),
            "enabled": bool(record.get("enabled", True))}


def max_scopes(principal_id: str) -> list[str]:
    """The maximum scopes policy allows a principal to hold at all."""
    record = _principal_record(principal_id)
    return sorted(str(scope) for scope in (record.get("scopes") or []))


def principal_for(principal_id: str, *, scopes: list[str] | None = None,
                  method: str = "oauth", expires_at: float | None = None,
                  claims: Mapping[str, Any] | None = None) -> Principal:
    """Build a principal for a credential whose identity was verified elsewhere.

    Used by the OAuth authorization server: the token store is the credential,
    and this function keeps one policy application (role, workspaces and the
    scope ceiling) for every credential source. ``scopes=None`` means the
    principal's declared maximum; an explicit empty list grants nothing and is
    refused, so a token cannot be minted without authority.
    """
    record = _principal_record(principal_id)
    return _build_principal(record, principal_id, granted=scopes, method=method,
                            expires_at=expires_at, claims=claims)


# ── local issuance (operator tooling and tests) ─────────────────────────────
def issue_token(principal_id: str, *, scopes: list[str] | None = None,
                ttl_seconds: int = 900, extra_claims: Mapping[str, Any] | None = None,
                issuer_override: str | None = None) -> str:
    """Mint a short-lived token for a configured principal.

    This is local operator tooling backed by the same signing key used for
    verification. It is *not* an OAuth authorization server: it issues no
    refresh tokens, performs no client registration and is not reachable over
    the network. It exists so an operator (or a test) can present a real,
    verifiable credential to the connector.
    """
    key = _signing_key()
    if not key:
        raise AuthError(DENIED_NOT_CONFIGURED, status=503,
                        detail="no external signing key is configured")
    record = _principal_record(principal_id)
    ttl = max(1, min(int(ttl_seconds), max_token_lifetime()))
    granted = scopes if scopes is not None else list(record.get("scopes") or [])
    import jwt

    now = int(time.time())
    token_issuer = (issuer_override or issuer()).strip().rstrip("/")
    if issuer_override:
        from urllib.parse import urlsplit
        parsed_issuer = urlsplit(token_issuer)
        if (parsed_issuer.scheme not in {"http", "https"} or not parsed_issuer.netloc
                or parsed_issuer.username or parsed_issuer.password
                or parsed_issuer.query or parsed_issuer.fragment
                or parsed_issuer.path not in {"", "/"}):
            raise AuthError(DENIED_MALFORMED, status=400,
                            detail="issuer override must be an absolute HTTP(S) origin")
    # Caller-supplied metadata is applied first. Reserved identity, audience,
    # lifetime, scope and role claims are then set by the issuer and cannot be
    # overridden through extra_claims.
    payload = {
        **dict(extra_claims or {}),
        "sub": principal_id,
        "iss": token_issuer,
        "aud": audience(),
        "iat": now,
        "exp": now + ttl,
        "scope": " ".join(str(scope) for scope in granted),
        "client_id": str(record.get("client_id") or ""),
        "role": str(record.get("role") or ""),
    }
    algorithms = _algorithm_list()
    return jwt.encode(payload, key, algorithm=algorithms[0])


__all__ = [
    "AuthError",
    "CONTRACT",
    "DEFAULT_AUDIENCE",
    "DEFAULT_ISSUER",
    "Principal",
    "audience",
    "authenticate",
    "configured",
    "describe_principal",
    "issue_token",
    "issuer",
    "looks_like_jwt",
    "max_scopes",
    "max_token_lifetime",
    "policy",
    "principal_for",
    "principal_from_authorization_header",
]
