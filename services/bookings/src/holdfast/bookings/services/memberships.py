"""Use cases for an organisation's members."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.errors import ConflictError
from holdfast.bookings.domain.memberships import Membership, Role
from holdfast.bookings.domain.pagination import Page
from holdfast.bookings.repositories import memberships, organisations, users
from holdfast.bookings.services.permissions import require_membership


async def list_members(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, after: UUID | None, limit: int
) -> Page[Membership]:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        return await memberships.list_page(session, organisation_id, after, limit)


async def get_member(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, user_id: UUID
) -> Membership:
    async with session.begin():
        await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        return await memberships.get(session, organisation_id, user_id)


async def add_member(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, email: str, role: Role
) -> Membership:
    async with session.begin():
        actor = await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        actor.require_can_manage(role)
        user = await users.get_by_email(session, email)
        return await memberships.add(session, organisation_id, user, role)


async def change_role(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, user_id: UUID, role: Role
) -> Membership:
    async with session.begin():
        await organisations.lock(session, organisation_id)
        actor = await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        member = await memberships.get(session, organisation_id, user_id)
        actor.require_can_manage(member.role)
        actor.require_can_manage(role)
        if member.role is Role.OWNER and role is not Role.OWNER:
            await _require_another_owner(session, organisation_id)
        return await memberships.change_role(session, organisation_id, user_id, role)


async def remove_member(
    session: AsyncSession, actor_id: UUID, organisation_id: UUID, user_id: UUID
) -> None:
    async with session.begin():
        await organisations.lock(session, organisation_id)
        actor = await require_membership(session, organisation_id, actor_id, Role.ADMIN)
        member = await memberships.get(session, organisation_id, user_id)
        actor.require_can_manage(member.role)
        if member.role is Role.OWNER:
            await _require_another_owner(session, organisation_id)
        await memberships.remove(session, organisation_id, user_id)


async def leave_organisation(session: AsyncSession, actor_id: UUID, organisation_id: UUID) -> None:
    """End the caller's membership. Their bookings are kept, as when a member is removed.

    Raises ConflictError if the caller is the last owner.
    """
    async with session.begin():
        # Lock before reading the role: a stale role could let the last owner leave.
        await organisations.lock(session, organisation_id)
        actor = await require_membership(session, organisation_id, actor_id)
        if actor.role is Role.OWNER:
            await _require_another_owner(session, organisation_id)
        await memberships.remove(session, organisation_id, actor_id)


async def _require_another_owner(session: AsyncSession, organisation_id: UUID) -> None:
    """Raise ConflictError if the organisation has only one owner.

    Callers must lock the organisation before they read any membership. Otherwise two owners who
    step down concurrently could both pass this check.
    """
    if await memberships.count_owners(session, organisation_id) <= 1:
        raise ConflictError("An organisation must keep at least one owner.")
