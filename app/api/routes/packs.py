"""
Offline city packs (Phase 6): public, no login (the catalog is public).

    GET /api/v1/packs/manifest          which pack of each city is current
    GET /api/v1/packs/{cityId}          302 to the city's current pack
    GET /static/packs/{fileName}        the pack file (immutable)

The file route lives OUTSIDE /api/v1 (`files_router`): it's a static
file, not an API answer, and in Phase 8 nginx serves that path straight
from disk, before a request ever reaches Python.
"""

from typing import Annotated

from fastapi import APIRouter, Path, Request, Response
from fastapi.responses import FileResponse, RedirectResponse

from app.api.deps import PackServiceDep
from app.api.openapi_errors import errors
from app.core.exceptions import NotFoundError
from app.core.http_cache import if_none_match_matches
from app.domain.packs import FILE_NAME_PATTERN
from app.schemas.errors import ErrorResponse
from app.schemas.packs import PackManifest
from app.services.pack_builder import pack_path
from app.services.pack_service import IMMUTABLE_CACHE_CONTROL, manifest_cache_headers, pack_url

router = APIRouter(prefix="/packs", tags=["Offline packs"])
files_router = APIRouter(tags=["Offline packs"])


@router.get("/manifest", response_model=PackManifest, responses={304: {"description": "Not modified"}})
async def pack_manifest(request: Request, response: Response, service: PackServiceDep):
    """
    One entry per active city: its current pack's `url`, `sha256` and sizes.
    Send `If-None-Match` with the last ETag: **304** when nothing changed.
    """
    manifest, etag = await service.manifest()
    headers = manifest_cache_headers(etag)
    if if_none_match_matches(request, etag):
        return Response(status_code=304, headers=headers)
    response.headers.update(headers)
    return manifest


# Phase 8 (Schemathesis): documented as what it really is, a 302 with no
# body (response_class=RedirectResponse: no "application/json" promised),
# plus the JSON errors.
@router.get(
    "/{city_id}",
    status_code=302,
    response_class=RedirectResponse,
    responses={
        302: {
            "description": "The city's current pack file",
            "headers": {"Location": {"description": "/static/packs/<city>.<hash>.json.gz", "schema": {"type": "string"}}},
        },
        **errors(404),
        503: {"model": ErrorResponse, "description": "PACK_NOT_READY: the first build hasn't finished (Retry-After)."},
    },
)
async def city_pack(city_id: str, service: PackServiceDep):
    """
    **302** to the city's current pack file. Convenient for "download Lisbon";
    the manifest is better for "sync everything" (it has the hashes).
    **404** unknown city. **503 PACK_NOT_READY** (with Retry-After) before the first build.
    """
    file_name = await service.current_file(city_id)
    # The redirect itself changes with each new pack: cache it only briefly.
    return RedirectResponse(pack_url(file_name), status_code=302, headers={"Cache-Control": "public, max-age=60"})


# Outside /api/v1, so the router-level error docs (app/api/router.py) don't
# reach it: listed here (Phase 8, Schemathesis: the 404 wasn't documented,
# and the 422 had FastAPI's default body, not ours).
@files_router.get(
    "/static/packs/{file_name}",
    response_class=FileResponse,
    responses={200: {"content": {"application/gzip": {}}, "description": "The gzipped pack"}, **errors(404, 422)},
)
async def pack_file(file_name: Annotated[str, Path(pattern=FILE_NAME_PATTERN)]):
    """
    The pack itself: gzip-compressed JSON (`application/gzip`: gunzip it,
    then check its SHA-256 against the manifest). Never changes, so it's
    cached for a year. The name pattern refuses anything that isn't a pack
    name (no `..`, no `/`): only this folder's packs can be read.
    """
    path = pack_path(file_name)
    if not path.is_file():
        raise NotFoundError("No such pack (it may have been replaced long ago: read the manifest again).")
    return FileResponse(path, media_type="application/gzip", headers={"Cache-Control": IMMUTABLE_CACHE_CONTROL})
