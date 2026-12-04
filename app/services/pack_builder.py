"""
BUILDING OFFLINE CITY PACKS (Phase 6).

A traveller downloads a city BEFORE the flight: its details and every place,
in one file. One pack per city, built by the server, served as a static file:

    var/packs/lisbon.3f9c0a1b2c3d4e5f.json.gz

    {"format": 1,
     "city":   { ...exactly what GET /cities/lisbon returns... },
     "places": [ ...exactly what GET /cities/lisbon/places returns... ]}

The apps parse it with the SAME code that reads the API (one DTO, two
sources), and keep it in Room / SwiftData for offline use.

WHEN A PACK IS BUILT (build_city_pack)
  1. read the city and its places in ONE snapshot (REPEATABLE READ): an
     editor's change committing half-way can't give a pack with the new
     city and the old places;
  2. a pack for this city's content_version (and this PACK_FORMAT) exists,
     and its file is on disk? Nothing to do. "Rebuilt only when the city's
     content really changed": content_version only moves when the content
     hash does (the import, or an editor's change);
  3. otherwise: JSON -> SHA-256 -> gzip -> write the file -> a city_packs row.

Who calls it:
  - scripts/import_content.py, right after an import (a deploy has packs at once);
  - the worker: `build_city_pack` after an editor's change, and the hourly
    `refresh_packs` cron, which also catches anything missed (Redis was down,
    the worker was off) and cleans up old files (app/jobs/pack_jobs.py).

NO LOCK NEEDED. Two builders of the same city (the cron and a job, two
workers) read the same data, so they produce the SAME bytes and the same
file name (app/domain/packs.py). The file is written to a temporary name
and then RENAMED into place: os.replace is atomic, so a reader sees either
no file or the whole file, never half of one. The row is inserted with ON
CONFLICT DO NOTHING. Running twice is just wasted work, never a wrong pack.
That's the payoff of content addressing.

CLEANUP (collect_old_packs). A replaced pack stays on disk for
pack_keep_days: a phone that read the previous manifest a minute ago can
still finish downloading. After that, its row and file go. The newest
pack of each city is never removed, however old.
"""

import asyncio
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import delete, select, text, tuple_
from sqlalchemy.dialects.postgresql import distinct_on, insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import settings
from app.domain.packs import PACK_FORMAT, canonical_json, compress, pack_file_name, sha256_hex
from app.models import CatalogStatus, City, CityPack, Place
from app.services.catalog_service import to_city_response, to_place_response

logger = logging.getLogger(__name__)

# A file nobody points at is only removed once it's this old. A builder
# writes its FILE first and its ROW second: a younger unreferenced file may
# be a pack whose row is about to be committed. (And a temporary file this
# old was left by a builder that crashed.)
UNREFERENCED_GRACE_SECONDS = 3600


@dataclass
class PackBuild:
    city_id: str
    built: bool  # False: the current pack was already there (or the city is retired)
    file_name: str | None = None
    version: int | None = None
    raw_bytes: int = 0
    gzip_bytes: int = 0


def pack_path(file_name: str) -> Path:
    return Path(settings.pack_dir) / file_name


def _write_atomically(file_name: str, data: bytes) -> None:
    """Write to a temporary file in the same folder, then rename it into place (atomic)."""
    folder = Path(settings.pack_dir)
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / file_name
    if final.exists():
        return  # content-addressed: the same name IS the same bytes
    temporary = folder / f".tmp-{uuid.uuid4().hex}"
    temporary.write_bytes(data)
    # Same folder = same file system: a rename, never a copy.
    os.replace(temporary, final)


async def build_city_pack(db: AsyncSession, city_id: str) -> PackBuild:
    """Build this city's pack if its current one is missing. Commits. (See the module docstring.)"""
    # Step 1: one snapshot for everything we read. SET TRANSACTION must be the
    # transaction's first statement, so end whatever the session had open.
    await db.commit()
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))

    city = await db.scalar(select(City).where(City.id == city_id))
    if city is None or city.status != CatalogStatus.ACTIVE:
        await db.commit()
        return PackBuild(city_id=city_id, built=False)

    # Step 2: already built for this version and format?
    existing = await db.scalar(
        select(CityPack).where(
            CityPack.city_id == city_id,
            CityPack.version == city.content_version,
            CityPack.format == PACK_FORMAT,
        )
    )
    if existing is not None and pack_path(existing.file_name).exists():
        await db.commit()
        return PackBuild(city_id=city_id, built=False, file_name=existing.file_name, version=existing.version)

    places = (
        await db.scalars(
            select(Place)
            .where(Place.city_id == city_id, Place.status == CatalogStatus.ACTIVE)
            # The order GET /cities/{id}/places uses, so the app can show the pack as is.
            .order_by(Place.rating.desc(), Place.name, Place.id)
        )
    ).all()
    place_records = []
    for place in places:
        place_records.append(to_place_response(place).model_dump(mode="json", by_alias=True))
    document = {
        "format": PACK_FORMAT,
        "city": to_city_response(city, len(places)).model_dump(mode="json", by_alias=True),
        "places": place_records,
    }
    version = city.content_version
    await db.commit()  # the read snapshot is done

    # Step 3: bytes, name, file, row.
    raw = canonical_json(document)
    sha256 = sha256_hex(raw)
    packed = compress(raw)
    file_name = pack_file_name(city_id, sha256)
    # File I/O blocks: do it in a thread, so the event loop keeps serving requests.
    await asyncio.to_thread(_write_atomically, file_name, packed)

    await db.execute(
        insert(CityPack)
        .values(
            city_id=city_id,
            sha256=sha256,
            version=version,
            format=PACK_FORMAT,
            file_name=file_name,
            place_count=len(places),
            raw_bytes=len(raw),
            gzip_bytes=len(packed),
            built_at=clock.utc_now(),
        )
        .on_conflict_do_nothing(index_elements=["city_id", "sha256"])
    )
    await db.commit()
    logger.info("Pack %s v%s: %s bytes, %s gzipped (%s)", city_id, version, len(raw), len(packed), file_name)
    return PackBuild(
        city_id=city_id, built=True, file_name=file_name, version=version, raw_bytes=len(raw), gzip_bytes=len(packed)
    )


async def build_all_packs(db: AsyncSession) -> list[PackBuild]:
    """Every active city's current pack (the ones already built are skipped quickly)."""
    city_ids = (
        await db.scalars(select(City.id).where(City.status == CatalogStatus.ACTIVE).order_by(City.id))
    ).all()
    results = []
    for city_id in city_ids:
        results.append(await build_city_pack(db, city_id))
    return results


def latest_packs_statement():
    """
    The newest pack of each city: DISTINCT ON (city_id), a PostgreSQL
    extension that keeps the FIRST row of each city in the ORDER BY.
    One query for the whole manifest.

    Only packs in THIS server's PACK_FORMAT (Phase 7 fix). During a deploy,
    an old worker still running the previous code can build a pack in the
    OLD format, newer by built_at; without this filter the manifest would
    hand phones a layout they no longer expect. The old-format rows aren't
    "newest" any more, so collect_old_packs removes them after keep_days.
    """
    return (
        select(CityPack)
        .where(CityPack.format == PACK_FORMAT)
        .ext(distinct_on(CityPack.city_id))
        .order_by(CityPack.city_id, CityPack.version.desc(), CityPack.built_at.desc())
    )


def _remove_files(folder: Path, keep: set[str], now: datetime) -> list[str]:
    """Delete packs nobody points at any more, and temporary files a crashed builder left (if old enough)."""
    removed = []
    if not folder.exists():
        return removed
    for path in folder.iterdir():
        if path.name in keep:
            continue
        if not (path.name.endswith(".json.gz") or path.name.startswith(".tmp-")):
            continue  # not ours: leave it alone
        if now.timestamp() - path.stat().st_mtime < UNREFERENCED_GRACE_SECONDS:
            continue
        path.unlink(missing_ok=True)
        removed.append(path.name)
    return removed


async def collect_old_packs(db: AsyncSession) -> list[str]:
    """
    Remove packs replaced more than pack_keep_days ago (rows and files).
    Returns the removed file names.
    """
    now = clock.utc_now()
    cutoff = now - timedelta(days=settings.pack_keep_days)
    newest = latest_packs_statement().subquery()
    newest_keys = select(newest.c.city_id, newest.c.sha256)
    await db.execute(
        delete(CityPack).where(
            CityPack.built_at < cutoff,
            tuple_(CityPack.city_id, CityPack.sha256).not_in(newest_keys),
        )
    )
    await db.commit()
    keep = set((await db.scalars(select(CityPack.file_name))).all())
    removed = await asyncio.to_thread(_remove_files, Path(settings.pack_dir), keep, now)
    if removed:
        logger.info("Removed %s old pack file(s)", len(removed))
    return removed
