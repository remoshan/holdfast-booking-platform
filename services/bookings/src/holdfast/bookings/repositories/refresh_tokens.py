"""Persistence for refresh tokens, which are stored only as hashes."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import delete, exists, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from holdfast.bookings.domain.users import RefreshTokenFamily, StoredRefreshToken
from holdfast.bookings.repositories.records import RefreshTokenRecord


async def add(
    session: AsyncSession, user_id: UUID, family_id: UUID, token_hash: str, expires_at: datetime
) -> None:
    session.add(
        RefreshTokenRecord(
            user_id=user_id, family_id=family_id, token_hash=token_hash, expires_at=expires_at
        )
    )
    await session.flush()


async def find_family_id(session: AsyncSession, token_hash: str) -> UUID | None:
    family_id: UUID | None = await session.scalar(
        select(RefreshTokenRecord.family_id).where(RefreshTokenRecord.token_hash == token_hash)
    )
    return family_id


async def consume(
    session: AsyncSession, token_hash: str, now: datetime
) -> RefreshTokenFamily | None:
    """Mark a valid token as used and return its family, or None if the token is not valid.

    A valid token is known, unused, not revoked and not expired, and its sign-in has not been
    ended. The check and the change are one UPDATE, so only one of two concurrent requests with
    the same token succeeds.
    """
    revoked_in_family = aliased(RefreshTokenRecord)
    consumed = (
        await session.execute(
            update(RefreshTokenRecord)
            .where(
                RefreshTokenRecord.token_hash == token_hash,
                RefreshTokenRecord.used_at.is_(None),
                RefreshTokenRecord.revoked_at.is_(None),
                RefreshTokenRecord.expires_at > now,
                # A refresh that commits while its sign-in is being revoked inserts a token
                # that the revoking UPDATE cannot see. The token it replaced was revoked,
                # though, so a revoked token anywhere in the family rejects the new one.
                ~exists().where(
                    revoked_in_family.family_id == RefreshTokenRecord.family_id,
                    revoked_in_family.revoked_at.is_not(None),
                ),
            )
            .values(used_at=now)
            .returning(
                RefreshTokenRecord.family_id,
                RefreshTokenRecord.user_id,
                RefreshTokenRecord.expires_at,
            )
        )
    ).one_or_none()
    if consumed is None:
        return None
    return RefreshTokenFamily(consumed.family_id, consumed.user_id, consumed.expires_at)


async def purge_ended_families(session: AsyncSession, now: datetime) -> None:
    """Delete every family whose tokens have all expired or been revoked.

    A family with a valid token keeps its used tokens as well, because the reuse of one must be
    recognised and end the sign-in.
    """
    ended_families = (
        select(RefreshTokenRecord.family_id)
        .group_by(RefreshTokenRecord.family_id)
        .having(
            func.bool_and(
                or_(
                    RefreshTokenRecord.expires_at <= now, RefreshTokenRecord.revoked_at.is_not(None)
                )
            )
        )
    )
    # The session has loaded no tokens, so there is nothing to synchronise. Fetching every
    # deleted id would cost more than the delete when the purge is large.
    await session.execute(
        delete(RefreshTokenRecord)
        .where(RefreshTokenRecord.family_id.in_(ended_families))
        .execution_options(synchronize_session=False)
    )


async def revoke_all_for_user(session: AsyncSession, user_id: UUID, now: datetime) -> None:
    """Revoke every token of the user, which ends all of their sign-ins."""
    await session.execute(
        update(RefreshTokenRecord)
        .where(RefreshTokenRecord.user_id == user_id, RefreshTokenRecord.revoked_at.is_(None))
        .values(revoked_at=now)
    )


async def revoke_family(
    session: AsyncSession, token_hash: str, now: datetime
) -> StoredRefreshToken | None:
    """Revoke the whole family of a token and return the token, or None if it is unknown."""
    token = (
        await session.execute(
            select(
                RefreshTokenRecord.family_id,
                RefreshTokenRecord.user_id,
                RefreshTokenRecord.used_at.is_not(None).label("used"),
            ).where(RefreshTokenRecord.token_hash == token_hash)
        )
    ).one_or_none()
    if token is None:
        return None
    await session.execute(
        update(RefreshTokenRecord)
        .where(
            RefreshTokenRecord.family_id == token.family_id, RefreshTokenRecord.revoked_at.is_(None)
        )
        .values(revoked_at=now)
    )
    return StoredRefreshToken(token.family_id, token.user_id, token.used)
