"""The booking service's background jobs: expiring holds and sending reminders.

A job is queued in the same transaction as the change that needs it. It runs in one transaction,
which includes any event it publishes, so a worker that stops midway neither loses the job's
work nor applies it twice.
"""

from datetime import datetime
from enum import StrEnum, auto
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.bookings.domain.bookings import Booking
from holdfast.bookings.domain.reminders import needs_reminder, reminder_time
from holdfast.bookings.repositories import bookings
from holdfast.bookings.services import events
from holdfast.messaging.jobs import Handler, Payload, enqueue


class JobKind(StrEnum):
    EXPIRE_HOLD = auto()
    SEND_REMINDER = auto()


async def schedule_hold_expiry(session: AsyncSession, booking: Booking) -> None:
    if booking.hold_expires_at is not None:
        await enqueue(session, JobKind.EXPIRE_HOLD, _payload(booking), booking.hold_expires_at)


async def schedule_reminder(session: AsyncSession, booking: Booking, now: datetime) -> None:
    """Queue the booker's reminder, unless the booking starts within REMINDER_LEAD."""
    remind_at = reminder_time(booking, now)
    if remind_at is not None:
        await enqueue(session, JobKind.SEND_REMINDER, _payload(booking), remind_at)


async def _expire_hold(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await bookings.get(
        session, UUID(payload["organisation_id"]), UUID(payload["booking_id"]), for_update=True
    )
    await bookings.save(session, booking.expire(now))


async def _send_reminder(session: AsyncSession, payload: Payload, now: datetime) -> None:
    booking = await bookings.get(
        session, UUID(payload["organisation_id"]), UUID(payload["booking_id"])
    )
    if needs_reminder(booking, now):
        await events.publish_reminder_due(session, booking)


HANDLERS: dict[str, Handler] = {
    JobKind.EXPIRE_HOLD: _expire_hold,
    JobKind.SEND_REMINDER: _send_reminder,
}


def _payload(booking: Booking) -> Payload:
    return {"organisation_id": str(booking.organisation_id), "booking_id": str(booking.id)}
