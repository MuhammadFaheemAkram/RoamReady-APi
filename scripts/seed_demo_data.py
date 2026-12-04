"""
Demo data for trying the API and the apps.

    python -m scripts.seed_demo_data

  1. imports the catalog (the same as scripts.import_content; a no-op if current)
  2. creates the demo traveller, if missing:
       demo@roamready.app  "Demo Traveller"  time zone Asia/Karachi, km
       password: DEMO_USER_PASSWORD from .env

Phase 3 adds the demo traveller's saved places and a Lisbon trip (the apps'
demo state), once those tables exist.
"""

import asyncio
import sys

from sqlalchemy import select

from app.core.config import PROJECT_ROOT, settings
from app.core.database import SessionLocal, engine
from app.core.security import hash_password
from app.domain.content import load_content
from app.models import User, UserSettings
from app.services.catalog_import import import_content

DEMO_EMAIL = "demo@roamready.app"
DEMO_NAME = "Demo Traveller"
DEMO_TIME_ZONE = "Asia/Karachi"


async def seed() -> None:
    if not settings.demo_user_password:
        print("Set DEMO_USER_PASSWORD in .env first.", file=sys.stderr)
        sys.exit(1)

    content = load_content(PROJECT_ROOT / "content")
    async with SessionLocal() as session:
        result = await import_content(session, content)
        state = "imported" if result.changed else "already current"
        print(f"Catalog: version {result.catalog_version} ({state})")

    async with SessionLocal() as session:
        existing = (await session.scalars(select(User).where(User.email == DEMO_EMAIL))).first()
        if existing is not None:
            print(f"{DEMO_EMAIL} already exists.")
        else:
            user = User(email=DEMO_EMAIL, name=DEMO_NAME, hashed_password=await hash_password(settings.demo_user_password))
            session.add(user)
            await session.flush()
            session.add(UserSettings(user_id=user.id, time_zone=DEMO_TIME_ZONE))
            await session.commit()
            print(f"Created {DEMO_EMAIL} (password: DEMO_USER_PASSWORD from .env).")
    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(seed())
