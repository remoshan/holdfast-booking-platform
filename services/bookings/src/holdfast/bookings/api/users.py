"""Routes for the signed-in user's own account and bookings."""

from datetime import datetime
from uuid import UUID

from fastapi import APIRouter
from pydantic import Field

from holdfast.bookings.api.bookings import BookingResponse
from holdfast.bookings.api.dependencies import CurrentUserId, DatabaseSession
from holdfast.bookings.api.pagination import PageQuery, PageResponse, next_cursor
from holdfast.bookings.api.schemas import ResponseSchema
from holdfast.bookings.services import bookings, users

router = APIRouter(prefix="/users", tags=["users"])


class UserResponse(ResponseSchema):
    id: UUID
    email: str
    created_at: datetime
    email_verified_at: datetime | None = Field(
        description="When the address was verified; null until then. Unverified users cannot book."
    )


@router.get("/me")
async def get_current_user(actor_id: CurrentUserId, session: DatabaseSession) -> UserResponse:
    return UserResponse.model_validate(await users.get_user(session, actor_id))


@router.get("/me/bookings")
async def list_upcoming_bookings(
    page_query: PageQuery, actor_id: CurrentUserId, session: DatabaseSession
) -> PageResponse[BookingResponse]:
    """List your upcoming bookings in every organisation you belong to, soonest first.

    These are the held and confirmed bookings that have not ended.
    """
    page = await bookings.list_upcoming_bookings(
        session, actor_id, page_query.after, page_query.limit
    )
    return PageResponse(
        items=[BookingResponse.from_booking(item) for item in page.items],
        next_cursor=next_cursor(page),
    )
