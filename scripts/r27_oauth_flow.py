"""R27: drive the live OAuth 2.1 authorization-server flow end to end.

Registers a client (RFC 7591), runs the authorization-code + PKCE flow through
the real consent page, exchanges the code, calls the gateway's MCP endpoint with
the issued access token, refreshes, revokes, and proves the revoked token is
refused. Every step is recorded in a dated JSON artefact; no token, client secret
or consent code is ever written to the artefact or printed.

Usage::

    PYTHONPATH=. C:/Python314/python.exe scripts/r27_oauth_flow.py
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

EVIDENCE = Path("D:/NiblitAIOS/r27-evidence/oauth")
GATEWAY = (os.environ.get("NIBLIT_MCP_URL") or "http://127.0.0.1:8794").rstrip("/")
MCP_URL = GATEWAY + "/mcp"
REDIRECT = "http://127.0.0.1:33418/callback"


def read_consent_code() -> str:
    inline = (os.environ.get("NIBLIT_EXTERNAL_CONSENT_CODE") or "").strip()
    if inline:
        return inline
    path = (os.environ.get("NIBLIT_EXTERNAL_CONSENT_CODE_FILE") or "").strip()
    candidate = Path(path) if path else Path("D:/NiblitAIOS/secrets/mcp-consent.secret")
    return candidate.read_text(encoding="utf-8").strip()


def _mask(value: str | None) -> str | None:
    if not value:
        return None
    return f"{value[:10]}…len={len(value)}"


def http(method: str, url: str, *, json_body=None, form=None, headers=None,
         follow: bool = False, timeout: float = 120.0) -> dict:
    import httpx

    with httpx.Client(timeout=httpx.Timeout(timeout, connect=10.0),
                      follow_redirects=follow, trust_env=False) as client:
        started = time.perf_counter()
        response = client.request(method, url, json=json_body, data=form, headers=headers or {})
        elapsed = round((time.perf_counter() - started) * 1000, 1)
    try:
        body: object = response.json()
    except ValueError:
        body = response.text[:1500]
    return {"status": response.status_code, "ms": elapsed,
            "location": response.headers.get("location"),
            "www_authenticate": response.headers.get("www-authenticate"),
            "body": body}


def mcp_call(token: str, tool: str | None = None) -> dict:
    """One real MCP session against /mcp with the given bearer token."""
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    async def run() -> dict:
        import httpx2

        client = httpx2.AsyncClient(
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/json, text/event-stream"},
            timeout=httpx2.Timeout(180.0, connect=10.0), follow_redirects=False)
        result: dict = {"calls": []}
        try:
            async with streamable_http_client(MCP_URL, http_client=client) as (read, write):
                async with ClientSession(read, write) as session:
                    init = await session.initialize()
                    info = getattr(init, "server_info", None)
                    result["initialize"] = {
                        "server": getattr(info, "name", None),
                        "protocol": str(getattr(init, "protocol_version", None)),
                    }
                    listed = await session.list_tools()
                    result["tool_count"] = len(listed.tools)
                    if tool:
                        started = time.perf_counter()
                        response = await session.call_tool(tool, {})
                        text = "".join(getattr(item, "text", "") or ""
                                       for item in (getattr(response, "content", []) or []))
                        result["calls"].append({
                            "tool": tool,
                            "is_error": bool(getattr(response, "is_error", False)),
                            "ms": round((time.perf_counter() - started) * 1000, 1),
                            "text": text[:600]})
        except Exception as exc:
            result["error"] = type(exc).__name__
            result["detail"] = str(exc)[:300]
        finally:
            await client.aclose()
        return result

    return asyncio.run(run())


def main() -> int:
    EVIDENCE.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_path = EVIDENCE / f"oauth-flow-{stamp}.json"
    out: dict = {"artifact_kind": "r27.oauth-flow/1",
                 "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "gateway": GATEWAY, "redirect_uri": REDIRECT, "steps": {}}
    steps = out["steps"]

    steps["protected_resource_metadata"] = http(
        "GET", f"{GATEWAY}/.well-known/oauth-protected-resource")
    server_meta = http("GET", f"{GATEWAY}/.well-known/oauth-authorization-server")
    steps["authorization_server_metadata"] = server_meta
    meta = server_meta["body"] if isinstance(server_meta["body"], dict) else {}
    scopes = " ".join(meta.get("scopes_supported") or ["niblit.read"])
    for key in ("issuer", "authorization_endpoint", "token_endpoint",
                "registration_endpoint", "revocation_endpoint",
                "code_challenge_methods_supported", "grant_types_supported",
                "scopes_supported", "response_types_supported"):
        steps.setdefault("metadata_fields", {})[key] = meta.get(key)

    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(12)

    registration = http("POST", f"{GATEWAY}/register", json_body={
        "client_name": "Niblit ChatGPT connector (evidence run)",
        "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        "scope": scopes,
    })
    client = registration["body"] if isinstance(registration["body"], dict) else {}
    client_id = client.get("client_id")
    steps["registration"] = {"status": registration["status"], "ms": registration["ms"],
                             "client_id": client_id,
                             "redirect_uris": client.get("redirect_uris"),
                             "auth_method": client.get("token_endpoint_auth_method"),
                             "client_secret_issued": bool(client.get("client_secret"))}

    steps["registration_bad_redirect"] = {
        "status": http("POST", f"{GATEWAY}/register", json_body={
            "client_name": "bad",
            "redirect_uris": ["http://evil.example.com/callback"],
            "grant_types": ["authorization_code"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none"}).get("status")}

    if not client_id:
        out["result"] = "registration_failed"
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(json.dumps({"artifact": str(out_path), "result": out["result"]}, indent=2))
        return 1

    authorize_url = f"{GATEWAY}/authorize?" + urlencode({
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "scope": scopes, "state": state, "code_challenge": challenge,
        "code_challenge_method": "S256", "resource": GATEWAY})
    authorize = http("GET", authorize_url)
    location = authorize["location"] or ""
    steps["authorize"] = {"status": authorize["status"],
                          "redirects_to_consent": location.startswith(f"{GATEWAY}/consent"),
                          "leaks_code": "code=" in location}
    request_id = parse_qs(urlparse(location).query).get("request_id", [""])[0]

    page = http("GET", f"{GATEWAY}/consent?request_id={request_id}") if request_id else {"status": 0}
    page_body = page["body"] if isinstance(page["body"], str) else ""
    steps["consent_page"] = {"status": page["status"],
                             "has_form": 'name="code"' in page_body,
                             "names_client": "ChatGPT" in page_body,
                             "leaks_consent_code": read_consent_code() in page_body}

    code = ""
    if request_id:
        wrong = http("POST", f"{GATEWAY}/consent",
                     form={"request_id": request_id, "decision": "approve", "code": "wrong-code"})
        steps["consent_wrong_code"] = {"status": wrong["status"]}
        approve = http("POST", f"{GATEWAY}/consent",
                       form={"request_id": request_id, "decision": "approve",
                             "code": read_consent_code()})
        approval_location = approve["location"] or ""
        steps["consent_approve"] = {
            "status": approve["status"],
            "redirects_to_callback": approval_location.startswith(REDIRECT),
            "keeps_state": f"state={state}" in approval_location,
            "issued_code": "code=" in approval_location}
        code = parse_qs(urlparse(approval_location).query).get("code", [""])[0]

    if not code:
        out["result"] = "no_authorization_code"
        out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(json.dumps({"artifact": str(out_path), "result": out["result"]}, indent=2))
        return 1

    token_response = http("POST", f"{GATEWAY}/token", form={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT, "client_id": client_id, "code_verifier": verifier})
    tokens = token_response["body"] if isinstance(token_response["body"], dict) else {}
    access = tokens.get("access_token") or ""
    refresh = tokens.get("refresh_token") or ""
    steps["token_exchange"] = {
        "status": token_response["status"], "ms": token_response["ms"],
        "token_type": tokens.get("token_type"), "expires_in": tokens.get("expires_in"),
        "scope": tokens.get("scope"),
        "access_token_masked": _mask(access), "refresh_token_issued": bool(refresh),
        "error": tokens.get("error")}

    steps["code_replay"] = {"status": http("POST", f"{GATEWAY}/token", form={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier}).get("status")}

    if access:
        steps["mcp_with_oauth_token"] = mcp_call(access, "niblit_system_status")

    rotated = {"access_token": "", "refresh_token": ""}
    if refresh:
        refreshed = http("POST", f"{GATEWAY}/token", form={
            "grant_type": "refresh_token", "refresh_token": refresh, "client_id": client_id})
        body = refreshed["body"] if isinstance(refreshed["body"], dict) else {}
        rotated = {"access_token": body.get("access_token") or "",
                   "refresh_token": body.get("refresh_token") or ""}
        steps["refresh"] = {"status": refreshed["status"],
                            "rotated_access": bool(rotated["access_token"]),
                            "rotated_refresh": bool(rotated["refresh_token"]),
                            "old_access_now_refused": bool(access) and not _token_accepted(access),
                            "error": body.get("error")}

    if rotated["access_token"]:
        steps["mcp_with_rotated_token"] = {"tool_count": mcp_call(
            rotated["access_token"]).get("tool_count")}
        steps["revoke"] = {"status": http("POST", f"{GATEWAY}/revoke", form={
            "token": rotated["access_token"], "token_type_hint": "access_token",
            "client_id": client_id}).get("status")}
        steps["post_revoke"] = {"accepted": _token_accepted(rotated["access_token"])}

    steps["healthz_oauth"] = (http("GET", f"{GATEWAY}/healthz").get("body") or {}).get("oauth")

    out["result"] = "ok" if (
        steps["registration"]["status"] == 201
        and steps["authorize"]["redirects_to_consent"] is not False
        and steps["consent_approve"].get("redirects_to_callback")
        and steps["token_exchange"]["status"] == 200
        and not steps.get("mcp_with_oauth_token", {}).get("error")
        and steps["mcp_with_oauth_token"].get("tool_count") == 15
        and not steps.get("post_revoke", {}).get("accepted", True)) else "attention"
    out["finished_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    out_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({
        "artifact": str(out_path),
        "result": out["result"],
        "token_status": steps["token_exchange"]["status"],
        "tools": steps.get("mcp_with_oauth_token", {}).get("tool_count"),
        "refresh": steps.get("refresh", {}).get("status"),
        "revoked_refused": not steps.get("post_revoke", {}).get("accepted", True),
    }, indent=2))
    return 0


def _token_accepted(token: str) -> bool:
    """A revoked/refreshed token must be refused: probe /mcp initialize."""
    probe = http("POST", MCP_URL, headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json"},
        json_body={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                   "params": {"protocolVersion": "2025-11-25", "capabilities": {},
                              "clientInfo": {"name": "probe", "version": "0"}}})
    return probe["status"] != 401


if __name__ == "__main__":
    raise SystemExit(main())
