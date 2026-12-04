"""
THE MODERATION QUEUE (Phase 7): an editor decides what each OpenStreetMap
candidate becomes. Reads of import runs live here too.

    approve   a NEW catalog place, source OSM, linked to the element (osm_ref).
              The editor writes what OSM doesn't have: description, photo, rating.
    reject    "not for us" (closed, not a sight, wrong city). Next week's
              import sees it again and leaves it rejected.
    merge     "we already have this one": the existing place gets the link
              (osm_ref). Its data stays ours; later imports recognise it.

APPROVE AND MERGE ARE CATALOG EDITS, so they go through the SAME path as an
editor's own change (app/services/catalog_admin.py): the catalog lock, the
content files' rules (50 km from the centre, inside the bounds, not on top
of another place), a new version, an audit row, a pack rebuild. The
candidate is marked in the SAME transaction (before_commit), so there is
never a new place whose candidate still looks open, or the other way round.

ONE DECISION PER CANDIDATE. Each review locks the candidate row
(SELECT ... FOR UPDATE) and checks it is still open: two editors clicking
"approve" at once give one place and one 409 CANDIDATE_ALREADY_REVIEWED.
Lock order is always catalog lock -> candidate -> city -> place, the same
for every writer, so two reviews can't deadlock.
"""

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.exceptions import BusinessRuleError, ConflictError, NotFoundError
from app.domain.osm import suggest_place_id
from app.models import CandidateStatus, ImportRun, Place, PlaceCandidate, User
from app.models.enums import AuditAction
from app.schemas.admin import AuditActor, PlaceCreate
from app.schemas.ingestion import (
    CandidateApproval,
    CandidateMatch,
    CandidateMerge,
    CandidateOut,
    CandidatePage,
    CandidateRejection,
    ImportRunOut,
    ReviewResult,
)
from app.services.catalog_admin import (
    FORMER_EDITOR,
    PLACE_FIELDS,
    CatalogAdminService,
    ContentRulesError,
    diff,
    fields_of,
    to_place_admin,
)
from app.services.ingestion import OPEN_STATUSES

OSM_URL = "https://www.openstreetmap.org/"


class CandidateReviewedError(ConflictError):
    code = "CANDIDATE_ALREADY_REVIEWED"


class CandidateIsDuplicateError(ConflictError):
    code = "CANDIDATE_IS_DUPLICATE"


class PlaceAlreadyLinkedError(ConflictError):
    code = "PLACE_ALREADY_LINKED"


class MergeTargetMissingError(BusinessRuleError):
    code = "MERGE_TARGET_REQUIRED"


# ------------------------------------------------------------------ records


def _actor(user_id, names: dict) -> AuditActor | None:
    if user_id is None:
        return None
    return AuditActor(id=str(user_id), name=names.get(user_id) or FORMER_EDITOR)


async def _names(db: AsyncSession, user_ids: set) -> dict:
    user_ids.discard(None)
    if not user_ids:
        return {}
    rows = await db.execute(select(User.id, User.name).where(User.id.in_(user_ids)))
    names = {}
    for user_id, name in rows.all():
        names[user_id] = name
    return names


def to_run_out(run: ImportRun, names: dict) -> ImportRunOut:
    return ImportRunOut(
        id=run.id,
        city_id=run.city_id,
        status=run.status,
        requested_by=_actor(run.requested_by, names),
        attempts=run.attempts,
        created_at=run.created_at,
        started_at=run.started_at,
        finished_at=run.finished_at,
        stats=run.stats or {},
        error=run.error,
    )


def to_candidate_out(candidate: PlaceCandidate, places: dict, names: dict) -> CandidateOut:
    match = None
    if candidate.matched_place_id is not None:
        place = places.get(candidate.matched_place_id)
        distance = None
        if candidate.distance_m is not None:
            distance = round(candidate.distance_m)
        match = CandidateMatch(
            place_id=candidate.matched_place_id,
            name=place.name if place else None,
            status=place.status if place else None,
            similarity=round(candidate.similarity, 2) if candidate.similarity is not None else None,
            distance_m=distance,
        )
    return CandidateOut(
        id=candidate.id,
        osm_ref=candidate.osm_ref,
        osm_url=OSM_URL + candidate.osm_ref,
        city_id=candidate.city_id,
        run_id=candidate.run_id,
        name=candidate.name,
        category=candidate.category,
        latitude=candidate.latitude,
        longitude=candidate.longitude,
        tags=candidate.tags or {},
        status=candidate.status,
        match=match,
        reviewed_by=_actor(candidate.reviewed_by, names),
        reviewed_at=candidate.reviewed_at,
        note=candidate.review_note,
        created_at=candidate.created_at,
        updated_at=candidate.updated_at,
    )


class ModerationService:
    def __init__(self, db: AsyncSession, user: User):
        self.db = db
        self.user = user
        self.admin = CatalogAdminService(db, user)

    # ------------------------------------------------------------------ reads

    async def list_runs(self, city_id: str | None, limit: int) -> list[ImportRunOut]:
        statement = select(ImportRun).order_by(ImportRun.id.desc()).limit(limit)
        if city_id is not None:
            statement = statement.where(ImportRun.city_id == city_id)
        runs = (await self.db.scalars(statement)).all()
        names = await _names(self.db, {run.requested_by for run in runs})
        return [to_run_out(run, names) for run in runs]

    async def get_run(self, run_id: int) -> ImportRunOut:
        run = await self.db.get(ImportRun, run_id)
        if run is None:
            raise NotFoundError(f"No import run {run_id}.")
        names = await _names(self.db, {run.requested_by})
        return to_run_out(run, names)

    async def _records(self, candidates: list[PlaceCandidate]) -> list[CandidateOut]:
        """Candidates with their matched places and reviewers: two queries for the whole page, not two per row."""
        place_ids = {candidate.matched_place_id for candidate in candidates if candidate.matched_place_id}
        places = {}
        if place_ids:
            for place in (await self.db.scalars(select(Place).where(Place.id.in_(place_ids)))).all():
                places[place.id] = place
        names = await _names(self.db, {candidate.reviewed_by for candidate in candidates})
        return [to_candidate_out(candidate, places, names) for candidate in candidates]

    async def list_candidates(
        self, city_id: str | None, status: CandidateStatus | None, before: int | None, limit: int
    ) -> CandidatePage:
        statement = select(PlaceCandidate).order_by(PlaceCandidate.id.desc()).limit(limit + 1)
        if city_id is not None:
            statement = statement.where(PlaceCandidate.city_id == city_id)
        if status is not None:
            statement = statement.where(PlaceCandidate.status == status)
        if before is not None:
            statement = statement.where(PlaceCandidate.id < before)
        rows = list((await self.db.scalars(statement)).all())
        items = await self._records(rows[:limit])
        next_before = items[-1].id if len(rows) > limit else None
        return CandidatePage(items=items, next_before=next_before)

    async def get_candidate(self, candidate_id: int) -> CandidateOut:
        candidate = await self.db.get(PlaceCandidate, candidate_id)
        if candidate is None:
            raise NotFoundError(f"No candidate {candidate_id}.")
        return (await self._records([candidate]))[0]

    # ------------------------------------------------------------------ decisions

    async def _open_candidate(self, candidate_id: int) -> PlaceCandidate:
        candidate = await self.db.get(PlaceCandidate, candidate_id, with_for_update=True, populate_existing=True)
        if candidate is None:
            raise NotFoundError(f"No candidate {candidate_id}.")
        if candidate.status not in OPEN_STATUSES:
            raise CandidateReviewedError(f"This candidate was already {candidate.status.value.lower()}.")
        return candidate

    def _decide(self, candidate: PlaceCandidate, status: CandidateStatus, place_id: str | None, note: str | None) -> None:
        candidate.status = status
        candidate.matched_place_id = place_id
        candidate.reviewed_by = self.user.id
        candidate.reviewed_at = clock.utc_now()
        candidate.review_note = note
        if status != CandidateStatus.DUPLICATE:
            candidate.similarity = None
            candidate.distance_m = None

    async def _linked_place(self, osm_ref: str) -> Place | None:
        return await self.db.scalar(select(Place).where(Place.osm_ref == osm_ref))

    async def _result(self, candidate_id: int, place_id: str | None) -> ReviewResult:
        candidate = await self.db.get(PlaceCandidate, candidate_id, populate_existing=True)
        place = None
        if place_id is not None:
            place = to_place_admin(await self.db.get(Place, place_id, populate_existing=True))
        return ReviewResult(candidate=(await self._records([candidate]))[0], place=place)

    async def approve(self, candidate_id: int, body: CandidateApproval) -> ReviewResult:
        await self.admin._lock_catalog()
        candidate = await self._open_candidate(candidate_id)
        if candidate.status == CandidateStatus.DUPLICATE and not body.ignore_duplicate:
            raise CandidateIsDuplicateError(
                f"This looks like {candidate.matched_place_id!r} already in the catalog. "
                "Merge it, or approve with ignoreDuplicate: true if it really is a different place."
            )
        linked = await self._linked_place(candidate.osm_ref)
        if linked is not None:
            raise PlaceAlreadyLinkedError(f"{candidate.osm_ref} is already the place {linked.id!r}.")

        name = body.name or candidate.name
        place_id = body.id
        if place_id is None:
            taken = set((await self.db.scalars(select(Place.id))).all())
            place_id = suggest_place_id(name, candidate.city_id, taken)
        try:
            data = PlaceCreate(
                id=place_id,
                name=name,
                description=body.description,
                category=body.category or candidate.category,
                image_url=body.image_url,
                rating=body.rating,
                latitude=candidate.latitude,
                longitude=candidate.longitude,
            )
        except ValidationError as error:
            errors = [{"field": ".".join(map(str, item["loc"])), "location": "body", "message": item["msg"]} for item in error.errors()]
            raise ContentRulesError("The candidate can't become a place as it is.", errors=errors)

        def mark_approved(place: Place) -> None:
            self._decide(candidate, CandidateStatus.APPROVED, place.id, body.note)

        # The same path as POST /admin/cities/{id}/places: checks, version, audit, pack.
        await self.admin.create_place(candidate.city_id, data, osm_ref=candidate.osm_ref, before_commit=mark_approved)
        return await self._result(candidate_id, place_id)

    async def reject(self, candidate_id: int, body: CandidateRejection) -> ReviewResult:
        # No catalog change: only the candidate row is locked and written.
        candidate = await self._open_candidate(candidate_id)
        self._decide(candidate, CandidateStatus.REJECTED, None, body.note)
        await self.db.commit()
        return await self._result(candidate_id, None)

    async def merge(self, candidate_id: int, body: CandidateMerge) -> ReviewResult:
        await self.admin._lock_catalog()
        candidate = await self._open_candidate(candidate_id)
        place_id = body.place_id or candidate.matched_place_id
        if place_id is None:
            raise MergeTargetMissingError("Say which place this candidate is (placeId): it matched none.")
        city_id = await self.db.scalar(select(Place.city_id).where(Place.id == place_id))
        if city_id is None:
            raise NotFoundError(f"No place {place_id!r}.")
        city = await self.admin._live_city(city_id)
        place = await self.db.get(Place, place_id, with_for_update=True, populate_existing=True)
        if place.osm_ref is not None and place.osm_ref != candidate.osm_ref:
            raise PlaceAlreadyLinkedError(f"{place.name} is already linked to {place.osm_ref}.")
        linked = await self._linked_place(candidate.osm_ref)
        if linked is not None and linked.id != place.id:
            raise PlaceAlreadyLinkedError(f"{candidate.osm_ref} is already the place {linked.id!r}.")

        before = fields_of(place, PLACE_FIELDS)
        place.osm_ref = candidate.osm_ref
        changes = diff(before, fields_of(place, PLACE_FIELDS))
        if not changes:
            # Already linked (say, through the content files): only the candidate changes.
            self._decide(candidate, CandidateStatus.MERGED, place.id, body.note)
            await self.db.commit()
            return await self._result(candidate_id, place_id)

        def mark_merged() -> None:
            self._decide(candidate, CandidateStatus.MERGED, place.id, body.note)

        await self.admin._save(city, AuditAction.PLACE_UPDATED, place.id, changes, mark_merged)
        return await self._result(candidate_id, place_id)
