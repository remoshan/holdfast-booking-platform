"""Use cases for accounts: registering, verifying the email address, logging in, refreshing
tokens, logging out, changing the password and logging out everywhere.

They log the security events among them: each registration, email address verified, login,
failed or not, logout, used refresh token sent again, password change, refused or not, and
logging out everywhere. The lines name users and sign-ins by id, never an email address or a
password, and the API adds the client of the request to each."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.core.security import (
    ACCESS_TOKEN_LIFETIME,
    SIGN_IN_LIFETIME,
    VERIFICATION_LINK_LIFETIME,
    hash_password,
    hash_random_token,
    issue_access_token,
    new_random_token,
    password_needs_rehash,
    verify_password,
)
from holdfast.bookings.domain.errors import (
    AuthenticationError,
    ConflictError,
    PermissionDeniedError,
)
from holdfast.bookings.domain.users import StoredRefreshToken, User
from holdfast.bookings.repositories import refresh_tokens, users
from holdfast.bookings.services import events

LOGIN_FAILED = "The email or password is incorrect."
"""What every failed login answers, whatever failed, so that none tells whether an account has
the email."""

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    access_token_lifetime: timedelta


async def register(session: AsyncSession, email: str, password: str, public_url: str) -> User:
    """Create an account, and email its address a link to verify it, which the account needs
    before it can book. The link points at the API's public URL."""
    password_hash = await hash_password(password)
    async with session.begin():
        user = await users.add(session, email, password_hash)
        await _send_verification(session, user, public_url)
    logger.info("User %s registered", user.id)
    return user


async def verify_email(session: AsyncSession, token: str) -> None:
    """Mark the email address a verification link was sent to as verified. Raises
    AuthenticationError for a link that is unknown, replaced by a later one, or expired before
    it was opened."""
    now = datetime.now(UTC)
    async with session.begin():
        verified = await users.verify_email(session, hash_random_token(token), now)
    if verified is None:
        raise AuthenticationError(
            "This link is invalid or has expired. Log in and ask for a new one at "
            "POST /auth/verification-email."
        )
    user_id, verified_at = verified
    if verified_at == now:
        logger.info("User %s verified their email address", user_id)


async def send_verification_email(session: AsyncSession, user_id: UUID, public_url: str) -> None:
    """Email the user a new link to verify their address, in place of any earlier one. Raises
    ConflictError if the address is verified already."""
    async with session.begin():
        user = await users.get(session, user_id)
        if not await _send_verification(session, user, public_url):
            raise ConflictError("Your email address is verified already.")


async def log_in(session: AsyncSession, email: str, password: str, secret: str) -> IssuedTokens:
    async with session.begin():
        credentials = await users.find_credentials(session, email)
    # Hashing takes a noticeable fraction of a second, so it runs without holding a connection.
    password_hash = credentials[1] if credentials else None
    verified = await verify_password(password_hash, password)
    if credentials is None:
        logger.warning("Login failed: no account has the email given")
        raise AuthenticationError(LOGIN_FAILED)
    user, password_hash = credentials
    if not verified:
        logger.warning("Login failed for user %s: wrong password", user.id)
        raise AuthenticationError(LOGIN_FAILED)
    upgraded_hash = await hash_password(password) if password_needs_rehash(password_hash) else None
    async with session.begin():
        # The password may have changed while it was checked: then this login fails. A change
        # that comes later waits for this lock, then ends the sign-in this login starts.
        if await users.lock_password_hash(session, user.id) != password_hash:
            logger.warning(
                "Login failed for user %s: the password hash changed as it was checked", user.id
            )
            raise AuthenticationError(LOGIN_FAILED)
        if upgraded_hash is not None:
            await users.update_password_hash(session, user.id, upgraded_hash)
        now = datetime.now(UTC)
        sign_in_id = uuid7()
        tokens = await _issue_tokens(
            session, user.id, sign_in_id, secret, now, now + SIGN_IN_LIFETIME
        )
    logger.info("User %s logged in, starting sign-in %s", user.id, sign_in_id)
    return tokens


async def refresh(session: AsyncSession, refresh_token: str, secret: str) -> IssuedTokens:
    """Swap a refresh token for new tokens. Each refresh token works exactly once."""
    now = datetime.now(UTC)
    token_hash = hash_random_token(refresh_token)
    async with session.begin():
        family = await refresh_tokens.consume(session, token_hash, now)
        if family is not None:
            # The new token ends with the sign-in, so that refreshing never prolongs it.
            return await _issue_tokens(
                session, family.user_id, family.id, secret, now, family.ends_at
            )
        # A spent token sent again means it was copied: end every token of that sign-in. The
        # revocation must commit, so the error is raised only after the transaction.
        refused = await refresh_tokens.revoke_family_of(session, token_hash, now)
    # Only a token already exchanged shows a copy. The one a client holds when its sign-in
    # expires or is ended never was, and is refused without a line.
    if refused is not None and refused.used:
        _log_reuse(refused)
    raise AuthenticationError("The refresh token is invalid, expired or already used.")


async def sign_in_of(session: AsyncSession, refresh_token: str) -> UUID | None:
    """The sign-in a refresh token belongs to, used or not, or None if it belongs to none."""
    async with session.begin():
        return await refresh_tokens.family_of(session, hash_random_token(refresh_token))


async def log_out(session: AsyncSession, refresh_token: str) -> None:
    async with session.begin():
        token = await refresh_tokens.revoke_family_of(
            session, hash_random_token(refresh_token), datetime.now(UTC)
        )
    if token is None:
        return
    if token.used:
        # A client holds only the latest token of its sign-in, so an earlier one is a copy, or
        # raced a refresh of the client's own. The sign-in ends all the same.
        _log_reuse(token)
    else:
        logger.info("User %s logged out of sign-in %s", token.user_id, token.family_id)


async def change_password(
    session: AsyncSession, user_id: UUID, current_password: str, new_password: str
) -> None:
    """Replace the user's password, given the current one, and end every sign-in of theirs, so
    that whoever else knew the old password is signed out too."""
    async with session.begin():
        password_hash = await users.password_hash_of(session, user_id)
    # Hashing takes a noticeable fraction of a second, so it runs without holding a connection.
    if not await verify_password(password_hash, current_password):
        logger.warning("Password change refused for user %s: wrong current password", user_id)
        raise PermissionDeniedError("The current password is wrong.")
    new_hash = await hash_password(new_password)
    async with session.begin():
        # Another change may have committed while this one checked the password.
        if await users.lock_password_hash(session, user_id) != password_hash:
            logger.warning(
                "Password change refused for user %s: the password hash changed as it was checked",
                user_id,
            )
            raise PermissionDeniedError("The current password is wrong.")
        await users.update_password_hash(session, user_id, new_hash)
        await refresh_tokens.revoke_all_of(session, user_id, datetime.now(UTC))
    logger.info("User %s changed their password, ending every sign-in of theirs", user_id)


async def log_out_everywhere(session: AsyncSession, user_id: UUID) -> None:
    async with session.begin():
        await refresh_tokens.revoke_all_of(session, user_id, datetime.now(UTC))
    logger.info("User %s logged out everywhere", user_id)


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
    refresh_token = new_random_token()
    await refresh_tokens.add(
        session, user_id, family_id, hash_random_token(refresh_token), sign_in_ends_at
    )
    return IssuedTokens(
        access_token=issue_access_token(user_id, secret, now),
        refresh_token=refresh_token,
        access_token_lifetime=ACCESS_TOKEN_LIFETIME,
    )


async def _send_verification(session: AsyncSession, user: User, public_url: str) -> bool:
    """Record a new verification link for the user and queue the email that carries it, or
    return False, doing neither, if their address is verified already."""
    token = new_random_token()
    expires_at = datetime.now(UTC) + VERIFICATION_LINK_LIFETIME
    if not await users.send_verification(session, user.id, hash_random_token(token), expires_at):
        return False
    link = f"{public_url.rstrip('/')}/auth/verify-email?token={token}"
    await events.publish_verification_requested(session, user, link, expires_at)
    return True


def _log_reuse(token: StoredRefreshToken) -> None:
    logger.warning(
        "A used refresh token was sent again: sign-in %s of user %s is ended",
        token.family_id,
        token.user_id,
    )
