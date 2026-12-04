"""city bounds and name search

Revision ID: 2319f37d5580
Revises: c923c0f466db
Create Date: 2026-12-04 11:31:00

Phase 2:
  - cities get a BOUNDS box (four numbers) and a generated geography polygon
    with a GiST index: "which city am I in?";
  - roam_fold(text): lower case + accents removed, IMMUTABLE so it can be
    indexed (the recipe is explained in app/models/catalog.py);
  - a GIN trigram index on roam_fold(places.name): fuzzy search.

ADDING A NOT NULL COLUMN TO A TABLE THAT ALREADY HAS ROWS (written by hand)
A database that ran Phase 1 already has 8 cities. "ADD COLUMN bounds_south
FLOAT NOT NULL" would fail: what value do the existing rows get? The
standard three steps:
  1. add the columns as NULLABLE;
  2. BACKFILL the existing rows. The real boxes are in the content files,
     which a migration shouldn't read (migrations must work forever, the
     files change), so we fill a PLACEHOLDER: a box of +-0.15 degrees around
     the centre (about 30 km), and we also BLANK the stored content hash
     ('needs-import'). The next `scripts.import_content` then sees every
     city as changed, writes the real box, and gives it version + 1 (phones
     re-download once). Without blanking the hash, a database that went
     down and up again would keep the placeholder forever: its hash would
     still match the files (found while testing this migration);
  3. set NOT NULL, now that no row is NULL.
On a fresh database (or the tests) step 2 updates nothing.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

import app.models.geo
from app.models.catalog import ROAM_FOLD_SQL

# revision identifiers, used by Alembic.
revision: str = '2319f37d5580'
down_revision: Union[str, Sequence[str], None] = 'c923c0f466db'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

BOUNDS_COLUMNS = ("bounds_south", "bounds_west", "bounds_north", "bounds_east")


def upgrade() -> None:
    """Upgrade schema."""
    # Folding accents needs unaccent (a "trusted" extension: no superuser needed).
    op.execute("CREATE EXTENSION IF NOT EXISTS unaccent")

    # 1. nullable
    for column_name in BOUNDS_COLUMNS:
        op.add_column("cities", sa.Column(column_name, sa.Float(), nullable=True))
    # 2. backfill a placeholder (see the docstring)
    op.execute(
        "UPDATE cities SET bounds_south = latitude - 0.15, bounds_north = latitude + 0.15, "
        "bounds_west = longitude - 0.15, bounds_east = longitude + 0.15, "
        "content_hash = 'needs-import'"
    )
    # 3. NOT NULL
    for column_name in BOUNDS_COLUMNS:
        op.alter_column("cities", column_name, nullable=False)

    op.create_check_constraint(
        op.f("ck_cities_bounds_order"), "cities", "bounds_south < bounds_north AND bounds_west < bounds_east"
    )
    op.add_column(
        "cities",
        sa.Column(
            "bounds",
            app.models.geo.Geography("Polygon"),
            sa.Computed(app.models.geo.BOX_FROM_BOUNDS, persisted=True),
            nullable=False,
        ),
    )
    op.create_index("ix_cities_bounds", "cities", ["bounds"], unique=False, postgresql_using="gist")

    op.execute(ROAM_FOLD_SQL)
    op.execute("CREATE INDEX ix_places_name_trgm ON places USING gin (roam_fold(name) gin_trgm_ops)")


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_places_name_trgm", table_name="places")
    op.execute("DROP FUNCTION IF EXISTS roam_fold(text)")
    op.drop_index("ix_cities_bounds", table_name="cities", postgresql_using="gist")
    op.drop_column("cities", "bounds")
    op.drop_constraint(op.f("ck_cities_bounds_order"), "cities", type_="check")
    for column_name in BOUNDS_COLUMNS:
        op.drop_column("cities", column_name)
