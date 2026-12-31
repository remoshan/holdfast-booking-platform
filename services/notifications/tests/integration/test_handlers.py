"""Tests of the event handlers: each event is stored and run as a job, as the worker does."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from holdfast.messaging.envelope import Envelope, sender_of
from holdfast.messaging.inbox import receive
from holdfast.messaging.jobs import run_next_job
from holdfast.notifications.handlers import build_handlers
from holdfast.notifications.mailer import Mailer
from tests.support import Json, SentEmails, Sessions, StoredJobs, booking_data

pytestmark = pytest.mark.anyio


@pytest.mark.parametrize(
    ("message_type", "extra_data", "subject", "kind"),
    [
        (
            "bookings.booking_confirmed",
            {"price": 2000, "currency": "EUR"},
            "Booking confirmed",
            "confirmed",
        ),
        ("bookings.booking_cancelled", {}, "Booking cancelled", "cancelled"),
        ("bookings.reminder_due", {}, "Reminder", "reminder"),
        (
            "bookings.payment_failed",
            {"price": 2000, "currency": "EUR"},
            "Payment failed",
            "payment_failed",
        ),
        (
            "bookings.refund_issued",
            {"amount": 2000, "currency": "EUR"},
            "Refund issued",
            "refund_issued",
        ),
    ],
)
async def test_each_booking_event_is_emailed_to_the_booker(
    sessions: Sessions,
    mailer: Mailer,
    sent_emails: SentEmails,
    stored_jobs: StoredJobs,
    message_type: str,
    extra_data: Json,
    subject: str,
    kind: str,
) -> None:
    now = datetime.now(UTC)
    booking = booking_data(start=now + timedelta(days=1)) | extra_data
    await _receive(sessions, message_type, booking, now)

    ran = await run_next_job(sessions, build_handlers(mailer), now)

    [email] = await sent_emails()
    assert ran
    assert [recipient["Address"] for recipient in email["To"]] == [booking["recipient"]]
    assert email["Subject"].startswith(f"{subject}: Room 1, ")
    assert email["MessageID"] == f"{kind}.{booking['booking_id']}@holdfast"
    assert await stored_jobs() == []


async def test_a_reminder_that_arrives_once_the_booking_has_started_is_dropped(
    sessions: Sessions, mailer: Mailer, sent_emails: SentEmails, stored_jobs: StoredJobs
) -> None:
    """An outage can delay a reminder past the start of its booking."""
    now = datetime.now(UTC)
    await _receive(sessions, "bookings.reminder_due", booking_data(start=now), now)

    ran = await run_next_job(sessions, build_handlers(mailer), now)

    assert ran
    assert await sent_emails() == []
    assert await stored_jobs() == []


async def test_a_verification_link_is_emailed_to_the_address_it_verifies(
    sessions: Sessions, mailer: Mailer, sent_emails: SentEmails, stored_jobs: StoredJobs
) -> None:
    now = datetime.now(UTC)
    message_id = await _receive(
        sessions,
        "bookings.verification_requested",
        _verification(expires_at=now + timedelta(days=2)),
        now,
    )

    ran = await run_next_job(sessions, build_handlers(mailer), now)

    [email] = await sent_emails()
    assert ran
    assert [recipient["Address"] for recipient in email["To"]] == ["bea@example.com"]
    assert email["Subject"] == "Verify your email address"
    assert email["MessageID"] == f"email_verification.{message_id}@holdfast"
    assert await stored_jobs() == []


async def test_a_verification_link_that_expired_before_it_could_be_sent_is_dropped(
    sessions: Sessions, mailer: Mailer, sent_emails: SentEmails, stored_jobs: StoredJobs
) -> None:
    """An outage can delay the email past the link's expiry. The user can request a new link."""
    now = datetime.now(UTC)
    await _receive(sessions, "bookings.verification_requested", _verification(expires_at=now), now)

    ran = await run_next_job(sessions, build_handlers(mailer), now)

    assert ran
    assert await sent_emails() == []
    assert await stored_jobs() == []


def _verification(expires_at: datetime) -> Json:
    return {
        "recipient": "bea@example.com",
        "link": "http://127.0.0.1:8000/auth/verify-email?token=abc",
        "expires_at": expires_at.isoformat(),
    }


async def _receive(sessions: Sessions, message_type: str, data: Json, now: datetime) -> UUID:
    """Store the message as the worker's consumer does, and return its id."""
    envelope = Envelope(id=uuid4(), type=message_type, time=now, data=data)
    async with sessions() as session, session.begin():
        await receive(session, envelope.model_dump_json().encode(), sender_of(message_type), now)
    return envelope.id
