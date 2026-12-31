"""Persistence for organisations."""

from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.errors import ConflictError, NotFoundError
from holdfast.bookings.domain.organisations import Organisation, OrganisationDetails
from holdfast.bookings.domain.pagination import Page
from holdfast.bookings.repositories.integrity import (
    FOREIGN_KEY_VIOLATION,
    UNIQUE_VIOLATION,
    violation_raises,
)
from holdfast.bookings.repositories.pagination import fetch_page
from holdfast.bookings.repositories.records import MembershipRecord, OrganisationRecord


async def add(session: AsyncSession, details: OrganisationDetails, currency: str) -> Organisation:
    record = OrganisationRecord(name=details.name, slug=details.slug, currency=currency)
    session.add(record)
    with violation_raises(UNIQUE_VIOLATION, _slug_taken_error(details.slug)):
        await session.flush()
    return _to_organisation(record)


async def get(session: AsyncSession, organisation_id: UUID) -> Organisation:
    return _to_organisation(await _get_record(session, organisation_id))


async def list_page(
    session: AsyncSession, member_id: UUID, after: UUID | None, limit: int
) -> Page[Organisation]:
    """Return a page of the organisations that the user belongs to."""
    query = (
        select(OrganisationRecord)
        .join(MembershipRecord, MembershipRecord.organisation_id == OrganisationRecord.id)
        .where(MembershipRecord.user_id == member_id)
    )
    return await fetch_page(session, query, OrganisationRecord.id, after, limit, _to_organisation)


async def lock(session: AsyncSession, organisation_id: UUID) -> None:
    """Lock the organisation's row until the transaction ends, to serialise membership changes."""
    locked_id = await session.scalar(
        select(OrganisationRecord.id)
        .where(OrganisationRecord.id == organisation_id)
        .with_for_update()
    )
    if locked_id is None:
        raise NotFoundError("Organisation", organisation_id)


async def update(
    session: AsyncSession, organisation_id: UUID, details: OrganisationDetails
) -> Organisation:
    record = await _get_record(session, organisation_id)
    record.name = details.name
    record.slug = details.slug
    with violation_raises(UNIQUE_VIOLATION, _slug_taken_error(details.slug)):
        await session.flush()
    return _to_organisation(record)


async def remove(session: AsyncSession, organisation_id: UUID) -> None:
    has_locations_error = ConflictError(
        f"Organisation {organisation_id} has locations and cannot be deleted."
    )
    with violation_raises(FOREIGN_KEY_VIOLATION, has_locations_error):
        deleted_id = await session.scalar(
            delete(OrganisationRecord)
            .where(OrganisationRecord.id == organisation_id)
            .returning(OrganisationRecord.id)
        )
    if deleted_id is None:
        raise NotFoundError("Organisation", organisation_id)


async def _get_record(session: AsyncSession, organisation_id: UUID) -> OrganisationRecord:
    record = await session.get(OrganisationRecord, organisation_id)
    if record is None:
        raise NotFoundError("Organisation", organisation_id)
    return record


def _slug_taken_error(slug: str) -> ConflictError:
    return ConflictError(f"The slug {slug} is already taken.")


def _to_organisation(record: OrganisationRecord) -> Organisation:
    return Organisation(
        id=record.id,
        name=record.name,
        slug=record.slug,
        currency=record.currency,
        created_at=record.created_at,
    )
