# Phase 4 Summary: Shared Trips, Push and Account Deletion

## 🎯 Phase Goal

Let **several people plan one trip**. Until now every row belonged to ONE user or was public. A trip now has members with different rights, and that changes a lot:
- every read and every write must ask "are you in this trip, and with which role?";
- two people can edit the same trip offline, then push at the same moment, and nothing may be lost or mixed up;
- the pull must deliver other people's edits, a trip you just joined (whose history is older than your cursor), and the removal of a trip you were taken out of;
- the others should hear about changes (push), but not 12 notifications for 12 edits;
- deleting your account must not silently delete a trip your friends are planning.

## 🧱 What Was Implemented

**Tables** (migration `88dae3d09032`):

| Table | Key | What |
| --- | --- | --- |
| `trip_members` | (trip, user) | `role` OWNER / EDITOR / VIEWER, `joined_at`, `removed_at` (tombstone), `last_notified_activity_id` (push bookkeeping) |
| `trip_invites` | UUID | `token_hash` (SHA-256, unique), `role` (never OWNER), `expires_at`, `max_uses`, `uses`, `revoked_at`, `created_by` |
| `trip_activity` | BIGINT identity | trip, actor (SET NULL), `kind` (13 kinds), `data` JSONB, `created_at` |
| `user_settings` | + column | `collaborator_alerts` (default on) |

**The rules the database enforces:**
- one live OWNER per trip: a partial unique index `WHERE role = 'OWNER' AND removed_at IS NULL`;
- invites: `role <> 'OWNER'`, `max_uses` 1–100, `0 <= uses <= max_uses`;
- a **trigger on `trip_members`** writes two change_log rows per membership change: `TRIP_ACCESS` (user scope: YOUR access changed) and `MEMBER` (trip scope: the member list changed). It ignores `last_notified_activity_id`, so push bookkeeping never reaches a phone.

The migration also:
- adds `MEMBER` and `TRIP_ACCESS` to the `change_entity` enum in an **autocommit block** (a new enum value can't be used in the transaction that added it);
- **backfills** an OWNER row for every existing trip;
- downgrades by rebuilding the old enum (PostgreSQL can't drop an enum value).

**One permission check** (`app/services/trip_access.py`):

| Need | Who | Used by |
| --- | --- | --- |
| VIEW | owner, editor, viewer | trip reads, members, activity, pull |
| EDIT | owner, editor | rename, add / move / tick / remove stops |
| MANAGE | owner | delete the trip, invites, roles, removing people |

- Not a member → **404** / `TRIP_NOT_FOUND` (a stranger learns nothing).
- A member with too low a role → **403 `INSUFFICIENT_ROLE`** (they can see the trip, so say why).
- Writers lock the trip row (`FOR UPDATE`) **before** reading the membership.

**Endpoints** (all need a login, all `private, no-store`):

| Method | Path | Who | What |
| --- | --- | --- | --- |
| POST | `/me/trips/{id}/invites` | owner | `{role, maxUses, expiresInDays}` → 201 with `token` and `url` (shown ONCE) |
| GET | `/me/trips/{id}/invites` | owner | usable invites, without tokens |
| DELETE | `/me/trips/{id}/invites/{inviteId}` | owner | revoke (idempotent) |
| POST | `/invites/preview` | anyone logged in | `{token}` → trip title, city, inviter, role, member count |
| POST | `/invites/accept` | anyone logged in | `{token}` → `{tripId, role, alreadyMember}` |
| GET | `/me/trips/{id}/members` | member | owner first, then by joining date |
| PATCH | `/me/trips/{id}/members/{userId}` | owner | `{role}`; `OWNER` hands the trip over |
| DELETE | `/me/trips/{id}/members/{userId}` | owner | remove someone |
| POST | `/me/trips/{id}/leave` | editor, viewer | leave (`409 OWNER_CANNOT_LEAVE` for the owner) |
| GET | `/me/trips/{id}/activity` | member | `?before=&limit=30`, newest first, each with a ready `text` |
| POST | `/me/deletion` | you | `{password}` → 204 |

Invite errors: `404 INVITE_NOT_FOUND`; `410 INVITE_EXPIRED`, `INVITE_REVOKED`, `INVITE_USED_UP`, `TRIP_DELETED`; `409 TRIP_MEMBERS_FULL` (20 people), `409 TOO_MANY_INVITES` (20 open links).

**Changed from Phase 3:**
- **Sync push:** every trip operation goes through TripAccess; new reason `INSUFFICIENT_ROLE`; `CREATE_TRIP` writes the OWNER row; every real change writes a `trip_activity` row inside its savepoint (a rejected or no-change operation writes none).
- **Sync pull:** the trip scope is "trips I'm a member of"; `MEMBER` changes; `TRIP_ACCESS` becomes the whole trip (joined) or its removal (left); anything in a trip you're not in reads as deleted.
- **Records:** `TripRecord` has `ownerId` and `role` (YOUR role); new `MemberRecord`; `TripSummary` has `memberCount`; `TripDetail` has `members`.
- **Reads:** `GET /me/trips` lists every trip you're in, not only the ones you own.

**Push** (Redis + arq, the first worker in RoamReady):
- `app/core/queue.py` (best-effort enqueue), `app/core/push.py` (FCM / log sender), `app/services/push_delivery.py` (one push to every device, dead-token cleanup): ported from DevJourney.
- `app/services/trip_notify.py`: **coalescing**. Edits enqueue `trip-activity:<trip>:<5-minute window>`, deferred to the window's end; arq keeps one job per id. A join enqueues its own job at once.
- `app/jobs/trip_jobs.py`: `send_trip_activity` reads each member's unseen activity, leaves out their own, sends ONE push ("Ali made 3 changes"), and moves their bookmark. An advisory lock keeps two copies of the job from both sending.
- `collaboratorAlerts` in `/settings` turns it off on every phone of the account.
- `PUSH_PROVIDER=log` until the Firebase files arrive; `scripts/check_fcm.py` checks them.

**Account deletion:** password again, rate limited like a login, one transaction:
1. a trip you own with others in it → its **longest-standing editor** becomes the owner; with only viewers, it's deleted, and the viewers' memberships are tombstoned first so their phones are told;
2. you leave every other trip;
3. the trips you still own are deleted;
4. the user row is deleted, and the CASCADE removes the rest. Your name disappears from histories (SET NULL): "A former member added Belém Tower".

**Demo:** `friend@roamready.app` ("Demo Friend") joins the demo's Lisbon trip as an editor through a real invite.

**Tests:** 289 (62 new):
- `test_sharing.py` (20): invites, members, activity, and what each person's pull sees;
- `test_trip_permissions.py` (11): every route and operation × stranger / viewer / editor / owner;
- `test_shared_trips_concurrency.py` (4): two editors offline pushing at once (both orders); removal vs edit; delete vs edit;
- `test_trip_push.py` (9): coalescing, the job's pushes, alerts off, dead tokens, Redis down;
- `test_account_deletion.py` (6) and `test_activity_text.py` (12).

## 🧠 Backend Concepts Demonstrated

- **Authorization as data.** "Is this yours?" becomes a row lookup with a role, asked in one function.
- **404 vs 403.** Hide existence from strangers; explain the refusal to members.
- **Lock, THEN check.** The membership is read after `FOR UPDATE` on the trip, so a removal and an edit can't interleave. Proven with a barrier: without the lock, the removal test fails every run.
- **Capability tokens stored as hashes.** The invite link is a bearer token. Only its SHA-256 is stored; a fast hash is fine because the token has 256 random bits (passwords need a slow hash because they're guessable).
- **Secrets out of URLs.** The token goes in a JSON body, because access logs record paths.
- **Two log scopes for one change.** The member list (trip scope) and "your access changed" (user scope). The second is the only one a removed member still reads.
- **Snapshot on join.** A new member's cursor is past the trip's history, so the pull sends the trip's current state instead of replaying the log.
- **Coalescing with idempotent job ids.** One job id per (trip, 5-minute window); the job reads state (activity + bookmark), not its arguments, so duplicates and lost jobs are harmless.
- **Advisory locks.** They lock a number, not a row: two copies of a job wait for each other without blocking editors.
- **Ownership hand-over under a unique index.** Demote, flush, then promote.
- **Cascades can collide with triggers.** One DELETE ran "delete my trips" and "SET NULL on stops I added" together; the SET NULL fired the log trigger for a dying trip. Fix: delete the trips first.
- **Autocommit for enum values in migrations.**

## 🔄 Data Flow

**Sara invites Ali, Ali joins:**
```
Sara  POST /me/trips/T/invites {"role":"EDITOR"}
        lock trip T -> MANAGE? -> token = 32 random bytes -> store sha256(token) -> 201 {token, url}
Ali   POST /invites/accept {token}
        find invite by sha256(token) -> lock trip T -> re-read invite
        already a member? -> answer, use nothing
        usable? not full? -> uses + 1 -> trip_members row (trigger: TRIP_ACCESS for Ali, MEMBER for T)
        trip_activity MEMBER_JOINED -> COMMIT -> enqueue send_trip_activity(T) now
Ali   GET /me/sync/pull?cursor=<his old cursor>
        TRIP_ACCESS(T), and Ali is in T -> TRIP (role EDITOR), its 3 STOPs, its 2 MEMBERs
Sara  (worker) push "Ali Raza joined as editor"
```

**Ali edits offline; Sara hears once:**
```
Ali   POST /me/sync/push [RENAME_TRIP, ADD_STOP, SET_STOP_VISITED]
        each: lock T -> EDIT? -> apply -> trip_activity row (same savepoint)
        COMMIT -> enqueue "trip-activity:T:<window>" deferred to the window end (x3, one job in Redis)
worker at the window end:
        advisory lock (trip T) -> rows after each member's bookmark
        Sara: 3 rows by Ali -> one push "Ali Raza made 3 changes"; bookmark -> newest
        Ali:  only his own rows -> no push; bookmark -> newest
```

**Sara removes Omar:**
```
DELETE /me/trips/T/members/Omar -> removed_at = now (trigger: TRIP_ACCESS for Omar, MEMBER for T)
Omar's pull: T isn't among his trips any more, so the trip-scope rows aren't read;
             TRIP_ACCESS(T) -> {"entity":"TRIP","id":T,"deleted":true} -> his app drops trip, stops, members
Sara's pull: MEMBER "T:Omar" deleted
```

## 📁 Important Files

| File | What |
| --- | --- |
| `app/models/sharing.py` | members, invites, activity; the member trigger |
| `app/services/trip_access.py` | THE permission check |
| `app/services/sharing_service.py` | invites, joining, roles, hand-over, leave, activity |
| `app/services/sync_push.py` | role checks, the OWNER row, activity per operation |
| `app/services/sync_pull.py` | member scope, `MEMBER`, `TRIP_ACCESS` → whole trip / removal |
| `app/services/trip_notify.py` | when to push (coalescing windows) |
| `app/jobs/trip_jobs.py`, `app/jobs/worker.py` | the worker and its job |
| `app/core/queue.py`, `app/core/push.py`, `app/services/push_delivery.py` | Redis enqueue, FCM / log sender, delivery |
| `app/services/account_service.py` | `POST /me/deletion` with the hand-over |
| `app/domain/activity.py` | the sentences ("Ali added Belém Tower") |
| `alembic/versions/…88dae3d09032…` | the migration (autocommit enum values, backfill) |
| `scripts/check_fcm.py` | checks the Firebase key (dry run) or sends one real push |

## 🧩 Important Classes

| Class / function | Role |
| --- | --- |
| `check_access` / `require_access` | membership + role, with the trip lock for writers; plain exceptions or 404 / 403 |
| `Need` | VIEW / EDIT / MANAGE, mapped to roles |
| `SharingService` | everything about WHO is in a trip |
| `hand_over()` | demote, flush, promote (one owner, always) |
| `SyncPushService._access` | TripAccess for operations: `TRIP_NOT_FOUND` / `INSUFFICIENT_ROLE` |
| `Activity` (push) / `ActivityLine` (domain) | a history line to write / to put into words |
| `schedule_trip_push` | windowed job ids; only for trips with someone else in them |
| `send_trip_activity` | per-member unseen activity → one push → bookmark |
| `MeService.delete_account` | the four-step deletion |

## 🎤 Interview Notes

- **"How do you authorize access to a shared resource?"** A membership table with roles, checked in ONE function that every route and operation calls. A sweep test tries every route as every role. Strangers get 404, so ids can't be probed; members get 403 with a reason.
- **"Two people edit the same document offline. What happens when both sync?"** Operations, not documents, so different fields both survive. Each push takes the trip's row lock, so pushes apply one after another; the later write wins a field; delete wins over edits; a duplicate add hits a rule (and a partial unique index behind it). Every phone then pulls the same result.
- **"How do you test that?"** Real concurrent requests on a warm pool, in both start orders. Then a barrier that holds both requests at the dangerous point, so removing the lock fails EVERY run instead of 1 in 3.
- **"Why store only a hash of the invite token?"** A database leak then gives nothing usable. SHA-256 (fast) is fine because the token is 256 random bits; passwords need Argon2 (slow) because people choose guessable ones.
- **"A user joins a shared item. How does their sync get its history?"** Their cursor is already past it, so replaying the log can't work. A user-scoped "your access changed" row makes the pull send the item's current state (the trip, its stops, its members). Removal works the same way in reverse: the item arrives as deleted.
- **"How do you avoid notification spam?"** Coalesce by time window with a deterministic job id; the job reads what's new per recipient from the database, so retries and duplicates don't double-send.
- **"Deleting a user who owns shared data?"** Hand it to the most suitable member (the longest-standing editor), or tell the remaining members it's gone, in the same transaction as the deletion.

## ✅ Learning Checklist

- [ ] I can explain why strangers get 404 and viewers get 403.
- [ ] I can say why the trip is locked BEFORE the membership is read, and what the barrier test proves.
- [ ] I know why an invite token can use SHA-256 but a password can't.
- [ ] I can explain the two change_log rows a membership change writes, and who reads each.
- [ ] I can describe what a joiner's first pull contains, and why.
- [ ] I can explain how one job id per window coalesces pushes, and why the job reads the database instead of its arguments.
- [ ] I know why the ownership hand-over demotes, flushes, then promotes.
- [ ] I can explain the cascade + trigger collision in account deletion and its fix.

## 🔮 Future Improvements

- **Activity retention:** keep a trip's last N months of history (a nightly job), since every edit writes a row.
- **Smarter role-change sync:** a role change re-sends the whole trip (up to 100 stops) to that member; a "role only" access row could send just the trip record.
- **Name changes:** member records carry names read at pull time; renaming yourself doesn't re-send your member rows. A trigger on `users.name` could log them.
- **Owner trip limit on hand-over:** the 200-trip limit counts trips you own, and a hand-over doesn't check it.
- **Invites by account:** today anyone holding the link joins. A future "invite Ali" (by email) could add an approval step.
- **iOS push:** needs an APNs key (paid Apple account). Until then iOS shows the activity list in the app.
