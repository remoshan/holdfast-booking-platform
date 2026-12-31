"""Persistence for users."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.errors import ConflictError, NotFoundError
from holdfast.bookings.domain.users import User
from holdfast.bookings.repositories.integrity import UNIQUE_VIOLATION, violation_raises
from holdfast.bookings.repositories.records import UserRecord


async def add(session: AsyncSession, email: str, password_hash: str) -> User:
    record = UserRecord(email=email, password_hash=password_hash)
    session.add(record)
    with violation_raises(UNIQUE_VIOLATION, ConflictError(f"The email {email} is already in use.")):
        await session.flush()
    return _to_user(record)


async def get(session: AsyncSession, user_id: UUID) -> User:
    record = await session.get(UserRecord, user_id)
    if record is None:
        raise NotFoundError("User", user_id)
    return _to_user(record)


async def get_by_email(session: AsyncSession, email: str) -> User:
    record = await session.scalar(select(UserRecord).where(UserRecord.email == email))
    if record is None:
        raise NotFoundError("User", email)
    return _to_user(record)


async def find_credentials(session: AsyncSession, email: str) -> tuple[User, str] | None:
    """Return the user with this email and their password hash, or None if there is none."""
    record = await session.scalar(select(UserRecord).where(UserRecord.email == email))
    return None if record is None else (_to_user(record), record.password_hash)


async def get_password_hash(session: AsyncSession, user_id: UUID) -> str:
    password_hash: str | None = await session.scalar(
        select(UserRecord.password_hash).where(UserRecord.id == user_id)
    )
    if password_hash is None:
        raise NotFoundError("User", user_id)
    return password_hash


async def lock_password_hash(session: AsyncSession, user_id: UUID) -> str | None:
    """Lock the user's row until the transaction ends and return the password hash.

    Another login or password change of the user waits for the lock. Inserting a row that
    refers to the user, such as a booking, does not. Returns None if the user does not exist.
    """
    password_hash: str | None = await session.scalar(
        select(UserRecord.password_hash)
        .where(UserRecord.id == user_id)
        .with_for_update(key_share=True)
    )
    return password_hash


async def update_password_hash(session: AsyncSession, user_id: UUID, password_hash: str) -> None:
    await session.execute(
        update(UserRecord).where(UserRecord.id == user_id).values(password_hash=password_hash)
    )


async def replace_verification_token(
    session: AsyncSession, user_id: UUID, token_hash: str, expires_at: datetime
) -> bool:
    """Store the token of a new verification link, which invalidates any earlier link.

    Returns False and stores nothing if the address is already verified.
    """
    updated_id = await session.scalar(
        update(UserRecord)
        .where(UserRecord.id == user_id, UserRecord.email_verified_at.is_(None))
        .values(verification_token_hash=token_hash, verification_token_expires_at=expires_at)
        .returning(UserRecord.id)
    )
    return updated_id is not None


async def verify_email(
    session: AsyncSession, token_hash: str, now: datetime
) -> tuple[UUID, datetime] | None:
    """Verify the address that a link was sent to. Return the user's id and the verification time.

    Returns None if the link is unknown, replaced by a later one, or expired before it was first
    opened. Opening a link again returns the original time, even after the link has expired.
    """
    verified = (
        await session.execute(
            update(UserRecord)
            .where(
                UserRecord.verification_token_hash == token_hash,
                or_(
                    UserRecord.verification_token_expires_at > now,
                    UserRecord.email_verified_at.is_not(None),
                ),
            )
            .values(email_verified_at=func.coalesce(UserRecord.email_verified_at, now))
            .returning(UserRecord.id, UserRecord.email_verified_at)
        )
    ).one_or_none()
    return None if verified is None else (verified.id, verified.email_verified_at)


def _to_user(record: UserRecord) -> User:
    return User(
        id=record.id,
        email=record.email,
        created_at=record.created_at,
        email_verified_at=record.email_verified_at,
    )
