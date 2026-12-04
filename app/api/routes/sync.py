"""
Offline sync (Phase 3), the two calls an app makes:

    POST /me/sync/push    what I did offline (operations, applied in order)
    GET  /me/sync/pull    what changed on the server since my cursor

THE APP'S LOOP (both platforms, 7A):
    1. every user action is written to the local database AND queued as an
       operation with a fresh opId (the screen updates at once, offline too);
    2. when online: push the queue (up to 100 at a time). APPLIED and
       REJECTED both leave the queue (a rejected one is shown in the Sync
       Center); a network error leaves it in place to retry, same opIds;
    3. then pull until hasMore is false, applying each change (upsert or
       delete), and store the new cursor.
Push BEFORE pull: the pull then already contains this phone's own changes
as the server saw them (including a rebalanced order).
"""

from typing import Annotated

from fastapi import APIRouter, Query

from app.api.deps import SyncPullServiceDep, SyncPushServiceDep
from app.schemas.sync import PullResponse, PushRequest, PushResponse

router = APIRouter(prefix="/me/sync", tags=["Sync"])


@router.post("/push", response_model=PushResponse)
async def push(body: PushRequest, service: SyncPushServiceDep):
    """
    Each operation is **APPLIED** or **REJECTED** (with a `reason`), on its own:
    a rejected one doesn't undo the others. Safe to retry: an `opId` the server
    has seen gets its stored result again, and nothing is applied twice.

    Reasons: `PLACE_NOT_FOUND`, `CITY_NOT_FOUND`, `TRIP_NOT_FOUND`, `STOP_NOT_FOUND`,
    `TRIP_ID_TAKEN`, `STOP_ID_TAKEN`, `PLACE_IN_OTHER_CITY`, `DUPLICATE_PLACE`,
    `TRIP_FULL`, `TOO_MANY_TRIPS`, `TOO_MANY_SAVED_PLACES`, `OP_ID_REUSED`, `CONFLICT`,
    and (Phase 4, shared trips) `INSUFFICIENT_ROLE`: a viewer editing, or an editor deleting the trip;
    (Phase 5, planning) `TRIP_TOO_LONG`, `TRIP_HAS_NO_DATES`, `DAY_OUT_OF_RANGE`.

    **422** a malformed operation (unknown `type`, a missing field, an invalid
    `sortKey`, one trip date without the other, an end before the start, more
    than 100 operations): nothing is applied.
    """
    return await service.push(body.operations)


@router.get("/pull", response_model=PullResponse, responses={409: {"description": "SYNC_RESET_REQUIRED"}})
async def pull(
    service: SyncPullServiceDep,
    cursor: Annotated[str | None, Query(max_length=60, description="The cursor from your last pull. Omit it the first time.")] = None,
    limit: Annotated[int, Query(ge=1, le=500, description="At most this many changes.")] = 200,
):
    """
    Changes since `cursor`, oldest first: each is a full `record` to upsert,
    or `deleted: true`. When `hasMore` is true, pull again at once with the new cursor.

    **409 SYNC_RESET_REQUIRED**: drop the local sync state and pull from the start.
    """
    return await service.pull(cursor, limit)
