"""The booking service's side of the payment saga.

The booking service orchestrates: it sends commands to the payments service, and handles each
outcome in one transaction under the booking's row lock, which serialises it with expiry and
cancellation. The booking's new state, its reminder, its event and any refund command commit
together. A duplicate outcome finds the payment already settled and changes nothing.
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
    # The booking's price, in minor units of the currency.
    amount: int
    currency: str
    payment_method: str


class RefundBooking(BaseModel):
    """Refund the booking's whole charge."""

    organisation_id: UUID
    booking_id: UUID


class Outcome(BaseModel):
    """The data that every payment outcome carries.

    The booking service looks the booking up within its organisation, so it needs both ids.
    """

    organisation_id: UUID
    booking_id: UUID


async def request_charge(session: AsyncSession, booking: Booking, payment_method: str) -> None:
    """Send a command to charge the booking's price once the caller's transaction commits."""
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
    """Send a command to refund the whole charge once the caller's transaction commits."""
    command = RefundBooking(organisation_id=booking.organisation_id, booking_id=booking.id)
    await outbox.publish(session, REFUND_BOOKING, command)


async def _charge_succeeded(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await _lock_booking(session, payload)
    settled = booking.charge_succeeded(now)
    if settled is booking:
        return  # Duplicate outcome: the payment is already settled.
    await bookings.save(session, settled)
    if settled.payment_status is PaymentStatus.PAID:
        await jobs.schedule_reminder(session, settled, now)
        await events.publish_booking_confirmed(session, settled)
    else:
        await request_refund(session, settled)


async def _charge_declined(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await _lock_booking(session, payload)
    settled = booking.charge_declined(now)
    if settled is booking:
        return  # Duplicate outcome: the payment is already settled.
    await bookings.save(session, settled)
    # A booking cancelled while the charge was in flight has already published its cancellation.
    if booking.status is not BookingStatus.CANCELLED:
        await events.publish_payment_failed(session, settled)


async def _charge_refunded(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await _lock_booking(session, payload)
    settled = booking.charge_refunded()
    if settled is booking:
        return  # Duplicate outcome: the payment is already settled.
    await bookings.save(session, settled)
    await events.publish_refund_issued(session, settled)


async def _lock_booking(session: AsyncSession, payload: Payload) -> Booking:
    """Return the outcome's booking, locked so that a concurrent expiry or cancellation waits."""
    outcome = Outcome.model_validate(payload["data"])
    return await bookings.get(session, outcome.organisation_id, outcome.booking_id, for_update=True)


HANDLERS: dict[str, Handler] = {
    CHARGE_SUCCEEDED: _charge_succeeded,
    CHARGE_DECLINED: _charge_declined,
    CHARGE_REFUNDED: _charge_refunded,
}
