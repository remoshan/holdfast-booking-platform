"""Use cases for resources and their availability. Members may read; admins and owners manage."""

from datetime import UTC, date, datetime
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.availability import Availability, bookable_periods
from holdfast.bookings.domain.memberships import Role
from holdfast.bookings.domain.pagination import Page
from holdfast.bookings.domain.resources import Resource, ResourceDetails
from holdfast.bookings.repositories import bookings, locations, resources
from holdfast.bookings.services.permissions import require_membership


async def create_resource(
    session: AsyncSession,
    actor_id: UUID,
    organisation_id: UUID,
    location_id: UUID,
    details: ResourceDetails,
) -> Resource:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        await locations.get(session, organisation_id, location_id)
        return await resources.add(session, organisation_id, location_id, details)


async def list_resources(
    session: AsyncSession,
    actor_id: UUID,
    organisation_id: UUID,
    location_id: UUID,
    after: UUID | None,
    limit: int,
) -> Page[Resource]:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id)
        await locations.get(session, organisation_id, location_id)
        return await resources.list_page(session, organisation_id, location_id, after, limit)


async def get_resource(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, resource_id: UUID
) -> Resource:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id)
        return await resources.get(session, organisation_id, resource_id)


async def update_resource(
    session: AsyncSession,
    actor_id: UUID,
    organisation_id: UUID,
    resource_id: UUID,
    details: ResourceDetails,
) -> Resource:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        return await resources.update(session, organisation_id, resource_id, details)


async def delete_resource(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, resource_id: UUID
) -> None:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        await resources.remove(session, organisation_id, resource_id)


async def get_availability(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, resource_id: UUID, day: date
) -> Availability:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id)
        resource = await resources.get(session, organisation_id, resource_id)
        location = await locations.get(session, organisation_id, resource.location_id)
        opening_period = location.opening_period(day)
        booked = (
            []
            if opening_period is None
            else await bookings.list_active_periods(session, resource.id, opening_period)
        )
    free = bookable_periods(location, day, booked, now=datetime.now(UTC))
    return Availability(resource_id=resource.id, timezone=location.timezone, free=free)
