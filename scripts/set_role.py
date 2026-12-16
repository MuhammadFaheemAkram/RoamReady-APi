"""
Give an account a role. The way to make the FIRST admin on a real server:
the API has no endpoint that changes roles, and only the demo seed creates
an admin (with a demo password), so someone with database access has to.

    python -m scripts.set_role you@example.com ADMIN
    python -m scripts.set_role editor@example.com EDITOR
    python -m scripts.set_role someone@example.com TRAVELLER   (take a role away)

The account must exist (register in the app or in /docs first). A role
change takes effect on the next request: the role is read from the
database, not from the access token.
"""

import argparse
import asyncio
import sys

from app.models.enums import UserRole


async def set_role(email: str, role: UserRole) -> int:
    from sqlalchemy import select

    from app.core.database import SessionLocal, engine
    from app.models import User

    try:
        async with SessionLocal() as session:
            user = (await session.scalars(select(User).where(User.email == email.strip().lower()))).first()
            if user is None:
                print(f"No account with the email {email!r}.", file=sys.stderr)
                return 1
            if user.role == role:
                print(f"{user.email} already has the role {role.value}.")
                return 0
            before = user.role.value
            user.role = role
            await session.commit()
            print(f"{user.email}: {before} -> {role.value}")
            return 0
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("email")
    parser.add_argument("role", choices=[role.value for role in UserRole])
    arguments = parser.parse_args()
    sys.exit(asyncio.run(set_role(arguments.email, UserRole(arguments.role))))


if __name__ == "__main__":
    main()
