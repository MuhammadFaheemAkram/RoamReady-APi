"""
CatalogAdminService: editors change cities and places (Phase 6).

    GET   /admin/cities                       every city, retired ones too, with its newest pack
    GET   /admin/cities/{id}                  + ETag
    PATCH /admin/cities/{id}                  If-Match required
    GET   /admin/cities/{id}/places           retired places too
    POST  /admin/cities/{id}/places           a new place
    GET   /admin/places/{id}                  + ETag
    PATCH /admin/places/{id}                  If-Match required; status RETIRED / ACTIVE
    GET   /admin/audit?cityId=                who changed what, newest first

EVERY CHANGE, IN ONE TRANSACTION
    1. take the CATALOG lock (the import's advisory lock, 7201): one catalog
       writer at a time, the file import included. Catalog edits are rare,
       so one coarse lock is simpler than ordering row locks right (and it
       rules out a deadlock between an import and an edit);
    2. the row, locked; compare its ETag with If-Match (412 if it moved);
    3. apply the fields that were sent; nothing really changed? 200, and
       nothing else happens (no version, no audit row, no rebuild);
    4. CHECK THE WHOLE CITY with the content files' own rules (shape, 50 km
       from the centre, inside the bounds, no two places on one spot):
       app/domain/content.validate_city. One rule book for files and API;
    5. the city: new content_hash, content_version + 1, edited_at = now;
       the catalog version + 1 (so GET /cities answers a new ETag);
    6. an audit row with only the changed fields;
    7. COMMIT, then ask the worker to rebuild the city's pack.

Step 7 is AFTER the commit (like Phase 4's pushes): a job enqueued before
could run before the change is visible and build the OLD content. If
Redis is down, the hourly refresh_packs cron builds it anyway.

THE FILES VS THE DATABASE. Until now content/cities/*.yaml was the only
source. After an editor's change, the DATABASE has something the file
doesn't. `edited_at` marks that city: the import then skips it (and says
so), instead of quietly undoing the fix on the next deploy.
`import_content --force` gives control back to the file.
"""

from collections.abc import Callable

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock, queue
from app.core.exceptions import (
    BusinessRuleError,
    ConflictError,
    NotFoundError,
    PreconditionFailedError,
    PreconditionRequiredError,
)
from app.domain.content import validate_city
from app.domain.packs import canonical_json, sha256_hex
from app.models import AuditAction, CatalogAudit, CatalogState, CatalogStatus, City, CityPack, Place, PlaceSource, User
from app.schemas.admin import (
    AuditActor,
    AuditEntry,
    AuditPage,
    Bounds,
    CityAdmin,
    CityUpdate,
    PackInfo,
    PlaceAdmin,
    PlaceCreate,
    PlaceUpdate,
)
from app.services.catalog_import import IMPORT_LOCK_KEY
from app.services.catalog_service import place_count_column
from app.services.pack_builder import latest_packs_statement

BUILD_JOB = "build_pack"
FORMER_EDITOR = "A former editor"

CITY_FIELDS = (
    "name",
    "country",
    "description",
    "image_url",
    "travel_tips",
    "time_zone",
    "latitude",
    "longitude",
    "bounds_south",
    "bounds_west",
    "bounds_north",
    "bounds_east",
)
# Phase 7: source and osm_ref too. An editor can't PATCH them (they come
# from an approval or a merge), but they belong in the ETag and the audit.
PLACE_FIELDS = (
    "name",
    "description",
    "category",
    "image_url",
    "rating",
    "latitude",
    "longitude",
    "status",
    "source",
    "osm_ref",
)


class ContentRulesError(BusinessRuleError):
    code = "CONTENT_RULES"


class PlaceIdTakenError(ConflictError):
    code = "PLACE_ID_TAKEN"


class LastPlaceError(ConflictError):
    code = "LAST_PLACE"


class CityRetiredError(ConflictError):
    code = "CITY_RETIRED"


# ------------------------------------------------------------------ ETags


def _plain(value):
    """A field's value as JSON-friendly data (enums as their names)."""
    if hasattr(value, "value"):
        return value.value
    if isinstance(value, list):
        return list(value)
    return value


def fields_of(row, names: tuple[str, ...]) -> dict:
    values = {}
    for name in names:
        values[name] = _plain(getattr(row, name))
    return values


def admin_etag(values: dict) -> str:
    """A hash of the editable fields: changes exactly when one of them does."""
    return f'"a-{sha256_hex(canonical_json(values))[:16]}"'


def city_etag(city: City) -> str:
    return admin_etag({**fields_of(city, CITY_FIELDS), "status": city.status.value})


def place_etag(place: Place) -> str:
    return admin_etag(fields_of(place, PLACE_FIELDS))


def check_if_match(header: str | None, current: str) -> None:
    """428 without If-Match; 412 when none of the listed tags is the current one. `*` = any version."""
    if header is None:
        raise PreconditionRequiredError("Send If-Match with the ETag from your last GET.")
    if header.strip() == "*":
        return
    for candidate in header.split(","):
        tag = candidate.strip()
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag == current:
            return
    raise PreconditionFailedError("Someone changed this since you loaded it. Load it again, then redo your change.")


def diff(before: dict, after: dict) -> dict:
    """Only the fields that changed: {"name": {"from": "Lisboa", "to": "Lisbon"}}."""
    changes = {}
    for name in after:
        if before.get(name) != after[name]:
            changes[name] = {"from": before.get(name), "to": after[name]}
    return changes


# ------------------------------------------------------------------ records


def to_place_admin(place: Place) -> PlaceAdmin:
    return PlaceAdmin(
        id=place.id,
        city_id=place.city_id,
        name=place.name,
        description=place.description,
        category=place.category,
        image_url=place.image_url,
        rating=place.rating,
        latitude=place.latitude,
        longitude=place.longitude,
        status=place.status,
        source=place.source,
        osm_ref=place.osm_ref,
        updated_at=place.updated_at,
    )


def to_city_admin(city: City, place_count: int, pack: CityPack | None) -> CityAdmin:
    pack_info = None
    if pack is not None:
        pack_info = PackInfo(version=pack.version, sha256=pack.sha256, gzip_bytes=pack.gzip_bytes, built_at=pack.built_at)
    return CityAdmin(
        id=city.id,
        name=city.name,
        country=city.country,
        description=city.description,
        image_url=city.image_url,
        travel_tips=city.travel_tips,
        time_zone=city.time_zone,
        latitude=city.latitude,
        longitude=city.longitude,
        bounds=Bounds(south=city.bounds_south, west=city.bounds_west, north=city.bounds_north, east=city.bounds_east),
        status=city.status,
        version=city.content_version,
        place_count=place_count,
        edited_at=city.edited_at,
        pack=pack_info,
    )


class CatalogAdminService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user

    # ------------------------------------------------------------------ reads

    async def _newest_packs(self) -> dict[str, CityPack]:
        packs = {}
        for pack in (await self.db.scalars(latest_packs_statement())).all():
            packs[pack.city_id] = pack
        return packs

    async def list_cities(self) -> list[CityAdmin]:
        packs = await self._newest_packs()
        rows = (await self.db.execute(select(City, place_count_column()).order_by(City.name, City.id))).all()
        cities = []
        for city, place_count in rows:
            cities.append(to_city_admin(city, place_count, packs.get(city.id)))
        return cities

    async def _city_admin(self, city: City) -> CityAdmin:
        place_count = await self.db.scalar(select(place_count_column()).where(City.id == city.id))
        pack = await self.db.scalar(latest_packs_statement().where(CityPack.city_id == city.id))
        return to_city_admin(city, place_count, pack)

    async def get_city(self, city_id: str) -> tuple[CityAdmin, str]:
        city = await self.db.get(City, city_id)
        if city is None:
            raise NotFoundError(f"No city {city_id!r}.")
        return await self._city_admin(city), city_etag(city)

    async def list_places(self, city_id: str) -> list[PlaceAdmin]:
        if await self.db.get(City, city_id) is None:
            raise NotFoundError(f"No city {city_id!r}.")
        places = await self.db.scalars(select(Place).where(Place.city_id == city_id).order_by(Place.name, Place.id))
        return [to_place_admin(place) for place in places.all()]

    async def get_place(self, place_id: str) -> tuple[PlaceAdmin, str]:
        place = await self.db.get(Place, place_id)
        if place is None:
            raise NotFoundError(f"No place {place_id!r}.")
        return to_place_admin(place), place_etag(place)

    async def audit(self, city_id: str | None, before: int | None, limit: int) -> AuditPage:
        statement = (
            select(CatalogAudit, User.name)
            .outerjoin(User, User.id == CatalogAudit.actor_id)
            .order_by(CatalogAudit.id.desc())
            .limit(limit + 1)  # one extra row: is there an older page?
        )
        if city_id is not None:
            statement = statement.where(CatalogAudit.city_id == city_id)
        if before is not None:
            statement = statement.where(CatalogAudit.id < before)
        rows = (await self.db.execute(statement)).all()
        items = []
        for entry, actor_name in rows[:limit]:
            actor_id = str(entry.actor_id) if entry.actor_id is not None else None
            items.append(
                AuditEntry(
                    id=entry.id,
                    action=entry.action,
                    city_id=entry.city_id,
                    place_id=entry.place_id,
                    actor=AuditActor(id=actor_id, name=actor_name or FORMER_EDITOR),
                    changes=entry.changes,
                    city_version=entry.city_version,
                    created_at=entry.created_at,
                )
            )
        next_before = items[-1].id if len(rows) > limit else None
        return AuditPage(items=items, next_before=next_before)

    # ------------------------------------------------------------------ writes

    async def _lock_catalog(self) -> None:
        await self.db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": IMPORT_LOCK_KEY})

    async def _live_city(self, city_id: str) -> City:
        city = await self.db.get(City, city_id, with_for_update=True, populate_existing=True)
        if city is None:
            raise NotFoundError(f"No city {city_id!r}.")
        if city.status != CatalogStatus.ACTIVE:
            raise CityRetiredError("This city was retired (it's no longer in the content files).")
        return city

    async def _check_city(self, city: City) -> str:
        """Step 4: the whole city, as the content files' rules see it. Returns its new content hash."""
        await self.db.flush()
        places = (
            await self.db.scalars(
                select(Place).where(Place.city_id == city.id, Place.status == CatalogStatus.ACTIVE).order_by(Place.id)
            )
        ).all()
        place_data = []
        for place in places:
            record = {
                "id": place.id,
                "name": place.name,
                "description": place.description,
                "category": place.category,
                "image_url": place.image_url,
                "rating": place.rating,
                "latitude": place.latitude,
                "longitude": place.longitude,
            }
            # Phase 7: written the way a content file would (left out when
            # not set), so the hash equals the file's once it's copied there.
            if place.source == PlaceSource.OSM:
                record["source"] = place.source
            if place.osm_ref is not None:
                record["osm_ref"] = place.osm_ref
            place_data.append(record)
        data = {
            "id": city.id,
            "name": city.name,
            "country": city.country,
            "description": city.description,
            "image_url": city.image_url,
            "travel_tips": list(city.travel_tips),
            "time_zone": city.time_zone,
            "latitude": city.latitude,
            "longitude": city.longitude,
            "bounds": {
                "south": city.bounds_south,
                "west": city.bounds_west,
                "north": city.bounds_north,
                "east": city.bounds_east,
            },
            "places": place_data,
        }
        content, problems = validate_city(data, city.id)
        if problems:
            errors = [{"field": "", "location": "content", "message": problem} for problem in problems]
            raise ContentRulesError("This change breaks the catalog's content rules.", errors=errors)
        return content.content_hash()

    async def _save(
        self,
        city: City,
        action: AuditAction,
        place_id: str | None,
        changes: dict,
        before_commit: Callable[[], None] | None = None,
    ) -> None:
        """
        Steps 4 to 7 (see the module docstring). `before_commit` (Phase 7)
        lets the caller change one more row in the SAME transaction: an
        approval marks its candidate APPROVED together with the new place.
        """
        now = clock.utc_now()
        city.content_hash = await self._check_city(city)
        city.content_version = city.content_version + 1
        city.edited_at = now
        state = await self.db.get(CatalogState, 1, with_for_update=True)
        state.version = state.version + 1
        state.updated_at = now
        self.db.add(
            CatalogAudit(
                actor_id=self.user.id,
                action=action,
                city_id=city.id,
                place_id=place_id,
                changes=changes,
                city_version=city.content_version,
                created_at=now,
            )
        )
        if before_commit is not None:
            before_commit()
        await self.db.commit()
        # The job id names the version: two quick edits enqueue two builds,
        # and the second one's build is the one that matters (it reads the
        # newest data either way).
        await queue.enqueue(BUILD_JOB, city.id, job_id=f"pack:{city.id}:v{city.content_version}")

    async def update_city(self, city_id: str, data: CityUpdate, if_match: str | None) -> tuple[CityAdmin, str]:
        await self._lock_catalog()
        city = await self._live_city(city_id)
        check_if_match(if_match, city_etag(city))

        before = fields_of(city, CITY_FIELDS)
        sent = data.model_fields_set
        for name in ("name", "country", "description", "image_url", "time_zone", "latitude", "longitude"):
            if name in sent:
                setattr(city, name, getattr(data, name))
        if "travel_tips" in sent:
            city.travel_tips = list(data.travel_tips)
        if "bounds" in sent:
            city.bounds_south = data.bounds.south
            city.bounds_west = data.bounds.west
            city.bounds_north = data.bounds.north
            city.bounds_east = data.bounds.east
        changes = diff(before, fields_of(city, CITY_FIELDS))
        if changes:
            await self._save(city, AuditAction.CITY_UPDATED, None, changes)
        else:
            await self.db.commit()  # nothing changed: release the lock, keep the version
        city = await self.db.get(City, city_id, populate_existing=True)
        return await self._city_admin(city), city_etag(city)

    async def create_place(
        self,
        city_id: str,
        data: PlaceCreate,
        osm_ref: str | None = None,
        before_commit: Callable[[Place], None] | None = None,
    ) -> tuple[PlaceAdmin, str]:
        """
        A new place. Phase 7: an approved OpenStreetMap candidate comes
        through here too (with its `osm_ref`, as source OSM), so it gets
        the same checks, version, audit row and pack rebuild as any place.
        """
        await self._lock_catalog()
        city = await self._live_city(city_id)
        if await self.db.get(Place, data.id) is not None:
            # Retired places keep their id too: a trip may still point at it.
            raise PlaceIdTakenError(f"The id {data.id!r} is already used (place ids are permanent).")
        place = Place(
            id=data.id,
            city_id=city.id,
            name=data.name,
            description=data.description,
            category=data.category,
            image_url=data.image_url,
            rating=data.rating,
            latitude=data.latitude,
            longitude=data.longitude,
            status=CatalogStatus.ACTIVE,
            source=PlaceSource.OSM if osm_ref is not None else PlaceSource.MANUAL,
            osm_ref=osm_ref,
        )
        self.db.add(place)
        await self.db.flush()
        changes = diff({}, fields_of(place, PLACE_FIELDS))
        callback = None
        if before_commit is not None:

            def run_before_commit() -> None:
                before_commit(place)

            callback = run_before_commit
        await self._save(city, AuditAction.PLACE_CREATED, place.id, changes, callback)
        place = await self.db.get(Place, data.id, populate_existing=True)
        return to_place_admin(place), place_etag(place)

    async def update_place(self, place_id: str, data: PlaceUpdate, if_match: str | None) -> tuple[PlaceAdmin, str]:
        await self._lock_catalog()
        city_id = await self.db.scalar(select(Place.city_id).where(Place.id == place_id))
        if city_id is None:
            raise NotFoundError(f"No place {place_id!r}.")
        city = await self._live_city(city_id)
        place = await self.db.get(Place, place_id, with_for_update=True, populate_existing=True)
        check_if_match(if_match, place_etag(place))

        before = fields_of(place, PLACE_FIELDS)
        sent = data.model_fields_set
        for name in ("name", "description", "category", "image_url", "rating", "latitude", "longitude"):
            if name in sent:
                setattr(place, name, getattr(data, name))
        if "status" in sent:
            place.status = CatalogStatus(data.status)
        changes = diff(before, fields_of(place, PLACE_FIELDS))
        if not changes:
            await self.db.commit()
            return to_place_admin(place), place_etag(place)

        action = AuditAction.PLACE_UPDATED
        if "status" in changes:
            if place.status == CatalogStatus.RETIRED:
                action = AuditAction.PLACE_RETIRED
                await self._check_not_last(city.id)
            else:
                action = AuditAction.PLACE_RESTORED
        await self._save(city, action, place.id, changes)
        place = await self.db.get(Place, place_id, populate_existing=True)
        return to_place_admin(place), place_etag(place)

    async def _check_not_last(self, city_id: str) -> None:
        """A city keeps at least one listed place (an empty city has nothing to offer, or to pack)."""
        await self.db.flush()
        remaining = await self.db.scalar(
            select(Place.id).where(Place.city_id == city_id, Place.status == CatalogStatus.ACTIVE).limit(1)
        )
        if remaining is None:
            raise LastPlaceError("This is the city's last listed place: add another one before retiring it.")

