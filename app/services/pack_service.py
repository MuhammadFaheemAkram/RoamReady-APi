"""
PackService: the public, read-only side of the offline packs (Phase 6).

    GET /packs/manifest          which pack of each city is current (ETag, max-age=60)
    GET /packs/{cityId}          302 to that city's current pack file
    GET /static/packs/{file}     the file itself: immutable, cached for a year

TWO KINDS OF CACHING, ON PURPOSE
  - the MANIFEST changes (whenever any city does), so it's cached briefly
    (max-age=60) and revalidated with its ETag: a phone that checks every
    app start pays a 304, a few hundred bytes;
  - a PACK FILE never changes (its name is its content's hash), so it's
    cached "forever": Cache-Control: public, max-age=31536000, immutable.
    `immutable` tells browsers and CDNs not even to revalidate it.
That split is the whole trick: everything that changes is tiny, and
everything big never changes. Phase 8 puts nginx in front as the "CDN".

THE MANIFEST ETAG IS A HASH OF ITS CONTENT. Unlike the catalog's version
ETags (Phase 1), the manifest is built from one cheap query, so hashing the
finished answer is simple and exact.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import AppError, NotFoundError
from app.domain.packs import PACK_FORMAT, canonical_json, sha256_hex
from app.models import CatalogStatus, City, CityPack
from app.schemas.packs import PackEntry, PackManifest
from app.services.pack_builder import latest_packs_statement

IMMUTABLE_CACHE_CONTROL = "public, max-age=31536000, immutable"


class PackNotReadyError(AppError):
    """The city exists, but its first pack hasn't been built yet (a brand-new city, the worker is behind)."""

    status_code = 503
    code = "PACK_NOT_READY"
    headers = {"Retry-After": "60"}


def pack_url(file_name: str) -> str:
    return settings.pack_url_prefix + file_name


def manifest_cache_headers(etag: str) -> dict[str, str]:
    return {"ETag": etag, "Cache-Control": f"public, max-age={settings.manifest_max_age_seconds}"}


class PackService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def manifest(self) -> tuple[PackManifest, str]:
        """The manifest and its ETag. Retired cities are left out (their packs stay on disk a while)."""
        newest = latest_packs_statement().subquery()
        statement = (
            select(newest, City.name)
            .join(City, City.id == newest.c.city_id)
            .where(City.status == CatalogStatus.ACTIVE)
            .order_by(newest.c.city_id)
        )
        entries = []
        for row in (await self.db.execute(statement)).mappings().all():
            entries.append(
                PackEntry(
                    city_id=row["city_id"],
                    city_name=row["name"],
                    version=row["version"],
                    sha256=row["sha256"],
                    url=pack_url(row["file_name"]),
                    bytes=row["raw_bytes"],
                    gzip_bytes=row["gzip_bytes"],
                    place_count=row["place_count"],
                    built_at=row["built_at"],
                )
            )
        manifest = PackManifest(format=PACK_FORMAT, packs=entries)
        body = canonical_json(manifest.model_dump(mode="json", by_alias=True))
        etag = f'"manifest-{sha256_hex(body)[:32]}"'
        return manifest, etag

    async def current_file(self, city_id: str) -> str:
        """The file name of the city's newest pack. 404 unknown or retired city; 503 not built yet."""
        city = await self.db.get(City, city_id)
        if city is None or city.status != CatalogStatus.ACTIVE:
            raise NotFoundError(f"No city {city_id!r}.")
        statement = latest_packs_statement().where(CityPack.city_id == city_id)
        pack = await self.db.scalar(statement)
        if pack is None:
            raise PackNotReadyError("This city's pack is being built. Try again in a minute.")
        return pack.file_name

