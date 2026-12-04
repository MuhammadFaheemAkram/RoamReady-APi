"""
Demo data for trying the API and the apps.

    python -m scripts.seed_demo_data

  1. imports the catalog (the same as scripts.import_content; a no-op if current)
  2. creates the demo traveller, if missing:
       demo@roamready.app  "Demo Traveller"  time zone Asia/Karachi, km
       password: DEMO_USER_PASSWORD from .env

  3. (Phase 3) gives them 4 saved places and a trip, "Lisbon weekend":
     Belém Tower (visited), Time Out Market, Gulbenkian Museum
  4. (Phase 4) a second traveller, friend@roamready.app "Demo Friend" (the
     same password), joins "Lisbon weekend" as an EDITOR, through a real
     invite: log in as each on two phones to try shared trips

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
from app.models import User, UserSettings
from app.schemas.sharing import InviteCreate
from app.schemas.sync import PushRequest
from app.services.catalog_import import import_content
from app.services.sharing_service import SharingService
from app.services.sync_push import SyncPushService
from app.services.trip_access import live_membership

DEMO_EMAIL = "demo@roamready.app"
DEMO_NAME = "Demo Traveller"
DEMO_TIME_ZONE = "Asia/Karachi"
FRIEND_EMAIL = "friend@roamready.app"
FRIEND_NAME = "Demo Friend"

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

    await create_traveller(DEMO_EMAIL, DEMO_NAME)
    await create_traveller(FRIEND_EMAIL, FRIEND_NAME)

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


async def create_traveller(email: str, name: str) -> None:
    async with SessionLocal() as session:
        existing = (await session.scalars(select(User).where(User.email == email))).first()
        if existing is not None:
            print(f"{email} already exists.")
            return
        user = User(email=email, name=name, hashed_password=await hash_password(settings.demo_user_password))
        session.add(user)
        await session.flush()
        session.add(UserSettings(user_id=user.id, time_zone=DEMO_TIME_ZONE))
        await session.commit()
        print(f"Created {email} (password: DEMO_USER_PASSWORD from .env).")


if __name__ == "__main__":
    asyncio.run(seed())
