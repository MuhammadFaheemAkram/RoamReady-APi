"""
OFFLINE CITY PACKS, THE PURE PART (Phase 6): turning a city's data into
bytes that are the SAME every time the data is the same.

    document (dict) --canonical_json--> bytes --sha256--> the pack's name
                                        bytes --gzip (mtime 0)--> the file

WHY "THE SAME BYTES" MATTERS
The pack's file name contains the SHA-256 of its content. If building
Lisbon twice from unchanged data gave two different byte strings, every
rebuild would make a "new" pack, every phone would download it again, and
a CDN would cache copies forever. So everything that could vary is fixed:
  - JSON: keys sorted, no spaces, UTF-8 as is (not \\u escapes); the
    places in the API's order (best rated first, then name, then id);
  - gzip: its header stores a modification TIME and a file NAME. gzip.compress
    with mtime=0 writes neither, so the compressed bytes are reproducible too;
  - nothing time-dependent in the document: no "builtAt" inside the pack
    (it's in the manifest instead).

The SHA-256 is computed on the JSON, not on the gzip file: the phone checks
it AFTER decompressing ("is this exactly the content the manifest
promised?"), whatever compression level a future build might use.

Kotlin analogy: like a content hash on a build artifact (Gradle's build
cache keys): same inputs, same key, nothing to rebuild or re-download.
"""

import gzip
import hashlib
import json

# The JSON layout of a pack. Bump it when the document's SHAPE changes (a new
# field): every city then gets a new pack, and phones download them again.
#   1  Phase 6
#   2  Phase 7: places have `attribution` (OpenStreetMap credit, or null)
PACK_FORMAT = 2

# Short enough for a readable file name, long enough that two different
# contents never share one (16 hex = 64 bits).
NAME_HASH_LENGTH = 16

# Built names look like "lisbon.3f9c0a1b2c3d4e5f.json.gz". The download route
# only serves names of exactly this shape: no "..", no "/", nothing else on disk.
FILE_NAME_PATTERN = r"^[a-z0-9]+(-[a-z0-9]+)*\.[0-9a-f]{16}\.json\.gz$"


def canonical_json(document: dict) -> bytes:
    return json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compress(data: bytes) -> bytes:
    """
    Level 9: a pack is built once and downloaded many times, so spend the
    CPU at build time. mtime=0: reproducible bytes (see above).
    """
    return gzip.compress(data, compresslevel=9, mtime=0)


def pack_file_name(city_id: str, sha256: str) -> str:
    return f"{city_id}.{sha256[:NAME_HASH_LENGTH]}.json.gz"
