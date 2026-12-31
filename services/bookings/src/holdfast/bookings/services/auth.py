"""Use cases for accounts, email verification, passwords and sign-ins.

Security events are logged here. Log lines identify users and sign-ins by id, never by email
address or password, and the API adds the client's address to each.
"""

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

# The same for every failed login, so that it never reveals whether an account has the email.
LOGIN_FAILED = "The email or password is incorrect."

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class IssuedTokens:
    access_token: str
    refresh_token: str
    access_token_lifetime: timedelta


async def register(session: AsyncSession, email: str, password: str, public_url: str) -> User:
    """Create an account and queue an email with its verification link.

    The account cannot book until the link is opened. Raises ConflictError if another account has
    the email address.
    """
    password_hash = await hash_password(password)
    async with session.begin():
        user = await users.add(session, email, password_hash)
        await _send_verification(session, user, public_url)
    logger.info("User %s registered", user.id)
    return user


async def verify_email(session: AsyncSession, token: str) -> None:
    """Verify the email address that the token's link was sent to.

    Opening a link again has no effect. Raises AuthenticationError if the link is unknown, was
    replaced by a later one, or expired before it was first opened.
    """
    now = datetime.now(UTC)
    async with session.begin():
        verified = await users.verify_email(session, hash_random_token(token), now)
    if verified is None:
        raise AuthenticationError(
            "This link is invalid or has expired. Log in and ask for a new one at "
            "POST /auth/verification-email."
        )
    user_id, verified_at = verified
    # Opening a link again returns the original time, so only the first opening is logged.
    if verified_at == now:
        logger.info("User %s verified their email address", user_id)


async def send_verification_email(session: AsyncSession, user_id: UUID, public_url: str) -> None:
    """Email the user a new verification link, which replaces any earlier one.

    Raises ConflictError if the address is already verified.
    """
    async with session.begin():
        user = await users.get(session, user_id)
        if not await _send_verification(session, user, public_url):
            raise ConflictError("Your email address is already verified.")


async def log_in(session: AsyncSession, email: str, password: str, secret: str) -> IssuedTokens:
    async with session.begin():
        credentials = await users.find_credentials(session, email)
    # Password hashing is slow by design, so it runs without holding a database connection.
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
        # Fail if the password changed during the check. A later change waits for this lock and then
        # ends the sign-in created here, so no sign-in outlives the old password.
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
    """Exchange a refresh token for new tokens.

    Raises AuthenticationError if the token is unknown, used, revoked or expired. A token works
    once: sending a used one again ends its sign-in.
    """
    now = datetime.now(UTC)
    token_hash = hash_random_token(refresh_token)
    async with session.begin():
        family = await refresh_tokens.consume(session, token_hash, now)
        if family is not None:
            # The new token expires with the sign-in, so refreshing never extends the sign-in.
            return await _issue_tokens(
                session, family.user_id, family.id, secret, now, family.ends_at
            )
        # A used token sent again was probably copied, so revoke every token of its sign-in. The
        # error is raised after the transaction, because raising it here would roll back the
        # revocation.
        refused = await refresh_tokens.revoke_family(session, token_hash, now)
    # Only a used token indicates a copy. An unused one was refused because its sign-in had expired
    # or ended, which is not a security event.
    if refused is not None and refused.used:
        _log_token_reuse(refused)
    raise AuthenticationError("The refresh token is invalid, expired or already used.")


async def find_sign_in_id(session: AsyncSession, refresh_token: str) -> UUID | None:
    """Return the id of the sign-in that the token belongs to, or None if the token is unknown.

    The token may be used, revoked or expired.
    """
    async with session.begin():
        return await refresh_tokens.find_family_id(session, hash_random_token(refresh_token))


async def log_out(session: AsyncSession, refresh_token: str) -> None:
    async with session.begin():
        token = await refresh_tokens.revoke_family(
            session, hash_random_token(refresh_token), datetime.now(UTC)
        )
    if token is None:
        return
    if token.used:
        # Clients keep only their latest token, so a used one was copied, or this request raced the
        # client's own refresh. The sign-in has been ended in either case.
        _log_token_reuse(token)
    else:
        logger.info("User %s logged out of sign-in %s", token.user_id, token.family_id)


async def change_password(
    session: AsyncSession, user_id: UUID, current_password: str, new_password: str
) -> None:
    """Change the user's password and end all their sign-ins.

    This also signs out anyone else who knew the old password. Raises PermissionDeniedError if the
    current password is wrong or changes during the check.
    """
    async with session.begin():
        password_hash = await users.get_password_hash(session, user_id)
    # Password hashing is slow by design, so it runs without holding a database connection.
    if not await verify_password(password_hash, current_password):
        logger.warning("Password change refused for user %s: wrong current password", user_id)
        raise PermissionDeniedError("The current password is incorrect.")
    new_hash = await hash_password(new_password)
    async with session.begin():
        # Another password change may have committed during the check.
        if await users.lock_password_hash(session, user_id) != password_hash:
            logger.warning(
                "Password change refused for user %s: the password hash changed as it was checked",
                user_id,
            )
            raise PermissionDeniedError("The current password is incorrect.")
        await users.update_password_hash(session, user_id, new_hash)
        await refresh_tokens.revoke_all_for_user(session, user_id, datetime.now(UTC))
    logger.info("User %s changed their password; all of their sign-ins were ended", user_id)


async def log_out_everywhere(session: AsyncSession, user_id: UUID) -> None:
    async with session.begin():
        await refresh_tokens.revoke_all_for_user(session, user_id, datetime.now(UTC))
    logger.info("User %s logged out everywhere", user_id)


async def purge_ended_sign_ins(session: AsyncSession) -> None:
    """Delete the refresh tokens of sign-ins that have expired or been ended."""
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
    """Store a new verification link and queue its email, or return False if already verified."""
    token = new_random_token()
    expires_at = datetime.now(UTC) + VERIFICATION_LINK_LIFETIME
    if not await users.replace_verification_token(
        session, user.id, hash_random_token(token), expires_at
    ):
        return False
    link = f"{public_url.rstrip('/')}/auth/verify-email?token={token}"
    await events.publish_verification_requested(session, user, link, expires_at)
    return True


def _log_token_reuse(token: StoredRefreshToken) -> None:
    logger.warning(
        "A used refresh token was sent again: sign-in %s of user %s is ended",
        token.family_id,
        token.user_id,
    )
