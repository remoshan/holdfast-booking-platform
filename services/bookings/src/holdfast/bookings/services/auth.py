"""Use cases for accounts: registering, logging in, refreshing tokens, logging out, changing the
password and logging out everywhere."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.core.security import (
    ACCESS_TOKEN_LIFETIME,
    SIGN_IN_LIFETIME,
    hash_password,
    hash_refresh_token,
    issue_access_token,
    new_refresh_token,
    password_needs_rehash,
    verify_password,
)
from holdfast.bookings.domain.errors import AuthenticationError, PermissionDeniedError
from holdfast.bookings.domain.users import User
from holdfast.bookings.repositories import refresh_tokens, users


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    access_token_lifetime: timedelta


async def register(session: AsyncSession, email: str, password: str) -> User:
    password_hash = await hash_password(password)
    async with session.begin():
        return await users.add(session, email, password_hash)


async def log_in(session: AsyncSession, email: str, password: str, secret: str) -> IssuedTokens:
    async with session.begin():
        credentials = await users.find_credentials(session, email)
    # Hashing takes a noticeable fraction of a second, so it runs without holding a connection.
    password_hash = credentials[1] if credentials else None
    if not await verify_password(password_hash, password) or credentials is None:
        raise AuthenticationError("The email or password is incorrect.")
    user, password_hash = credentials
    upgraded_hash = await hash_password(password) if password_needs_rehash(password_hash) else None
    async with session.begin():
        # The password may have changed while it was checked: then this login fails. A change
        # that comes later waits for this lock, then ends the sign-in this login starts.
        if await users.lock_password_hash(session, user.id) != password_hash:
            raise AuthenticationError("The email or password is incorrect.")
        if upgraded_hash is not None:
            await users.update_password_hash(session, user.id, upgraded_hash)
        now = datetime.now(UTC)
        return await _issue_tokens(session, user.id, uuid7(), secret, now, now + SIGN_IN_LIFETIME)


async def refresh(session: AsyncSession, refresh_token: str, secret: str) -> IssuedTokens:
    """Swap a refresh token for new tokens. Each refresh token works exactly once."""
    now = datetime.now(UTC)
    token_hash = hash_refresh_token(refresh_token)
    async with session.begin():
        family = await refresh_tokens.consume(session, token_hash, now)
        if family is not None:
            # The new token ends with the sign-in, so that refreshing never prolongs it.
            return await _issue_tokens(
                session, family.user_id, family.id, secret, now, family.ends_at
            )
        # A spent token sent again means it was copied: end every token of that sign-in. The
        # revocation must commit, so the error is raised only after the transaction.
        await refresh_tokens.revoke_family_of(session, token_hash, now)
    raise AuthenticationError("The refresh token is invalid, expired or already used.")


async def sign_in_of(session: AsyncSession, refresh_token: str) -> UUID | None:
    """The sign-in a refresh token belongs to, used or not, or None if it belongs to none."""
    async with session.begin():
        return await refresh_tokens.family_of(session, hash_refresh_token(refresh_token))


async def log_out(session: AsyncSession, refresh_token: str) -> None:
    async with session.begin():
        await refresh_tokens.revoke_family_of(
            session, hash_refresh_token(refresh_token), datetime.now(UTC)
        )


async def change_password(
    session: AsyncSession, user_id: UUID, current_password: str, new_password: str
) -> None:
    """Replace the user's password, given the current one, and end every sign-in of theirs, so
    that whoever else knew the old password is signed out too."""
    async with session.begin():
        password_hash = await users.password_hash_of(session, user_id)
    # Hashing takes a noticeable fraction of a second, so it runs without holding a connection.
    if not await verify_password(password_hash, current_password):
        raise PermissionDeniedError("The current password is wrong.")
    new_hash = await hash_password(new_password)
    async with session.begin():
        # Another change may have committed while this one checked the password.
        if await users.lock_password_hash(session, user_id) != password_hash:
            raise PermissionDeniedError("The current password is wrong.")
        await users.update_password_hash(session, user_id, new_hash)
        await refresh_tokens.revoke_all_of(session, user_id, datetime.now(UTC))


async def log_out_everywhere(session: AsyncSession, user_id: UUID) -> None:
    async with session.begin():
        await refresh_tokens.revoke_all_of(session, user_id, datetime.now(UTC))


async def purge_ended_sign_ins(session: AsyncSession) -> None:
    """Delete the refresh tokens of every sign-in that has ended, all of them expired or
    revoked. The worker runs this once a day."""
    async with session.begin():
        await refresh_tokens.purge_ended_families(session, datetime.now(UTC))


async def _issue_tokens(
    session: AsyncSession,
    user_id: UUID,
    family_id: UUID,
    secret: str,
    now: datetime,
    sign_in_ends_at: datetime,
) -> IssuedTokens:
    refresh_token = new_refresh_token()
    await refresh_tokens.add(
        session, user_id, family_id, hash_refresh_token(refresh_token), sign_in_ends_at
    )
    return IssuedTokens(
        access_token=issue_access_token(user_id, secret, now),
        refresh_token=refresh_token,
        access_token_lifetime=ACCESS_TOKEN_LIFETIME,
    )
