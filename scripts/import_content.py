"""
Import the content files (content/cities/*.yaml) into the database.

    python -m scripts.import_content           check + import (only what changed)
    python -m scripts.import_content --check   only check the files (no database)

Safe to run any number of times: unchanged cities are not touched and keep
their version (see app/services/catalog_import.py). Run it after every
deploy, or after editing a content file.
"""

import argparse
import asyncio
import sys

from app.core.config import PROJECT_ROOT
from app.domain.content import ContentError, load_content

CONTENT_DIR = PROJECT_ROOT / "content"


def describe(names: list[str]) -> str:
    if not names:
        return "none"
    return ", ".join(names)


async def run_import() -> None:
    from app.core.database import SessionLocal, engine
    from app.services.catalog_import import import_content

    content = load_content(CONTENT_DIR)
    async with SessionLocal() as session:
        result = await import_content(session, content)
    await engine.dispose()

    if not result.changed:
        print(f"No changes: catalog version {result.catalog_version} is current.")
        return
    print(f"Catalog version {result.catalog_version}:")
    print(f"  added cities:   {describe(result.added_cities)}")
    print(f"  updated cities: {describe(result.updated_cities)}")
    print(f"  retired cities: {describe(result.retired_cities)}")
    print(f"  retired places: {describe(result.retired_places)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="only validate the files")
    arguments = parser.parse_args()

    try:
        if arguments.check:
            content = load_content(CONTENT_DIR)
            print(f"Content OK: {content.counts()}")
            return
        asyncio.run(run_import())
    except ContentError as error:
        print(error, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
