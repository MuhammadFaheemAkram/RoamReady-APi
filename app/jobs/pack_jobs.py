"""
OFFLINE PACKS, THE WORKER SIDE (Phase 6).

    build_pack(city_id)   enqueued after an editor's change (app/services/catalog_admin.py)
    refresh_packs()       cron, every hour at :05 (and when the worker starts)

refresh_packs is the SAFETY NET: it builds every active city's pack that
is missing (an enqueue that failed because Redis was down, a worker that
was off during an edit, a new PACK_FORMAT after a deploy) and removes
packs replaced more than pack_keep_days ago. Both jobs are idempotent: an
up-to-date city costs one small query (app/services/pack_builder.py).
"""

import logging

from app.services.pack_builder import build_all_packs, build_city_pack, collect_old_packs

logger = logging.getLogger(__name__)


async def build_pack(ctx: dict, city_id: str) -> str:
    async with ctx["sessions"]() as db:
        build = await build_city_pack(db, city_id)
    if build.built:
        return f"{city_id} v{build.version}: {build.gzip_bytes} bytes"
    return f"{city_id}: already current"


async def refresh_packs(ctx: dict) -> str:
    async with ctx["sessions"]() as db:
        builds = await build_all_packs(db)
        removed = await collect_old_packs(db)
    built = [build.city_id for build in builds if build.built]
    if built:
        logger.info("Packs rebuilt by the refresh: %s", built)
    return f"{len(built)} built, {len(removed)} old file(s) removed"
