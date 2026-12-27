"""Bookings: claims on a resource for a period of time."""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Self
from uuid import UUID

from fastapi import APIRouter, Header, Request, Response, status
from opentelemetry import trace
from pydantic import AwareDatetime, Field, model_validator

from holdfast.bookings.api import rate_limits
from holdfast.bookings.api.dependencies import AppRateLimiter, CurrentUserId, DatabaseSession
from holdfast.bookings.api.pagination import PageQuery, PageResponse, next_cursor
from holdfast.bookings.api.schemas import RequestSchema, ResponseSchema
from holdfast.bookings.domain.bookings import Booking, BookingStatus, PaymentStatus
from holdfast.bookings.domain.periods import Period
from holdfast.bookings.services import bookings as service

router = APIRouter(prefix="/organisations/{organisation_id}", tags=["bookings"])
logger = logging.getLogger(__name__)

BOOKING_ID = "holdfast.booking.id"
"""The span attribute that names the booking a request made, paid for or cancelled."""

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=255,
        description=(
            "A unique value, such as a UUID, that makes retrying safe: a request that repeats "
            "the key gets the booking the first request made instead of booking again."
        ),
    ),
]


# Every instant a day or more inside the calendar's ends can be placed in UTC, and in any time
# zone a location has, none of which is a day away from UTC; nearer the ends, one cannot.
_EARLIEST = datetime.min.replace(tzinfo=UTC) + timedelta(days=1)
_LATEST = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)


class BookingRequest(RequestSchema):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def check_period(self) -> Self:
        if self.end <= self.start:
            raise ValueError("end must be later than start.")
        try:
            period = self.to_period()
        except OverflowError:
            period = None
        if period is None or period.start < _EARLIEST or period.end > _LATEST:
            raise ValueError("start and end must fall between 0001-01-02 and 9999-12-30, in UTC.")
        return self

    def to_period(self) -> Period:
        return Period(self.start.astimezone(UTC), self.end.astimezone(UTC))


class BookingResponse(ResponseSchema):
    id: UUID
    organisation_id: UUID
    resource_id: UUID
    user_id: UUID
    start: datetime
    end: datetime
    status: BookingStatus
    price: int = Field(description="In minor units of the organisation's currency.")
    hold_expires_at: datetime | None = Field(
        description="When the hold on a booking that costs something runs out; null if free."
    )
    payment_status: PaymentStatus | None = Field(
        description=(
            "Where the booking's payment stands: charging until its outcome arrives, then paid,"
            " declined, or refunding and refunded. Null until someone pays, and always for a"
            " free booking."
        )
    )
    created_at: datetime

    @classmethod
    def from_booking(cls, booking: Booking) -> Self:
        return cls(
            id=booking.id,
            organisation_id=booking.organisation_id,
            resource_id=booking.resource_id,
            user_id=booking.user_id,
            start=booking.period.start,
            end=booking.period.end,
            status=booking.status,
            price=booking.price,
            hold_expires_at=booking.hold_expires_at,
            payment_status=booking.payment_status,
            created_at=booking.created_at,
        )


class PaymentRequest(RequestSchema):
    payment_method: str = Field(
        min_length=1,
        max_length=255,
        pattern=r"^[A-Za-z0-9_]+$",
        description=(
            "The token the payment provider's checkout gave whoever pays. Card details never reach"
            " Holdfast. The simulated provider charges pm_card_ok and declines pm_card_declined;"
            " pm_card_slow is charged, but answers too late the first time."
        ),
    )


@router.post("/resources/{resource_id}/bookings", status_code=status.HTTP_201_CREATED)
async def book_resource(
    organisation_id: UUID,
    resource_id: UUID,
    body: BookingRequest,
    actor_id: CurrentUserId,
    session: DatabaseSession,
    rate_limiter: AppRateLimiter,
    request: Request,
    response: Response,
    idempotency_key: IdempotencyKey = None,
) -> BookingResponse:
    """Book the resource for the caller. A booking that costs something is held for 10 minutes
    and must be paid for within them, or it expires and frees the slot. A booker whose email
    address is not verified yet is refused with 403 (email-not-verified); POST
    /auth/verification-email sends them a new link. Too many booking requests by one user are
    refused with 429 until the seconds in Retry-After have passed."""
    await rate_limits.stay_within(rate_limiter, rate_limits.BOOKING_PER_USER, str(actor_id))
    booking = await service.book_resource(
        session, actor_id, organisation_id, resource_id, body.to_period(), idempotency_key
    )
    _name_the_booking(booking)
    response.headers["Location"] = str(
        request.url_for("get_booking", organisation_id=organisation_id, booking_id=booking.id)
    )
    return BookingResponse.from_booking(booking)


@router.get("/resources/{resource_id}/bookings")
async def list_bookings(
    organisation_id: UUID,
    resource_id: UUID,
    page_query: PageQuery,
    actor_id: CurrentUserId,
    session: DatabaseSession,
) -> PageResponse[BookingResponse]:
    """List the resource's bookings: all of them for admins and owners, otherwise your own."""
    page = await service.list_bookings(
        session, actor_id, organisation_id, resource_id, page_query.after, page_query.limit
    )
    return PageResponse(
        items=[BookingResponse.from_booking(item) for item in page.items],
        next_cursor=next_cursor(page),
    )


@router.get("/bookings/{booking_id}")
async def get_booking(
    organisation_id: UUID, booking_id: UUID, actor_id: CurrentUserId, session: DatabaseSession
) -> BookingResponse:
    booking = await service.get_booking(session, actor_id, organisation_id, booking_id)
    return BookingResponse.from_booking(booking)


@router.post("/bookings/{booking_id}/pay", status_code=status.HTTP_202_ACCEPTED)
async def pay_for_booking(
    organisation_id: UUID,
    booking_id: UUID,
    body: PaymentRequest,
    actor_id: CurrentUserId,
    session: DatabaseSession,
    request: Request,
    response: Response,
) -> BookingResponse:
    """Pay for a held booking before its hold runs out. The charge runs in the background: the
    booking is confirmed once it succeeds, or cancelled if it is declined, or expired if its hold
    ran out meanwhile. A charge whose success arrives after the hold ran out, or after the booking
    was cancelled, is refunded in full. Follow the Location header to see the outcome. Paying again
    returns the booking as it is now, and charges nothing more."""
    booking = await service.pay_for_booking(
        session, actor_id, organisation_id, booking_id, body.payment_method
    )
    _name_the_booking(booking)
    response.headers["Location"] = str(
        request.url_for("get_booking", organisation_id=organisation_id, booking_id=booking.id)
    )
    return BookingResponse.from_booking(booking)


@router.post("/bookings/{booking_id}/cancel")
async def cancel_booking(
    organisation_id: UUID, booking_id: UUID, actor_id: CurrentUserId, session: DatabaseSession
) -> BookingResponse:
    """Cancel a booking that has not started. A paid booking is refunded in full: it comes back with
    payment_status refunding, which becomes refunded once the payments service has made the refund.
    Cancelling a booking that is already cancelled or expired returns it unchanged."""
    booking = await service.cancel_booking(session, actor_id, organisation_id, booking_id)
    _name_the_booking(booking)
    return BookingResponse.from_booking(booking)


def _name_the_booking(booking: Booking) -> None:
    """Name the booking on the request's span and in its log, so that every trace and log line
    the booking set off can be found by its id: its making, its payment and its cancellation,
    with all they queued and sent."""
    trace.get_current_span().set_attribute(BOOKING_ID, str(booking.id))
    logger.info("Booking %s is %s", booking.id, booking.status)
