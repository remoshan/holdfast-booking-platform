"""Routes for booking a resource, and for listing, paying for and cancelling bookings."""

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

IdempotencyKey = Annotated[
    str | None,
    Header(
        alias="Idempotency-Key",
        min_length=1,
        max_length=255,
        description=(
            "A unique value, such as a UUID, that makes retries safe: repeating the key returns "
            "the booking the first request made instead of booking again."
        ),
    ),
]

# One day inside datetime's range, so that converting to UTC or to a location's time zone cannot
# overflow.
_EARLIEST = datetime.min.replace(tzinfo=UTC) + timedelta(days=1)
_LATEST = datetime.max.replace(tzinfo=UTC) - timedelta(days=1)


class BookingRequest(RequestSchema):
    start: AwareDatetime
    end: AwareDatetime

    @model_validator(mode="after")
    def check_period(self) -> Self:
        if self.end <= self.start:
            raise ValueError("end must be later than start.")
        if self.start < _EARLIEST or self.end > _LATEST:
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
        description="When the hold expires; null for a free booking."
    )
    payment_status: PaymentStatus | None = Field(
        description=(
            "The state of the payment: charging until its outcome arrives, then paid or declined."
            " A charge that is returned is refunding, then refunded. Null until the booking is"
            " paid for, and always null for a free booking."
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
            "Payment method token issued by the payment provider's checkout; card details never"
            " reach Holdfast. With the simulated provider, pm_card_ok is charged, pm_card_declined"
            " is declined, and pm_card_slow is charged but times out on the first attempt."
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
    """Book the resource for yourself.

    A free booking is confirmed immediately. Any other is held for 10 minutes, and expires
    unless it is paid for in that time. Responds with 403 (email-not-verified) until you have
    verified your email address. Rate limited per user: excess requests get 429 with a
    Retry-After header.
    """
    await rate_limits.enforce(rate_limiter, rate_limits.BOOKING_PER_USER, str(actor_id))
    booking = await service.book_resource(
        session, actor_id, organisation_id, resource_id, body.to_period(), idempotency_key
    )
    _record_booking_id(booking)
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
    """Pay for a held booking before its hold expires.

    The charge runs in the background; poll the URL in the Location header for the outcome. The
    booking is confirmed if the charge succeeds, and cancelled if it is declined. If the hold
    expires or the booking is cancelled first, a successful charge is refunded in full. Paying
    again returns the booking as it is and charges nothing.
    """
    booking = await service.pay_for_booking(
        session, actor_id, organisation_id, booking_id, body.payment_method
    )
    _record_booking_id(booking)
    response.headers["Location"] = str(
        request.url_for("get_booking", organisation_id=organisation_id, booking_id=booking.id)
    )
    return BookingResponse.from_booking(booking)


@router.post("/bookings/{booking_id}/cancel")
async def cancel_booking(
    organisation_id: UUID, booking_id: UUID, actor_id: CurrentUserId, session: DatabaseSession
) -> BookingResponse:
    """Cancel a booking that has not started.

    A paid booking is refunded in full: its payment_status is refunding until the refund has been
    made, then refunded. Cancelling a booking that is already cancelled or expired returns it
    unchanged.
    """
    booking = await service.cancel_booking(session, actor_id, organisation_id, booking_id)
    _record_booking_id(booking)
    return BookingResponse.from_booking(booking)


def _record_booking_id(booking: Booking) -> None:
    """Record the booking's id on the request's span and in the log.

    A search for the id then finds every trace that belongs to the booking, including the jobs and
    messages that its requests caused.
    """
    trace.get_current_span().set_attribute("holdfast.booking.id", str(booking.id))
    logger.info("Booking %s is %s", booking.id, booking.status)
