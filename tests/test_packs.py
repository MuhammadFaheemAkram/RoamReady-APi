"""
Offline city packs (Phase 6): the bytes, the builder, the manifest and the
file download.

The central promises, each tested:
  - SAME DATA, SAME BYTES: building twice gives the same file name and the
    same gzip bytes (so a rebuild never makes phones download again);
  - a pack IS the API: its city and places are exactly what /cities/{id}
    and /cities/{id}/places return;
  - "rebuilt only when the city really changed";
  - the manifest's sha256 matches the downloaded file after gunzip;
  - pack files are immutable (cached for a year), the manifest briefly.
"""

import asyncio
import gzip
import json
import os
import time
from datetime import timedelta

from sqlalchemy import func, select

from app.core import clock
from app.domain.content import Content
from app.domain.packs import PACK_FORMAT, canonical_json, compress, pack_file_name, sha256_hex
from app.models import CityPack
from app.services import pack_builder
from app.services.pack_builder import build_all_packs, build_city_pack, collect_old_packs
from tests.conftest import API, TestSessionLocal, import_catalog, real_content


async def build(city_id: str):
    async with TestSessionLocal() as session:
        return await build_city_pack(session, city_id)


async def build_all():
    async with TestSessionLocal() as session:
        return await build_all_packs(session)


async def pack_rows(city_id: str) -> list[CityPack]:
    async with TestSessionLocal() as session:
        statement = select(CityPack).where(CityPack.city_id == city_id).order_by(CityPack.built_at)
        return list((await session.scalars(statement)).all())


def content_with_lisbon_description(text: str) -> Content:
    """The real content, with Lisbon's description changed (a new content version on import)."""
    cities = []
    for city in real_content().cities:
        if city.id == "lisbon":
            city = city.model_copy(update={"description": text})
        cities.append(city)
    return Content(cities=cities)


# ------------------------------------------------------------------ the bytes


def test_canonical_json_ignores_key_order():
    assert canonical_json({"b": 1, "a": "é"}) == canonical_json({"a": "é", "b": 1})
    assert canonical_json({"a": "é"}) == '{"a":"é"}'.encode()  # UTF-8 as is, no spaces


def test_compression_is_reproducible():
    data = canonical_json({"places": ["x" * 500]})
    first = compress(data)
    time.sleep(1.1)  # a normal gzip would now store a different time in its header
    assert compress(data) == first
    assert gzip.decompress(first) == data
    assert first[4:8] == b"\x00\x00\x00\x00"  # the header's MTIME field is zero


def test_file_name():
    sha = sha256_hex(b"hello")
    assert pack_file_name("cape-town", sha) == f"cape-town.{sha[:16]}.json.gz"


# ------------------------------------------------------------------ the builder


async def test_a_pack_is_exactly_what_the_api_returns(client, imported, pack_dir):
    result = await build("lisbon")
    assert result.built
    path = pack_dir / result.file_name
    raw = gzip.decompress(path.read_bytes())
    pack = json.loads(raw)

    assert pack["format"] == PACK_FORMAT
    assert pack["city"] == (await client.get(f"{API}/cities/lisbon")).json()
    assert pack["places"] == (await client.get(f"{API}/cities/lisbon/places")).json()
    # The name and the row carry the hash of the uncompressed JSON.
    rows = await pack_rows("lisbon")
    assert rows[0].sha256 == sha256_hex(raw)
    assert result.file_name == pack_file_name("lisbon", rows[0].sha256)
    assert rows[0].raw_bytes == len(raw)
    assert rows[0].gzip_bytes == path.stat().st_size < len(raw)


async def test_unchanged_city_is_not_rebuilt(imported, pack_dir):
    first = await build("lisbon")
    again = await build("lisbon")
    assert not again.built
    assert again.file_name == first.file_name
    assert len(await pack_rows("lisbon")) == 1


async def test_a_lost_file_is_built_again(imported, pack_dir):
    first = await build("lisbon")
    (pack_dir / first.file_name).unlink()
    again = await build("lisbon")
    assert again.built
    assert (pack_dir / first.file_name).exists()  # same content, same name
    assert len(await pack_rows("lisbon")) == 1  # ON CONFLICT DO NOTHING


async def test_a_content_change_makes_a_new_pack_and_keeps_the_old_file(imported, pack_dir):
    first = await build("lisbon")
    await import_catalog(content_with_lisbon_description("Hills, trams, tiles and a lot of custard tarts."))
    second = await build("lisbon")
    assert second.built and second.version == first.version + 1
    assert second.file_name != first.file_name
    assert (pack_dir / first.file_name).exists()  # phones mid-download can still finish
    # Kyoto didn't change: nothing to build.
    builds = {item.city_id: item.built for item in await build_all()}
    assert builds["lisbon"] is False
    assert builds["kyoto"] is True  # its FIRST build


async def test_build_all_skips_retired_cities(imported, pack_dir):
    cities = [city for city in real_content().cities if city.id != "rome"]
    await import_catalog(Content(cities=cities))
    builds = {item.city_id for item in await build_all()}
    assert "rome" not in builds
    assert not (await build("rome")).built


async def test_two_builders_at_once_agree(imported, pack_dir):
    """No lock: both write the same bytes under the same name, and one row survives."""
    results = await asyncio.gather(build("paris"), build("paris"))
    names = {result.file_name for result in results}
    assert len(names) == 1
    assert len(await pack_rows("paris")) == 1
    gzip.decompress((pack_dir / names.pop()).read_bytes())  # a whole, valid file
    assert [path.name for path in pack_dir.iterdir() if path.name.startswith(".tmp-")] == []


async def test_a_new_pack_format_rebuilds_at_the_same_version(imported, pack_dir, monkeypatch):
    first = await build("lisbon")
    monkeypatch.setattr(pack_builder, "PACK_FORMAT", PACK_FORMAT + 1)
    second = await build("lisbon")
    assert second.built and second.version == first.version
    assert second.file_name != first.file_name


async def test_old_packs_are_collected_after_the_grace_period(imported, pack_dir, frozen_clock):
    first = await build("lisbon")
    await import_catalog(content_with_lisbon_description("Hills, trams, tiles and a lot of custard tarts."))
    second = await build("lisbon")
    stray = pack_dir / "lisbon.0123456789abcdef.json.gz"
    stray.write_bytes(b"nobody points at me")

    # Within pack_keep_days: everything stays (the stray file is too young as well).
    async with TestSessionLocal() as session:
        assert await collect_old_packs(session) == []

    # 8 days later: the replaced pack goes, the newest stays however old it is.
    frozen_clock.instant = clock.utc_now() + timedelta(days=8)
    old_time = time.time() - 2 * 3600
    os.utime(stray, (old_time, old_time))
    async with TestSessionLocal() as session:
        removed = await collect_old_packs(session)
    assert sorted(removed) == sorted([first.file_name, stray.name])
    assert (pack_dir / second.file_name).exists()
    assert [row.file_name for row in await pack_rows("lisbon")] == [second.file_name]


# ------------------------------------------------------------------ the manifest


async def test_manifest_lists_the_newest_pack_of_each_city(client, imported, pack_dir):
    await build_all()
    response = await client.get(f"{API}/packs/manifest")
    assert response.status_code == 200
    manifest = response.json()
    assert manifest["format"] == PACK_FORMAT
    assert [entry["cityId"] for entry in manifest["packs"]] == sorted(city.id for city in real_content().cities)
    lisbon = manifest["packs"][[entry["cityId"] for entry in manifest["packs"]].index("lisbon")]
    assert lisbon["url"].startswith("/static/packs/lisbon.")
    assert lisbon["placeCount"] == 3
    assert response.headers["cache-control"] == "public, max-age=60"

    # The download, checked the way an app checks it.
    download = await client.get(lisbon["url"])
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/gzip"
    assert download.headers["cache-control"] == "public, max-age=31536000, immutable"
    raw = gzip.decompress(download.content)
    assert sha256_hex(raw) == lisbon["sha256"]
    assert len(raw) == lisbon["bytes"] and len(download.content) == lisbon["gzipBytes"]


async def test_manifest_etag_and_304(client, imported, pack_dir):
    await build_all()
    first = await client.get(f"{API}/packs/manifest")
    etag = first.headers["etag"]
    again = await client.get(f"{API}/packs/manifest", headers={"If-None-Match": etag})
    assert again.status_code == 304
    assert again.content == b""
    assert again.headers["etag"] == etag

    # A city changes and is rebuilt: a new ETag, a new URL for that city only.
    await import_catalog(content_with_lisbon_description("Hills, trams, tiles and a lot of custard tarts."))
    await build("lisbon")
    changed = await client.get(f"{API}/packs/manifest", headers={"If-None-Match": etag})
    assert changed.status_code == 200
    assert changed.headers["etag"] != etag
    before = {entry["cityId"]: entry["sha256"] for entry in first.json()["packs"]}
    after = {entry["cityId"]: entry["sha256"] for entry in changed.json()["packs"]}
    differing = [city_id for city_id in after if after[city_id] != before[city_id]]
    assert differing == ["lisbon"]


async def test_a_retired_city_leaves_the_manifest(client, imported, pack_dir):
    await build_all()
    await import_catalog(Content(cities=[city for city in real_content().cities if city.id != "rome"]))
    ids = [entry["cityId"] for entry in (await client.get(f"{API}/packs/manifest")).json()["packs"]]
    assert "rome" not in ids
    assert (await client.get(f"{API}/packs/rome")).status_code == 404


async def test_city_pack_redirect(client, imported, pack_dir):
    response = await client.get(f"{API}/packs/lisbon")
    assert response.status_code == 503  # not built yet
    assert response.json()["code"] == "PACK_NOT_READY"
    assert response.headers["retry-after"] == "60"

    built = await build("lisbon")
    response = await client.get(f"{API}/packs/lisbon")
    assert response.status_code == 302
    assert response.headers["location"] == f"/static/packs/{built.file_name}"
    assert (await client.get(f"{API}/packs/atlantis")).status_code == 404


async def test_only_pack_names_can_be_downloaded(client, imported, pack_dir):
    await build("lisbon")
    (pack_dir.parent / "secret.json.gz").write_bytes(b"not a pack")
    for bad in ["..%2Fsecret.json.gz", "secret.json.gz", "lisbon.ZZZZ.json.gz", "lisbon.0123456789abcdef.json"]:
        response = await client.get(f"/static/packs/{bad}")
        assert response.status_code in (404, 422), bad
    missing = await client.get("/static/packs/lisbon.0123456789abcdef.json.gz")
    assert missing.status_code == 404


async def test_the_packs_are_far_smaller_than_the_json(imported, pack_dir):
    await build_all()
    async with TestSessionLocal() as session:
        raw, packed = (await session.execute(select(func.sum(CityPack.raw_bytes), func.sum(CityPack.gzip_bytes)))).one()
    assert packed < raw * 0.6


async def test_an_old_worker_cant_put_an_old_format_in_the_manifest(client, imported, pack_dir, monkeypatch, frozen_clock):
    """
    A deploy: the new code builds format N; a worker still on the old code
    builds format N-1 a moment LATER (newer by built_at). The manifest must
    keep pointing at format N. (Found in the Phase 7 live check.)
    """
    current = await build("lisbon")
    frozen_clock.instant = clock.utc_now() + timedelta(seconds=1)
    monkeypatch.setattr(pack_builder, "PACK_FORMAT", PACK_FORMAT - 1)  # the old worker's code
    old = await build("lisbon")
    monkeypatch.setattr(pack_builder, "PACK_FORMAT", PACK_FORMAT)  # back to this server's code
    assert old.built and old.file_name != current.file_name
    lisbon = [entry for entry in (await client.get(f"{API}/packs/manifest")).json()["packs"] if entry["cityId"] == "lisbon"]
    assert lisbon[0]["url"].endswith(current.file_name)
    assert (await client.get(f"{API}/packs/lisbon")).headers["location"].endswith(current.file_name)
