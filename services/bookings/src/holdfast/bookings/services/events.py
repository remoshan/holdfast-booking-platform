"""Events that the booking service publishes.

An event is written to the outbox in the transaction of the change it reports, so it is published
if and only if that change commits. It carries all the data its receivers need, because they cannot
read this service's database.
"""

from datetime import datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.bookings import Booking
from holdfast.bookings.domain.users import User
from holdfast.bookings.repositories import locations, memberships, organisations, resources, users
from holdfast.messaging import outbox

BOOKING_CONFIRMED = "bookings.booking_confirmed"
BOOKING_CANCELLED = "bookings.booking_cancelled"
REMINDER_DUE = "bookings.reminder_due"
PAYMENT_FAILED = "bookings.payment_failed"
REFUND_ISSUED = "bookings.refund_issued"
VERIFICATION_REQUESTED = "bookings.verification_requested"


class BookingDetails(BaseModel):
    """The fields that every booking event carries."""

    booking_id: UUID
    # The booker's email address.
    recipient: str
    resource_name: str
    location_name: str
    address: str
    # The location's IANA time zone, in which emails show the times.
    timezone: str
    start: AwareDatetime
    end: AwareDatetime


class BookingConfirmed(BookingDetails):
    # In minor units of the currency; 0 for a free booking.
    price: int
    currency: str


class BookingCancelled(BookingDetails):
    pass


class ReminderDue(BookingDetails):
    pass


class PaymentFailed(BookingDetails):
    """The payment was declined: the booking is not confirmed and nothing was charged."""

    # What the booking would have cost, in minor units of the currency.
    price: int
    currency: str


class RefundIssued(BookingDetails):
    # The whole charge, in minor units of the currency.
    amount: int
    currency: str


class VerificationRequested(BaseModel):
    """A request to email a verification link to an account's address."""

    recipient: str
    link: str
    expires_at: AwareDatetime


async def publish_verification_requested(
    session: AsyncSession, user: User, link: str, expires_at: datetime
) -> None:
    requested = VerificationRequested(recipient=user.email, link=link, expires_at=expires_at)
    await outbox.publish(session, VERIFICATION_REQUESTED, requested)


async def publish_booking_confirmed(session: AsyncSession, booking: Booking) -> None:
    details = await _details(session, booking)
    if details is not None:
        currency = await _currency(session, booking)
        confirmed = BookingConfirmed(**details.model_dump(), price=booking.price, currency=currency)
        await outbox.publish(session, BOOKING_CONFIRMED, confirmed)


async def publish_payment_failed(session: AsyncSession, booking: Booking) -> None:
    details = await _details(session, booking)
    if details is not None:
        currency = await _currency(session, booking)
        failed = PaymentFailed(**details.model_dump(), price=booking.price, currency=currency)
        await outbox.publish(session, PAYMENT_FAILED, failed)


async def publish_refund_issued(session: AsyncSession, booking: Booking) -> None:
    details = await _details(session, booking)
    if details is not None:
        currency = await _currency(session, booking)
        refunded = RefundIssued(**details.model_dump(), amount=booking.price, currency=currency)
        await outbox.publish(session, REFUND_ISSUED, refunded)


async def publish_booking_cancelled(session: AsyncSession, booking: Booking) -> None:
    details = await _details(session, booking)
    if details is not None:
        await outbox.publish(session, BOOKING_CANCELLED, BookingCancelled(**details.model_dump()))


async def publish_reminder_due(session: AsyncSession, booking: Booking) -> None:
    details = await _details(session, booking)
    if details is not None:
        await outbox.publish(session, REMINDER_DUE, ReminderDue(**details.model_dump()))


async def _details(session: AsyncSession, booking: Booking) -> BookingDetails | None:
    """Return the common event fields, or None if the booker has left the organisation.

    A former member cannot see the booking, so they must not be sent its current details.
    """
    if await memberships.find(session, booking.organisation_id, booking.user_id) is None:
        return None
    resource = await resources.get(session, booking.organisation_id, booking.resource_id)
    location = await locations.get(session, booking.organisation_id, resource.location_id)
    booker = await users.get(session, booking.user_id)
    return BookingDetails(
        booking_id=booking.id,
        recipient=booker.email,
        resource_name=resource.name,
        location_name=location.name,
        address=location.address,
        timezone=location.timezone.key,
        start=booking.period.start,
        end=booking.period.end,
    )


async def _currency(session: AsyncSession, booking: Booking) -> str:
    return (await organisations.get(session, booking.organisation_id)).currency
