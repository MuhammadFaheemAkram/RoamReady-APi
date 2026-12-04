"""
MEASURE, DON'T GUESS: what offline city packs save on "Sync all" (Phase 6).

    python -m scripts.measure_packs                         the API on localhost:8010
    python -m scripts.measure_packs --base-url http://localhost:8010

It talks to a RUNNING API over HTTP, exactly like a phone would, and only
READS (no login, nothing written). The packs must be built: the seed and
scripts/import_content.py build them.

THE TWO WAYS TO "SYNC ALL"
  BEFORE (Phases 1-5, and the apps today): download the whole catalog as
  JSON, one request per list:
      GET /cities                        1 request
      GET /cities/{id}/places            1 request per city
  AFTER (Phase 6): read the manifest, then download only the packs whose
  sha256 the phone doesn't have yet:
      GET /packs/manifest                1 request (304 when nothing changed)
      GET /static/packs/<file>           1 request per CHANGED city, gzipped

WHAT IT PRINTS
  1. every pack: raw JSON vs gzip bytes;
  2. three syncs, before vs after, in bytes and requests:
       - the FIRST sync (an empty phone);
       - a REPEAT sync when nothing changed;
       - a repeat sync after ONE city changed (simulated: the phone
         "forgets" one pack, as if its sha256 had moved).
  "Before" is shown twice for repeats: as the apps do it today (everything
  again), and with the ETags Phase 1 already offers (N+1 requests that
  each answer 304).

Bytes are response BODIES (what the radio carries, minus headers and TLS).
The API itself doesn't gzip JSON responses; in production nginx will
(Phase 8). So a second column shows every JSON body (the manifest too)
as if gzipped, to compare like with like. Packs count as they are.
"""

import argparse
import gzip
import hashlib
import sys

import httpx

API = "/api/v1"


def kb(size: int) -> str:
    return f"{size / 1024:,.1f} KB"


def gzipped_size(body: bytes) -> int:
    """What the same body would weigh if the server gzipped it on the fly (nginx's default level 6)."""
    return len(gzip.compress(body, compresslevel=6))


class Counter:
    """Counts requests and body bytes for one sync."""

    def __init__(self, client: httpx.Client):
        self.client = client
        self.requests = 0
        self.bytes = 0
        self.gzip_bytes = 0  # the same bodies, as if the server gzipped its JSON

    def get(self, path: str, headers: dict | None = None) -> httpx.Response:
        response = self.client.get(path, headers=headers or {})
        if response.status_code not in (200, 304):
            sys.exit(f"GET {path} answered {response.status_code}: {response.text[:200]}")
        self.requests += 1
        self.bytes += len(response.content)
        if response.headers.get("content-type") == "application/gzip":
            self.gzip_bytes += len(response.content)  # a pack: already compressed
        elif response.content:
            self.gzip_bytes += gzipped_size(response.content)  # JSON, the manifest included
        return response


# ------------------------------------------------------------------ before: plain JSON


def sync_before(client: httpx.Client, etags: dict | None = None) -> tuple[Counter, dict]:
    """The whole catalog as JSON. With `etags`, every request is conditional (If-None-Match)."""
    counter = Counter(client)
    new_etags = {}

    def conditional(path: str) -> httpx.Response:
        headers = {}
        if etags is not None and path in etags:
            headers["If-None-Match"] = etags[path]
        response = counter.get(path, headers)
        new_etags[path] = response.headers.get("etag", "")
        return response

    cities = conditional(f"{API}/cities")
    # A 304 has no body: the phone still knows the city list from last time.
    city_ids = [city["id"] for city in cities.json()] if cities.status_code == 200 else etags["__city_ids__"]
    for city_id in city_ids:
        conditional(f"{API}/cities/{city_id}/places")
    new_etags["__city_ids__"] = city_ids
    return counter, new_etags


# ------------------------------------------------------------------ after: the manifest and packs


def sync_after(client: httpx.Client, have: dict[str, str], manifest_etag: str | None) -> tuple[Counter, dict, str]:
    """
    `have` is the phone's state: city id -> the sha256 of the pack it holds.
    Downloads only what differs, and checks every download's sha256 like the app does.
    """

    counter = Counter(client)
    headers = {"If-None-Match": manifest_etag} if manifest_etag else {}
    response = counter.get(f"{API}/packs/manifest", headers)
    if response.status_code == 304:
        return counter, have, manifest_etag

    now_have = dict(have)
    for entry in response.json()["packs"]:
        if have.get(entry["cityId"]) == entry["sha256"]:
            continue
        download = counter.get(entry["url"])
        raw = gzip.decompress(download.content)
        if hashlib.sha256(raw).hexdigest() != entry["sha256"]:
            sys.exit(f"{entry['cityId']}: the downloaded pack doesn't match the manifest's sha256")
        now_have[entry["cityId"]] = entry["sha256"]
    return counter, now_have, response.headers["etag"]


# ------------------------------------------------------------------ the report


def row(label: str, counter: Counter) -> str:
    return f"  {label:<44} {counter.requests:>4} req  {kb(counter.bytes):>11}   {kb(counter.gzip_bytes):>11}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Measure offline packs vs plain JSON for Sync all.")
    parser.add_argument("--base-url", default="http://localhost:8010")
    arguments = parser.parse_args()

    with httpx.Client(base_url=arguments.base_url, timeout=30) as client:
        manifest = client.get(f"{API}/packs/manifest")
        if manifest.status_code != 200 or not manifest.json()["packs"]:
            sys.exit("No packs yet: run the seed or `python -m scripts.import_content` first.")
        packs = manifest.json()["packs"]

        print("\n1. THE PACKS (raw JSON vs gzip level 9)\n")
        print(f"  {'city':<14} {'places':>6} {'raw':>11} {'gzip':>11} {'ratio':>7}")
        total_raw = 0
        total_gzip = 0
        for entry in packs:
            total_raw += entry["bytes"]
            total_gzip += entry["gzipBytes"]
            ratio = entry["gzipBytes"] / entry["bytes"]
            print(
                f"  {entry['cityId']:<14} {entry['placeCount']:>6} {kb(entry['bytes']):>11}"
                f" {kb(entry['gzipBytes']):>11} {ratio:>7.0%}"
            )
        print(f"  {'all':<14} {'':>6} {kb(total_raw):>11} {kb(total_gzip):>11} {total_gzip / total_raw:>7.0%}")

        # The three scenarios, each run for real against the API.
        before_first, etags = sync_before(client)
        before_repeat_etags, _ = sync_before(client, etags)

        after_first, have, manifest_etag = sync_after(client, {}, None)
        after_repeat, have, _ = sync_after(client, have, manifest_etag)

        # One city changed: the phone holds an older Lisbon (or the first city).
        changed_city = "lisbon" if "lisbon" in have else next(iter(have))
        stale = dict(have)
        stale[changed_city] = "0" * 64
        # Its manifest ETag is stale too, so the manifest comes back in full.
        after_one_changed, _, _ = sync_after(client, stale, '"manifest-old"')
        # Before: the apps today download everything again, whatever changed.
        # With ETags: /cities and one city's places would answer 200, the rest 304;
        # simulate it by sending a stale ETag for that one city's list.
        stale_etags = dict(etags)
        stale_etags[f"{API}/cities/{changed_city}/places"] = '"old"'
        before_one_changed_etags, _ = sync_before(client, stale_etags)

    print(f"\n2. SYNC ALL ({len(packs)} cities)                    requests      bytes   if gzipped\n")
    print("  First sync (an empty phone)")
    print(row("before: /cities + places per city", before_first))
    print(row("after:  manifest + every pack", after_first))
    print("\n  Repeat sync, nothing changed")
    print(row("before, as the apps do today (all again)", before_first))
    print(row("before, with Phase 1 ETags (all 304)", before_repeat_etags))
    print(row("after:  manifest only (304)", after_repeat))
    print(f"\n  Repeat sync, {changed_city} changed")
    print(row("before, as the apps do today (all again)", before_first))
    print(row("before, with Phase 1 ETags", before_one_changed_etags))
    print(row(f"after:  manifest + {changed_city}'s pack", after_one_changed))
    print()


if __name__ == "__main__":
    main()
