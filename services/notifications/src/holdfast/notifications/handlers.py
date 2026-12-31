"""Handles each event by sending an email.

Each handler runs as a job, so a failed send is retried. A duplicate event is dropped on
receipt and sends no second email. The email can be sent more than once if the job fails after
the mail server has accepted it: the worker or its database connection was lost, or the
server's reply came too late. All copies have the same Message-ID.
"""

from collections.abc import Callable
from datetime import datetime
from functools import partial

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.messaging.jobs import Handler, Payload
from holdfast.notifications import emails
from holdfast.notifications.events import (
    BOOKING_CANCELLED,
    BOOKING_CONFIRMED,
    PAYMENT_FAILED,
    REFUND_ISSUED,
    REMINDER_DUE,
    VERIFICATION_REQUESTED,
    BookingCancelled,
    BookingConfirmed,
    PaymentFailed,
    RefundIssued,
    ReminderDue,
    VerificationRequested,
)
from holdfast.notifications.mailer import Mailer


def build_handlers(mailer: Mailer) -> dict[str, Handler]:
    """Return the handler of each message type that the service receives."""
    return {
        BOOKING_CONFIRMED: partial(_send, mailer, BookingConfirmed, emails.booking_confirmed),
        BOOKING_CANCELLED: partial(_send, mailer, BookingCancelled, emails.booking_cancelled),
        PAYMENT_FAILED: partial(_send, mailer, PaymentFailed, emails.payment_failed),
        REFUND_ISSUED: partial(_send, mailer, RefundIssued, emails.refund_issued),
        REMINDER_DUE: partial(_send_reminder, mailer),
        VERIFICATION_REQUESTED: partial(_send_verification, mailer),
    }


async def _send[Event: BaseModel](
    mailer: Mailer,
    event_type: type[Event],
    compose: Callable[[Event], emails.Email],
    session: AsyncSession,
    payload: Payload,
    now: datetime,
) -> None:
    email = compose(event_type.model_validate(payload["data"]))
    await mailer.send(email.recipient, email.subject, email.body, email.message_id)


async def _send_reminder(
    mailer: Mailer, session: AsyncSession, payload: Payload, now: datetime
) -> None:
    event = ReminderDue.model_validate(payload["data"])
    # Skip a reminder for a booking that has already started, as after an outage.
    if now < event.start:
        email = emails.reminder(event)
        await mailer.send(email.recipient, email.subject, email.body, email.message_id)


async def _send_verification(
    mailer: Mailer, session: AsyncSession, payload: Payload, now: datetime
) -> None:
    event = VerificationRequested.model_validate(payload["data"])
    # Skip a link that has already expired, as after an outage.
    if now < event.expires_at:
        email = emails.email_verification(event, payload["id"])
        await mailer.send(email.recipient, email.subject, email.body, email.message_id)
