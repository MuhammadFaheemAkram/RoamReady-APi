"""
AuthService: accounts and sessions. Carried over from DevJourney (which took
it from ConnectHub):

    register  name + email + password           -> new user + settings row
    login     email + password (+ installation) -> access + refresh token (a new FAMILY)
    refresh   refresh token                     -> new access + new refresh token (rotation)
    logout    refresh token                     -> that login's tokens revoked, its device removed

    ONE INSTALLATION = ONE SESSION: logging in on an installation ends any
    other session there (whoever it belonged to), and a device row owned by
    someone else is removed, so its push token can't deliver the previous
    user's trip notifications (Phase 4) to the person now holding the phone.

Reading tip: every `await` below is a point where this request steps aside
and the event loop serves others (PostgreSQL, or Argon2 in a worker thread).
"""

import logging
import uuid
from datetime import timedelta

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import clock
from app.core.config import settings
from app.core.db_errors import violated_constraint
from app.core.exceptions import EmailTakenError, ForbiddenError, UnauthorizedError
from app.core.rate_limit import RateLimiter, login_limits, register_limit
from app.core.security import (
    create_access_token,
    hash_password,
    hash_refresh_token,
    new_refresh_token,
    verify_password,
    waste_time_like_a_password_check,
)
from app.models import RefreshToken, User, UserSettings
from app.repositories import DeviceRepository, RefreshTokenRepository, UserRepository
from app.schemas import TokenResponse, UserRegister

# The SAME message for "no such email" and "wrong password".
INVALID_LOGIN_MESSAGE = "Incorrect email or password."
INVALID_REFRESH_MESSAGE = "Your session has ended. Please log in again."
EMAIL_TAKEN_MESSAGE = "An account with this email already exists."
DISABLED_MESSAGE = "This account is disabled."

logger = logging.getLogger(__name__)


def refuse_disabled(user: User) -> None:
    """A disabled account gets no tokens and no answers (403)."""
    if not user.is_active:
        raise ForbiddenError(DISABLED_MESSAGE)


class AuthService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.users = UserRepository(db)
        self.refresh_tokens = RefreshTokenRepository(db)
        self.devices = DeviceRepository(db)

    # ------------------------------------------------------------ register

    async def register(self, data: UserRegister, client_ip: str) -> User:
        await RateLimiter(self.db).hit(register_limit(), client_ip)

        if await self.users.get_by_email(data.email) is not None:
            raise EmailTakenError(EMAIL_TAKEN_MESSAGE)

        hashed = await hash_password(data.password)  # ~40 ms, in a worker thread
        user = User(email=data.email, name=data.name, hashed_password=hashed)
        try:
            await self.users.add(user)
        except IntegrityError as error:
            # Two sign-ups with the same email at the same moment: both passed
            # the check above, the UNIQUE index let only the first INSERT in.
            if violated_constraint(error) == "uq_users_email":
                raise EmailTakenError(EMAIL_TAKEN_MESSAGE)
            raise

        # The settings row is born WITH the user, in the same transaction:
        # every other part of the API may assume it exists.
        self.db.add(UserSettings(user_id=user.id))
        await self.db.commit()
        return user

    # --------------------------------------------------------------- login

    async def login(self, email: str, password: str, client_ip: str, installation_id: uuid.UUID | None) -> TokenResponse:
        email = email.strip().lower()
        # Count this attempt BEFORE checking anything (committed at once, so
        # a failed login can't roll its own count back).
        per_ip, per_email = login_limits()
        limiter = RateLimiter(self.db)
        await limiter.hit(per_ip, client_ip)
        await limiter.hit(per_email, email)

        user = await self.users.get_by_email(email)
        if user is None:
            await waste_time_like_a_password_check(password)
            raise UnauthorizedError(INVALID_LOGIN_MESSAGE)
        if not await verify_password(password, user.hashed_password):
            raise UnauthorizedError(INVALID_LOGIN_MESSAGE)
        refuse_disabled(user)  # after the password check: only the owner learns it's disabled

        if installation_id is not None:
            await self._take_over_installation(installation_id, user)

        response, _ = await self._issue_tokens(user, family_id=uuid.uuid4(), installation_id=installation_id)
        await self.db.commit()
        return response

    async def _take_over_installation(self, installation_id: uuid.UUID, user: User) -> None:
        """Any session still open on this installation ends now; someone else's device row goes."""
        revoked = await self.refresh_tokens.revoke_installation(installation_id, clock.utc_now())
        if revoked:
            logger.info("Login ended %s older token(s) on installation %s.", revoked, installation_id)
        await self.devices.delete_if_owned_by_someone_else(installation_id, user.id)

    # ------------------------------------------------------------- refresh

    async def refresh(self, refresh_token: str) -> TokenResponse:
        """
        unknown -> 401 · already used / revoked -> REUSE: revoke the family, 401
        expired -> 401 · user disabled -> 403 · otherwise rotate (same family)
        """
        now = clock.utc_now()
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(refresh_token))
        if stored is None:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        if stored.revoked_at is not None:
            logger.warning("Refresh token reuse detected; revoking family %s.", stored.family_id)
            await self._end_session(stored)
            await self.db.commit()  # keep the revocation even though we answer 401
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        if stored.expires_at <= now:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)

        user = await self.users.get_by_id(stored.user_id)
        if user is None:
            raise UnauthorizedError(INVALID_REFRESH_MESSAGE)
        refuse_disabled(user)

        response, new_row = await self._issue_tokens(user, family_id=stored.family_id, installation_id=stored.installation_id)
        stored.revoked_at = now
        stored.replaced_by_id = new_row.id
        await self.db.commit()  # old revoked + new stored: together or not at all
        return response

    # -------------------------------------------------------------- logout

    async def logout(self, refresh_token: str) -> None:
        """
        Always succeeds (204). Revokes this login's tokens AND deletes its
        device row. (The access token still works until it expires: at most
        60 minutes. That's the trade-off of stateless JWTs; the app throws
        its copy away at logout.)
        """
        stored = await self.refresh_tokens.get_by_hash_for_update(hash_refresh_token(refresh_token))
        if stored is not None:
            await self._end_session(stored)
        await self.db.commit()

    async def _end_session(self, stored: RefreshToken) -> None:
        """Revoke the family; forget the device it was logged in on (if that device is still this user's)."""
        await self.refresh_tokens.revoke_family(stored.family_id, clock.utc_now())
        if stored.installation_id is not None:
            await self.devices.delete(stored.installation_id, user_id=stored.user_id)

    # ------------------------------------------------------------- helpers

    async def _issue_tokens(
        self, user: User, family_id: uuid.UUID, installation_id: uuid.UUID | None
    ) -> tuple[TokenResponse, RefreshToken]:
        access_expires_in = timedelta(minutes=settings.access_token_expire_minutes)
        refresh_expires_in = timedelta(days=settings.refresh_token_expire_days)

        plain_refresh = new_refresh_token()
        row = RefreshToken(
            user_id=user.id,
            token_hash=hash_refresh_token(plain_refresh),
            family_id=family_id,
            installation_id=installation_id,
            expires_at=clock.utc_now() + refresh_expires_in,
        )
        await self.refresh_tokens.add(row)

        response = TokenResponse(
            access_token=create_access_token(user.id, access_expires_in),
            expires_in=int(access_expires_in.total_seconds()),
            refresh_token=plain_refresh,  # the ONLY time the plain token exists on the server
            refresh_expires_in=int(refresh_expires_in.total_seconds()),
        )
        return response, row
