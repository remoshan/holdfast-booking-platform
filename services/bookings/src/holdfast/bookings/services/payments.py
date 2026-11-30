"""The booking service's side of paying: the commands it sends the payments service, and what it
does with each outcome that comes back.

The booking service orchestrates the payment (ADR-0017). It decides every step from the booking's
status and hold, under the booking's row lock, where an expiry or a cancellation races each outcome;
the payments service carries each step out and reports. Each outcome is handled in one transaction:
the booking's new state, its reminder, its event for the booker and any refund it calls for commit
together, or not at all. A copy of an outcome finds the payment already settled and changes nothing.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.bookings import Booking, BookingStatus, PaymentStatus
from holdfast.bookings.repositories import bookings, organisations
from holdfast.bookings.services import events, jobs
from holdfast.messaging import outbox
from holdfast.messaging.jobs import Handler, Payload

CHARGE_BOOKING = "bookings.charge_booking"
REFUND_BOOKING = "bookings.refund_booking"
CHARGE_SUCCEEDED = "payments.charge_succeeded"
CHARGE_DECLINED = "payments.charge_declined"
CHARGE_REFUNDED = "payments.charge_refunded"


class ChargeBooking(BaseModel):
    organisation_id: UUID
    booking_id: UUID
    amount: int
    """The booking's price, in minor units of the currency."""
    currency: str
    payment_method: str


class RefundBooking(BaseModel):
    """Refund the whole of the booking's charge."""

    organisation_id: UUID
    booking_id: UUID


class Outcome(BaseModel):
    """What every reply carries, as this service reads it. The organisation's id comes back so that
    the booking is found, as every booking is, within its organisation."""

    organisation_id: UUID
    booking_id: UUID


async def request_charge(session: AsyncSession, booking: Booking, payment_method: str) -> None:
    """Ask for the booking to be charged its price, once its transaction commits."""
    organisation = await organisations.get(session, booking.organisation_id)
    command = ChargeBooking(
        organisation_id=booking.organisation_id,
        booking_id=booking.id,
        amount=booking.price,
        currency=organisation.currency,
        payment_method=payment_method,
    )
    await outbox.publish(session, CHARGE_BOOKING, command)


async def request_refund(session: AsyncSession, booking: Booking) -> None:
    """Ask for the booking's charge to be refunded in full, once its transaction commits."""
    command = RefundBooking(organisation_id=booking.organisation_id, booking_id=booking.id)
    await outbox.publish(session, REFUND_BOOKING, command)


async def _charge_succeeded(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await _locked(session, payload)
    settled = booking.charge_succeeded(now)
    if settled is booking:
        return  # a copy
    await bookings.save(session, settled)
    if settled.payment_status is PaymentStatus.PAID:
        await jobs.schedule_reminder(session, settled, now)
        await events.publish_confirmed(session, settled)
    else:
        await request_refund(session, settled)


async def _charge_declined(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await _locked(session, payload)
    settled = booking.charge_declined(now)
    if settled is booking:
        return  # a copy
    await bookings.save(session, settled)
    # A booker who cancelled while the charge was in flight was told so then.
    if booking.status is not BookingStatus.CANCELLED:
        await events.publish_payment_failed(session, settled)


async def _charge_refunded(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await _locked(session, payload)
    settled = booking.charge_refunded()
    if settled is booking:
        return  # a copy
    await bookings.save(session, settled)
    await events.publish_refund_issued(session, settled)


async def _locked(session: AsyncSession, payload: Payload) -> Booking:
    """The booking an outcome settles, locked, so that an expiry or a cancellation waits for it."""
    outcome = Outcome.model_validate(payload["data"])
    return await bookings.get(session, outcome.organisation_id, outcome.booking_id, for_update=True)


HANDLERS: dict[str, Handler] = {
    CHARGE_SUCCEEDED: _charge_succeeded,
    CHARGE_DECLINED: _charge_declined,
    CHARGE_REFUNDED: _charge_refunded,
}
"""What the worker runs for each outcome the payments service sends back."""
