"""
Demo data for trying the API and the apps.

    python -m scripts.seed_demo_data

  1. imports the catalog (the same as scripts.import_content; a no-op if current)
  2. creates the demo traveller, if missing:
       demo@roamready.app  "Demo Traveller"  time zone Asia/Karachi, km
       password: DEMO_USER_PASSWORD from .env

  3. (Phase 3) gives them 4 saved places and a trip, "Lisbon weekend":
     Belém Tower (visited), Time Out Market, Gulbenkian Museum
     (Phase 5) on 12-13 May 2027: Belém and Time Out Market on day 1,
     the Gulbenkian on day 2, and a note on the Gulbenkian
  4. (Phase 4) a second traveller, friend@roamready.app "Demo Friend" (the
     same password), joins "Lisbon weekend" as an EDITOR, through a real
     invite: log in as each on two phones to try shared trips
  5. (Phase 6) builds the offline packs, and creates an EDITOR account,
     editor@roamready.app "Demo Editor" (the same password), for trying
     the admin catalog in /docs
  6. (Phase 7) creates an ADMIN account, admin@roamready.app "Demo Admin"
     (the same password): only an admin can start an OpenStreetMap import

Step 3 goes through the SAME sync push the apps use, with FIXED ids
(uuid5 of a name): running the script again replays the same opIds, so
nothing is created twice, and every row has its change_log entries, so a
phone's first pull receives it all.
"""

import asyncio
import sys
import uuid

from sqlalchemy import select

from app.core.config import PROJECT_ROOT, settings
from app.core.database import SessionLocal, engine
from app.core.security import hash_password
from app.domain.content import load_content
from app.models import User, UserRole, UserSettings
from app.schemas.sharing import InviteCreate
from app.schemas.sync import PushRequest
from app.services.catalog_import import import_content
from app.services.pack_builder import build_all_packs
from app.services.sharing_service import SharingService
from app.services.sync_push import SyncPushService
from app.services.trip_access import live_membership

DEMO_EMAIL = "demo@roamready.app"
DEMO_NAME = "Demo Traveller"
DEMO_TIME_ZONE = "Asia/Karachi"
FRIEND_EMAIL = "friend@roamready.app"
FRIEND_NAME = "Demo Friend"
EDITOR_EMAIL = "editor@roamready.app"
EDITOR_NAME = "Demo Editor"
ADMIN_EMAIL = "admin@roamready.app"  # Phase 7: only an ADMIN starts OpenStreetMap imports
ADMIN_NAME = "Demo Admin"

# A namespace for the demo's stable ids: uuid5(namespace, "trip") is the same UUID on every run.
DEMO_NAMESPACE = uuid.UUID("6b5c7e0a-3f8e-4d6b-9a51-2f0c4b7d1e90")


def demo_id(name: str) -> str:
    return str(uuid.uuid5(DEMO_NAMESPACE, name))


def demo_operations() -> list[dict]:
    trip = demo_id("trip:lisbon-weekend")
    operations = []
    for place_id in ("belem-tower", "time-out-market", "gulbenkian", "paris-eiffel"):
        operations.append({"opId": demo_id(f"save:{place_id}"), "type": "SAVE_PLACE", "placeId": place_id})
    operations.append(
        {"opId": demo_id("create-trip"), "type": "CREATE_TRIP", "tripId": trip, "cityId": "lisbon", "title": "Lisbon weekend"}
    )
    stops = [("belem-tower", "V"), ("time-out-market", "W"), ("gulbenkian", "X")]
    for place_id, sort_key in stops:
        operations.append(
            {
                "opId": demo_id(f"add:{place_id}"),
                "type": "ADD_STOP",
                "stopId": demo_id(f"stop:{place_id}"),
                "tripId": trip,
                "placeId": place_id,
                "sortKey": sort_key,
            }
        )
    operations.append(
        {"opId": demo_id("visited:belem"), "type": "SET_STOP_VISITED", "stopId": demo_id("stop:belem-tower"), "visited": True}
    )
    # Phase 5. FIXED dates, not "next month": a replayed opId must carry the
    # same payload, or the push answers OP_ID_REUSED.
    operations.append(
        {"opId": demo_id("dates"), "type": "SET_TRIP_DATES", "tripId": trip, "startDate": "2027-05-12", "endDate": "2027-05-13"}
    )
    for place_id, day in (("belem-tower", 1), ("time-out-market", 1), ("gulbenkian", 2)):
        operations.append(
            {"opId": demo_id(f"day:{place_id}"), "type": "SET_STOP_DAY", "stopId": demo_id(f"stop:{place_id}"), "dayIndex": day}
        )
    operations.append(
        {
            "opId": demo_id("note:gulbenkian"),
            "type": "SET_STOP_NOTE",
            "stopId": demo_id("stop:gulbenkian"),
            "note": "Closed on Tuesdays",
        }
    )
    return operations


async def seed() -> None:
    if not settings.demo_user_password:
        print("Set DEMO_USER_PASSWORD in .env first.", file=sys.stderr)
        sys.exit(1)

    content = load_content(PROJECT_ROOT / "content")
    async with SessionLocal() as session:
        result = await import_content(session, content)
        state = "imported" if result.changed else "already current"
        print(f"Catalog: version {result.catalog_version} ({state})")
        builds = await build_all_packs(session)
        built = [build.city_id for build in builds if build.built]
        print(f"Packs built: {', '.join(built) or 'none (all current)'}")

    await create_traveller(DEMO_EMAIL, DEMO_NAME)
    await create_traveller(FRIEND_EMAIL, FRIEND_NAME)
    await create_traveller(EDITOR_EMAIL, EDITOR_NAME, UserRole.EDITOR)
    await create_traveller(ADMIN_EMAIL, ADMIN_NAME, UserRole.ADMIN)

    async with SessionLocal() as session:
        user = (await session.scalars(select(User).where(User.email == DEMO_EMAIL))).one()
        request = PushRequest.model_validate({"operations": demo_operations()})
        response = await SyncPushService(session, user).push(request.operations)
        applied = 0
        for result in response.results:
            if result.status == "APPLIED":
                applied = applied + 1
            else:
                print(f"  not applied: {result.reason} {result.message}", file=sys.stderr)
        print(f"Demo data: {applied}/{len(response.results)} operations applied (a re-run replays them: no duplicates).")

    # Phase 4: the friend joins the trip, the way a phone would (invite -> accept).
    trip_id = uuid.UUID(demo_id("trip:lisbon-weekend"))
    async with SessionLocal() as session:
        owner = (await session.scalars(select(User).where(User.email == DEMO_EMAIL))).one()
        friend = (await session.scalars(select(User).where(User.email == FRIEND_EMAIL))).one()
        if await live_membership(session, trip_id, friend.id) is not None:
            print(f"{FRIEND_EMAIL} is already in the Lisbon trip.")
        else:
            created = await SharingService(session, owner).create_invite(trip_id, InviteCreate(role="EDITOR", max_uses=1))
            await SharingService(session, friend).accept(created.token)
            print(f"{FRIEND_EMAIL} joined the Lisbon trip as an editor.")
    await engine.dispose()


async def create_traveller(email: str, name: str, role: UserRole = UserRole.TRAVELLER) -> None:
    async with SessionLocal() as session:
        existing = (await session.scalars(select(User).where(User.email == email))).first()
        if existing is not None:
            print(f"{email} already exists.")
            return
        user = User(email=email, name=name, role=role, hashed_password=await hash_password(settings.demo_user_password))
        session.add(user)
        await session.flush()
        session.add(UserSettings(user_id=user.id, time_zone=DEMO_TIME_ZONE))
        await session.commit()
        print(f"Created {email} (password: DEMO_USER_PASSWORD from .env).")


if __name__ == "__main__":
    asyncio.run(seed())
