"""
The two tables behind offline sync (Phase 3).

    change_log        "something changed": one row per insert/update of a
                      saved place, trip or stop, written by TRIGGERS
    sync_operations   "I already applied operation X": makes every pushed
                      operation safe to send twice

THE CHANGE LOG AND ITS CURSOR (the interesting part)

A phone pulls "everything that changed since my cursor". The obvious cursor
is the log's own id (a sequence: 1, 2, 3...). It is WRONG, and the reason
is worth knowing:

    transaction A: gets log id 100 ......................... COMMIT (slow)
    transaction B:     gets log id 101 ... COMMIT (fast)
    a phone pulls here: it sees 101 (A isn't committed yet), cursor = 101
    A commits: row 100 appears, BELOW the phone's cursor -> never pulled

Sequence numbers are handed out in START order, but rows become visible in
COMMIT order. Momentum avoided this with a per-user counter row (each write
locks it, so a user's writes are serialized). Here a trip is shared by
several people (Phase 4), so changes don't belong to one user's counter.

THE FIX: each log row also stores the id of the TRANSACTION that wrote it
(`txid`, from pg_current_xact_id()). A pull reads the snapshot's `xmin`:
the oldest transaction that is STILL RUNNING. Every transaction with a
smaller id has finished (committed or rolled back), so its rows are final.
The pull returns only rows with txid < xmin, ordered by (txid, id), and the
cursor is that pair. A transaction still running holds its rows (and the
ones after it) back until it ends; nothing can ever appear behind a cursor.
(app/services/sync_pull.py runs the query; tests/test_sync_pull.py has
the race above, made real with two connections.)

The cost: one very long transaction delays everyone's pull until it ends.
That's latency, never lost data, and our transactions last milliseconds.

SCOPES: a log row belongs to a USER (saved places: only you see them) or
to a TRIP (the trip and its stops: in Phase 4, every member sees them).
Exactly one of the two is set.
"""

import uuid
from datetime import datetime

from sqlalchemy import DDL, BigInteger, CheckConstraint, DateTime, Enum, ForeignKey, Identity, Index, String, event, func, text
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base
from app.models.enums import ChangeEntity, OperationStatus
from app.models.trip import SavedPlace, Trip, TripStop

# The writing transaction's id as a plain BIGINT. xid8 is a 64-bit counter
# that never wraps around, so it fits; BIGINT keeps SQLAlchemy and the
# tuple comparison simple.
CURRENT_TXID_SQL = "(pg_current_xact_id()::text)::bigint"


class ChangeLog(Base):
    __tablename__ = "change_log"
    __table_args__ = (
        CheckConstraint("(user_id IS NULL) <> (trip_id IS NULL)", name="one_scope"),
        # The pull reads one scope at a time, in cursor order.
        Index("ix_change_log_user_id_txid_id", "user_id", "txid", "id"),
        Index("ix_change_log_trip_id_txid_id", "trip_id", "txid", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    txid: Mapped[int] = mapped_column(BigInteger, server_default=text(CURRENT_TXID_SQL))
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    trip_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"))
    entity: Mapped[ChangeEntity] = mapped_column(Enum(ChangeEntity, name="change_entity"))
    # The changed row's key: a place id (saved places) or a UUID (trips, stops).
    entity_key: Mapped[str] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class SyncOperation(Base):
    """
    Every operation a phone pushed, with its outcome. The phone retries a
    push it didn't get an answer to (a tunnel, a timeout); the same opId
    then gets the SAME answer, and nothing is applied twice.
    """

    __tablename__ = "sync_operations"

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    op_id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    type: Mapped[str] = mapped_column(String(40))
    # SHA-256 of the operation: the same opId with a DIFFERENT body is a
    # client bug, refused instead of silently answered with the old result.
    payload_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[OperationStatus] = mapped_column(Enum(OperationStatus, name="operation_status"))
    reason: Mapped[str | None] = mapped_column(String(40))
    message: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


# ------------------------------------------------------------------ triggers
#
# One PL/pgSQL function for the three tables: TG_TABLE_NAME says which one
# fired. AFTER triggers (the row is final) that return NULL (an AFTER
# trigger's return value is ignored).
LOG_CHANGE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION roam_log_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME = 'saved_places' THEN
        INSERT INTO change_log (user_id, entity, entity_key) VALUES (NEW.user_id, 'SAVED_PLACE', NEW.place_id);
    ELSIF TG_TABLE_NAME = 'trips' THEN
        INSERT INTO change_log (trip_id, entity, entity_key) VALUES (NEW.id, 'TRIP', NEW.id::text);
    ELSE
        INSERT INTO change_log (trip_id, entity, entity_key) VALUES (NEW.trip_id, 'STOP', NEW.id::text);
    END IF;
    RETURN NULL;
END
$$
"""

LOGGED_TABLES = ("saved_places", "trips", "trip_stops")


def create_trigger_sql(table: str) -> list[str]:
    """
    Two triggers per table. On UPDATE only when something really changed
    (`OLD.* IS DISTINCT FROM NEW.*`): an UPDATE that sets the same values
    adds nothing to the log, so phones don't download a no-change.
    (A WHEN clause can't mention OLD in an INSERT trigger: hence two.)
    """
    return [
        f"CREATE TRIGGER {table}_log_insert AFTER INSERT ON {table} "
        f"FOR EACH ROW EXECUTE FUNCTION roam_log_change()",
        f"CREATE TRIGGER {table}_log_update AFTER UPDATE ON {table} "
        f"FOR EACH ROW WHEN (OLD.* IS DISTINCT FROM NEW.*) EXECUTE FUNCTION roam_log_change()",
    ]


# For create_all (the tests): the function before the tables, the triggers
# after each table. The migration runs the same SQL.
event.listen(Base.metadata, "before_create", DDL(LOG_CHANGE_FUNCTION_SQL))
event.listen(Base.metadata, "after_drop", DDL("DROP FUNCTION IF EXISTS roam_log_change()"))
for _model in (SavedPlace, Trip, TripStop):
    for _statement in create_trigger_sql(_model.__tablename__):
        event.listen(_model.__table__, "after_create", DDL(_statement))
