"""The membership check that all use cases within an organisation share."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.errors import NotFoundError
from holdfast.bookings.domain.memberships import Membership, Role
from holdfast.bookings.repositories import memberships


async def require_membership(
    session: AsyncSession, organisation_id: UUID, user_id: UUID, minimum: Role = Role.MEMBER
) -> Membership:
    """Return the user's membership if its role is at least `minimum`.

    Raises PermissionDeniedError for a lower role. A user who is not a member gets the same
    NotFoundError as for a missing organisation, so that outsiders cannot learn which
    organisations exist.
    """
    membership = await memberships.find(session, organisation_id, user_id)
    if membership is None:
        raise NotFoundError("Organisation", organisation_id)
    membership.require(minimum)
    return membership
