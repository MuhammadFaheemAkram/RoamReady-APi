"""
Alembic environment, ASYNC template (`alembic init -t async alembic`).

Compare with SpendWise's alembic/env.py: the migration files themselves are
written exactly the same way (op.create_table, op.add_column ...). Only
the way Alembic CONNECTS changes:

    SpendWise:  create_engine(...)        with engine.connect() as connection:
                                              run the migrations
    RoamReady:  create_async_engine(...)  async with engine.connect() as connection:
                                              await connection.run_sync(run the migrations)

WHY run_sync?
Alembic's migration code is plain synchronous Python (op.create_table()
doesn't `await`). `run_sync` hands the async connection to that sync code,
using SQLAlchemy's greenlet bridge. That bridge is the same machinery behind
AsyncSession, and the reason "greenlet" is installed. It's a tool for code
that you can't make async yourself.

Customized parts are marked "CUSTOMIZED".
"""

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

from alembic import context

# CUSTOMIZED: our settings and ALL models (importing app.models registers every table).
from app.core.config import settings
from app.models import Base
from app.models.geo import Geography

# CUSTOMIZED: teach SQLAlchemy's PostgreSQL reflection the name "geography".
# Without it, `alembic check` / --autogenerate can't read the type of the
# location columns back from the database ("Couldn't determine database type").
from sqlalchemy.dialects.postgresql.base import ischema_names  # noqa: E402

ischema_names["geography"] = Geography

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# CUSTOMIZED: the "desired" schema that --autogenerate compares with the real database.
target_metadata = Base.metadata

# CUSTOMIZED: single source of truth for the connection string (.env), not alembic.ini.
DATABASE_URL = settings.database_url


def run_migrations_offline() -> None:
    """`alembic upgrade head --sql`: print the SQL instead of running it (no connection)."""
    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


# CUSTOMIZED: PostGIS brings its OWN table, `spatial_ref_sys` (the list of
# coordinate systems: 4326 = WGS 84, the GPS one). It's a real table in the
# database but not one of our models. Without this filter, --autogenerate
# would see "a table that isn't in the models" and write a DROP TABLE for it.
POSTGIS_TABLES = {"spatial_ref_sys"}


def include_object(obj, name, type_, reflected, compare_to) -> bool:
    if type_ == "table" and name in POSTGIS_TABLES:
        return False
    return True


def do_run_migrations(connection: Connection) -> None:
    """Plain SYNC code: called through connection.run_sync() below."""
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,  # CUSTOMIZED: also detect column TYPE changes
        include_object=include_object,  # CUSTOMIZED: skip PostGIS's own table
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    # NullPool: a one-off command needs no connection pool.
    engine = create_async_engine(DATABASE_URL, poolclass=pool.NullPool)

    async with engine.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await engine.dispose()


def run_migrations_online() -> None:
    """The normal case. asyncio.run() starts an event loop just for this command."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
