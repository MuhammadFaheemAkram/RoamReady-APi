"""
Phase 6: the offline-pack MANIFEST, the small file that says which pack of
each city is current.

    GET /packs/manifest
    {"format": 1,
     "packs": [{"cityId": "lisbon", "version": 7, "sha256": "3f9c…", "url": "/static/packs/lisbon.3f9c….json.gz",
                "bytes": 18234, "gzipBytes": 5120, "placeCount": 3, "builtAt": "…"}, …]}

WHAT THE APP DOES WITH IT ("Sync all", or "Download for offline")
  1. GET the manifest, with If-None-Match: usually a 304 (nothing changed);
  2. for each city it keeps offline: is the manifest's sha256 the one it
     already has? Yes: done. No: download `url`, gunzip, check the SHA-256
     of the JSON against the manifest, then replace the city in Room /
     SwiftData in one transaction;
  3. a city that is no longer in the manifest was retired: delete its pack
     (trips keep their snapshots, Phase 3).
"""

from pydantic import Field

from app.schemas.common import CamelModel, UtcDateTime


class PackEntry(CamelModel):
    city_id: str = Field(examples=["lisbon"])
    city_name: str = Field(examples=["Lisbon"])
    version: int = Field(description="The city's content version this pack was built from.")
    sha256: str = Field(description="SHA-256 (hex) of the UNCOMPRESSED JSON: check it after gunzip.")
    url: str = Field(
        examples=["/static/packs/lisbon.3f9c0a1b2c3d4e5f.json.gz"],
        description="Immutable: this URL never changes content. Relative URLs are on this server.",
    )
    bytes: int = Field(description="The JSON's size, uncompressed.")
    gzip_bytes: int = Field(description="The download's size.")
    place_count: int
    built_at: UtcDateTime


class PackManifest(CamelModel):
    format: int = Field(description="The pack JSON layout. An app that knows an older format updates itself first.")
    packs: list[PackEntry] = Field(description="One per active city, by cityId.")
