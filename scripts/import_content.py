"""
Import the content files (content/cities/*.yaml) into the database.

    python -m scripts.import_content           check + import (only what changed), then build packs
    python -m scripts.import_content --check   only check the files (no database)
    python -m scripts.import_content --force   also overwrite cities an editor changed (Phase 6)

Safe to run any number of times: unchanged cities are not touched and keep
their version (see app/services/catalog_import.py). Run it after every
deploy, or after editing a content file.

Phase 6: after the import, every active city's offline pack is built if
it's missing (app/services/pack_builder.py), so a deploy serves packs at
once, worker or not.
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


async def run_import(force: bool) -> None:
    from app.core.database import SessionLocal, engine
    from app.services.catalog_import import import_content
    from app.services.pack_builder import build_all_packs

    content = load_content(CONTENT_DIR)
    async with SessionLocal() as session:
        result = await import_content(session, content, force=force)
        builds = await build_all_packs(session)
    await engine.dispose()

    if result.skipped_cities:
        print(f"Skipped (changed by an editor; --force overwrites): {describe(result.skipped_cities)}")
    if result.released_cities:
        print(f"Back under the files' control (they match the editor's version): {describe(result.released_cities)}")
    if not result.changed:
        print(f"No changes: catalog version {result.catalog_version} is current.")
    else:
        print(f"Catalog version {result.catalog_version}:")
        print(f"  added cities:   {describe(result.added_cities)}")
        print(f"  updated cities: {describe(result.updated_cities)}")
        print(f"  retired cities: {describe(result.retired_cities)}")
        print(f"  retired places: {describe(result.retired_places)}")
    built = [f"{build.city_id} v{build.version}" for build in builds if build.built]
    print(f"Packs built: {describe(built)}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="only validate the files")
    parser.add_argument("--force", action="store_true", help="overwrite cities changed through the admin API")
    arguments = parser.parse_args()

    try:
        if arguments.check:
            content = load_content(CONTENT_DIR)
            print(f"Content OK: {content.counts()}")
            return
        asyncio.run(run_import(arguments.force))
    except ContentError as error:
        print(error, file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
