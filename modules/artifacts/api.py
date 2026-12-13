"""Core artifact endpoints.

Creation and grants are mutation-guarded. A download needs either a short-lived
HttpOnly grant cookie issued by an authenticated POST, or a control-guarded
loopback request from the artifact's own owner. The bytes are served with an
attachment disposition and no caching; no credential ever appears in the URL.
"""

from __future__ import annotations

import re
import secrets
import time
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from modules import control_api as control

from .cv import CVError, cv_blocks, cv_filename, normalize_cv
from .pdf_writer import render_pdf
from .store import ARTIFACT_ID, ArtifactError, get_store

router = APIRouter(prefix="/api/artifacts", tags=["artifacts"])

GRANT_COOKIE = "niblit_artifact_grant"
GRANT_TTL_SECONDS = 120
_grants: dict[str, tuple[str, str, float]] = {}

_INSTANCE = re.compile(r"^[0-9a-f]{32}$")


def caller_owner(request: Request) -> str:
    instance = (request.headers.get("x-niblit-desktop-instance") or "").strip()
    if _INSTANCE.fullmatch(instance):
        return f"desktop:{instance}"
    return "desktop-local"


class CVRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cv: dict[str, Any]
    filename: str | None = Field(default=None, max_length=120)
    ttl_seconds: int = Field(default=24 * 60 * 60, ge=60, le=7 * 24 * 60 * 60)


def _artifact_error(exc: ArtifactError) -> HTTPException:
    return HTTPException(exc.status, detail={"code": exc.code, "detail": exc.detail or exc.code})


@router.post("/cv")
def create_cv_artifact(body: CVRequest, request: Request) -> dict[str, Any]:
    control.guard(request, mutation=True)
    try:
        cv = normalize_cv(body.cv)
        data = render_pdf(cv_blocks(cv))
        store = get_store()
        store.purge_expired()
        entry = store.create(
            data=data,
            filename=body.filename or cv_filename(cv),
            owner=caller_owner(request),
            ttl_seconds=body.ttl_seconds,
        )
    except CVError as exc:
        raise HTTPException(422, detail={"code": exc.code, "detail": exc.detail or exc.code}) from exc
    except ArtifactError as exc:
        raise _artifact_error(exc) from exc
    control.audit(request, "artifact.cv.create", entry["artifact_id"], "ok",
                  {"size": entry["size"], "expires_at": entry["expires_at"]})
    return {"artifact": {**entry, "download_path": f"/api/artifacts/{entry['artifact_id']}/download"}}


@router.get("/{artifact_id}")
def artifact_metadata(artifact_id: str, request: Request) -> dict[str, Any]:
    control.guard(request)
    try:
        entry = get_store().metadata(artifact_id, owner=caller_owner(request))
    except ArtifactError as exc:
        raise _artifact_error(exc) from exc
    return {**entry, "download_path": f"/api/artifacts/{artifact_id}/download"}


@router.post("/{artifact_id}/download-grant")
def artifact_download_grant(artifact_id: str, request: Request) -> dict[str, Any]:
    """Mint a short-lived, path-scoped capability so a plain link can download.

    The value is delivered in an HttpOnly cookie, never in a URL or a log line.
    It is bound to this artifact and this caller, and it is consumed on use.
    """
    control.guard(request, mutation=True)
    if not ARTIFACT_ID.fullmatch(artifact_id):
        raise HTTPException(400, detail={"code": "artifact_id_invalid"})
    owner = caller_owner(request)
    try:
        get_store().metadata(artifact_id, owner=owner)
    except ArtifactError as exc:
        raise _artifact_error(exc) from exc

    token = secrets.token_urlsafe(32)
    now = time.time()
    for key, (_, _, expires) in list(_grants.items()):
        if expires <= now:
            _grants.pop(key, None)
    _grants[token] = (artifact_id, owner, now + GRANT_TTL_SECONDS)

    response = JSONResponse(
        {
            "granted": True,
            "artifact_id": artifact_id,
            "expires_in": GRANT_TTL_SECONDS,
            "download_path": f"/api/artifacts/{artifact_id}/download",
        }
    )
    secure = request.url.scheme == "https" or (request.headers.get("x-forwarded-proto") == "https")
    cookie = f"{GRANT_COOKIE}={token}; Path=/api/artifacts/; Max-Age={GRANT_TTL_SECONDS}; HttpOnly; SameSite=Strict"
    if secure:
        cookie += "; Secure"
    response.headers.append("set-cookie", cookie)
    response.headers["cache-control"] = "no-store"
    return response


@router.get("/{artifact_id}/download")
def artifact_download(artifact_id: str, request: Request):
    if not ARTIFACT_ID.fullmatch(artifact_id):
        raise HTTPException(404, detail={"code": "artifact_id_invalid"})

    token = request.cookies.get(GRANT_COOKIE, "")
    granted = _grants.get(token)
    if granted and granted[0] == artifact_id and granted[2] > time.time():
        _grants.pop(token, None)
        owner_ok = True
    else:
        control.guard(request)
        owner_ok = True
        try:
            if get_store().owner_of(artifact_id) != caller_owner(request):
                owner_ok = False
        except ArtifactError as exc:
            raise _artifact_error(exc) from exc
    if not owner_ok:
        raise HTTPException(403, detail={"code": "artifact_not_owned"})

    try:
        path, entry = get_store().open_for_download(artifact_id)
    except ArtifactError as exc:
        raise _artifact_error(exc) from exc

    return FileResponse(
        path,
        media_type="application/pdf",
        filename=str(entry["filename"]),
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'",
            "Referrer-Policy": "no-referrer",
        },
    )

