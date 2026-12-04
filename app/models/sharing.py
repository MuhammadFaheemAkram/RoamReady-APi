"""
Shared trips (Phase 4): who is in a trip, how people get in, and what they did.

    trip_members    (trip, user) -> OWNER / EDITOR / VIEWER, since when, removed when
    trip_invites    a share link: only the HASH of its token, a role, an expiry, max uses
    trip_activity   "Ali added Belém Tower": the trip's history, and what pushes are made of

NEW IN THIS PROJECT: until now every row belonged to ONE user (or was
public). A trip now belongs to SEVERAL people with different rights, so
"is this yours?" (`owner_id == me`) becomes "are you a member, and with
which role?". That question is asked in ONE place: app/services/trip_access.py.

THE OWNER IS A MEMBER TOO. Every trip has a trip_members row with role
OWNER (written with the trip, by CREATE_TRIP). So "my trips" is simply "my
live memberships", and the member list shows the owner like everyone else.
`trips.owner_id` stays as well: it is the column the account deletion and
the "200 trips each" limit read, and a partial unique index makes sure the
two can't disagree about there being ONE owner.

REMOVED MEMBERS ARE TOMBSTONES (`removed_at`), like stops and trips: the
other members' phones must hear "Omar left" in their next pull, and Omar's
own phones must hear "this trip is gone for you". A deleted row could tell
neither. Joining again brings the same row back.
"""

import uuid
from datetime import datetime

from sqlalchemy import (
    DDL,
    BigInteger,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Identity,
    Index,
    Integer,
    String,
    event,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.models.enums import ActivityKind, TripRole


class TripMember(Base):
    __tablename__ = "trip_members"
    __table_args__ = (
        # ONE live owner per trip, enforced by the database: an ownership
        # hand-over must demote the old owner BEFORE promoting the new one.
        Index(
            "uq_trip_members_one_owner",
            "trip_id",
            unique=True,
            postgresql_where=text("role = 'OWNER' AND removed_at IS NULL"),
        ),
        # "Which trips am I in?": every pull and GET /me/trips start here.
        Index("ix_trip_members_user_id", "user_id"),
    )

    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    role: Mapped[TripRole] = mapped_column(Enum(TripRole, name="trip_role"))
    # "The longest-standing editor" inherits a trip when its owner deletes
    # their account: ORDER BY joined_at.
    joined_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    # PUSH BOOKKEEPING, not membership: the newest trip_activity id this
    # member has been told about (app/jobs/trip_jobs.py). Changing it must
    # NOT reach anyone's phone, so the trigger below ignores this column.
    last_notified_activity_id: Mapped[int] = mapped_column(BigInteger, default=0, server_default=text("0"))

    def __repr__(self) -> str:
        return f"<TripMember {self.user_id} {self.role} in {self.trip_id}>"


class TripInvite(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    """
    A share link: roamready://invite/<token>. Anyone holding the link (and
    logged in) can join, as `role`, until it expires, is used up, or is revoked.

    ONLY THE TOKEN'S HASH IS STORED (SHA-256), like a password. Whoever
    reads this table (a leaked backup, a curious admin) gets hashes, and a
    hash doesn't open the trip: the server hashes what the link carries and
    looks THAT up. The token itself is shown ONCE, when the invite is
    created. (Why SHA-256 and not Argon2, as for passwords? A password is
    short and guessable, so its hash must be SLOW to try guesses against.
    The token is 256 random bits: nobody can guess it, so a fast hash is
    enough, and it lets us find the row with a plain index lookup.)
    """

    __tablename__ = "trip_invites"
    __table_args__ = (
        CheckConstraint("role <> 'OWNER'", name="not_owner"),
        CheckConstraint("max_uses BETWEEN 1 AND 100", name="max_uses_range"),
        CheckConstraint("uses BETWEEN 0 AND max_uses", name="uses_range"),
        Index("ix_trip_invites_trip_id", "trip_id"),
    )

    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    role: Mapped[TripRole] = mapped_column(Enum(TripRole, name="trip_role"))
    # SET NULL: the invite outlives its creator's account (an editor may
    # inherit the trip; the link they were sent still works until it expires).
    created_by_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    max_uses: Mapped[int] = mapped_column(Integer)
    uses: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TripActivity(Base):
    """
    One line of a trip's history. Written by the code that made the change
    (the sync push, the sharing service), in the SAME transaction: the
    change and its history line commit together or not at all.

    `data` holds what the sentence needs and the row alone can't say: the
    place's name ("Belém Tower"), the new title, the other member's name
    and role. Names are copied at the moment it happened, like a snapshot:
    a removed stop's name must still read right next week.
    """

    __tablename__ = "trip_activity"
    __table_args__ = (
        # GET .../activity: newest first, one trip at a time. The push job reads
        # "this trip's rows after id N" with the same index.
        Index("ix_trip_activity_trip_id_id", "trip_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    trip_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"))
    # SET NULL: the history stays when someone deletes their account; the
    # name goes ("A former member added ...").
    actor_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    kind: Mapped[ActivityKind] = mapped_column(Enum(ActivityKind, name="activity_kind"))
    data: Mapped[dict] = mapped_column(JSONB, default=dict, server_default=text("'{}'::jsonb"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


# ------------------------------------------------------------------ triggers
#
# A membership change writes TWO change_log rows (app/models/sync.py has the
# log itself):
#   1. trip scope, MEMBER: every member's phone updates the trip's member list;
#   2. user scope, TRIP_ACCESS: the member's OWN phones learn that their
#      access changed. Needed because the trip-scope rows are only read by
#      CURRENT members: a removed member would never see (1). And someone
#      who just joined has a cursor that is already past the trip's history:
#      the pull answers TRIP_ACCESS with the whole trip (app/services/sync_pull.py).
#
# The MEMBER row's key is "<tripId>:<userId>": one person is a member of many
# trips, and the pull removes duplicates by (entity, key).
LOG_MEMBER_CHANGE_FUNCTION_SQL = """
CREATE OR REPLACE FUNCTION roam_log_member_change() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    -- TRIP_ACCESS FIRST: in the joiner's pull it becomes the trip itself,
    -- which must come before any of the trip's members or stops (the
    -- phone's tables have foreign keys to the trip).
    -- A trip's creator is a member from the trip's first row on: their
    -- phones get it through the trip scope already. Everyone else (joining,
    -- coming back, a new role, handed the trip, removed) needs the row.
    IF TG_OP = 'UPDATE' OR NEW.role <> 'OWNER' THEN
        INSERT INTO change_log (user_id, entity, entity_key)
            VALUES (NEW.user_id, 'TRIP_ACCESS', NEW.trip_id::text);
    END IF;
    INSERT INTO change_log (trip_id, entity, entity_key)
        VALUES (NEW.trip_id, 'MEMBER', NEW.trip_id::text || ':' || NEW.user_id::text);
    RETURN NULL;
END
$$
"""

# On UPDATE only when the MEMBERSHIP changed (role, joined, removed), never
# for last_notified_activity_id: the push job updates that column after every
# push, and phones must not download a "change" nobody can see.
MEMBER_TRIGGER_SQL = [
    "CREATE TRIGGER trip_members_log_insert AFTER INSERT ON trip_members "
    "FOR EACH ROW EXECUTE FUNCTION roam_log_member_change()",
    "CREATE TRIGGER trip_members_log_update AFTER UPDATE ON trip_members "
    "FOR EACH ROW WHEN ((OLD.role, OLD.joined_at, OLD.removed_at) IS DISTINCT FROM "
    "(NEW.role, NEW.joined_at, NEW.removed_at)) EXECUTE FUNCTION roam_log_member_change()",
]

# For create_all (the tests); the migration runs the same SQL.
event.listen(Base.metadata, "before_create", DDL(LOG_MEMBER_CHANGE_FUNCTION_SQL))
event.listen(Base.metadata, "after_drop", DDL("DROP FUNCTION IF EXISTS roam_log_member_change()"))
for _statement in MEMBER_TRIGGER_SQL:
    event.listen(TripMember.__table__, "after_create", DDL(_statement))
