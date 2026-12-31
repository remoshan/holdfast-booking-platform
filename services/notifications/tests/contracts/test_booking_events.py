"""The notifications service's contract with the booking service, as its consumer.

Each example holds only the fields that this service reads, and its own handlers must turn
every example into an email. The test writes the contract to pacts/, and the booking service's
tests check its events against that file.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pact import Pact, match
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.messaging.envelope import Envelope
from holdfast.notifications.handlers import build_handlers
from holdfast.notifications.mailer import Mailer

PACTS = Path(__file__).parents[4] / "pacts"
TIMESTAMP = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$"
# When the handlers run: before the example booking starts and before the example link expires,
# so that no handler skips its email.
LONG_AGO = datetime(2000, 1, 1, tzinfo=UTC)


def _envelope(message_type: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": match.uuid("01a20000-0000-7000-8000-000000000001", format="lowercase"),
        "type": message_type,
        "time": match.regex("2026-12-01T09:00:00.123456Z", regex=TIMESTAMP),
        "data": data,
    }


def _booking(**money: Any) -> dict[str, Any]:
    """Return the fields that this service reads from every booking event, plus the given ones."""
    return {
        "booking_id": match.uuid("01a20000-0000-7000-8000-000000000002", format="lowercase"),
        "recipient": match.str("ada@example.com"),
        "resource_name": match.str("Room 1"),
        "location_name": match.str("Central"),
        "address": match.str("Damrak 1, Amsterdam"),
        "timezone": match.str("Europe/Amsterdam"),
        "start": match.regex("2026-12-03T08:00:00Z", regex=TIMESTAMP),
        "end": match.regex("2026-12-03T09:30:00Z", regex=TIMESTAMP),
        **money,
    }


def _price(minor_units: int) -> dict[str, Any]:
    return {
        "price": match.int(minor_units),
        "currency": match.regex("EUR", regex=r"^[A-Z]{3}$"),
    }


EVENTS = [
    (
        "a booking confirmed event for a free booking",
        "bookings.booking_confirmed",
        _booking(**_price(0)),
    ),
    (
        "a booking confirmed event for a paid booking",
        "bookings.booking_confirmed",
        _booking(**_price(2000)),
    ),
    ("a booking cancelled event", "bookings.booking_cancelled", _booking()),
    ("a reminder due event", "bookings.reminder_due", _booking()),
    ("a payment failed event", "bookings.payment_failed", _booking(**_price(2000))),
    (
        "a refund issued event",
        "bookings.refund_issued",
        _booking(amount=match.int(2000), currency=match.regex("EUR", regex=r"^[A-Z]{3}$")),
    ),
    (
        "a verification requested event",
        "bookings.verification_requested",
        {
            "recipient": match.str("ada@example.com"),
            "link": match.regex(
                "http://127.0.0.1:8000/auth/verify-email?token=abc", regex=r"^https?://\S+$"
            ),
            "expires_at": match.regex("2026-12-03T08:00:00Z", regex=TIMESTAMP),
        },
    ),
]


def test_the_service_turns_every_booking_event_into_an_email(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pact = Pact("notifications", "bookings")
    for description, message_type, data in EVENTS:
        body = _envelope(message_type, data)
        pact.upon_receiving(description, "Async").with_body(body, "application/json")
    sent: list[str] = []
    handled: set[str] = set()

    async def keep(
        mailer: Mailer, recipient: str, subject: str, body: str, message_id: str
    ) -> None:
        sent.append(message_id)

    monkeypatch.setattr(Mailer, "send", keep)
    handlers = build_handlers(Mailer("mail.example.com", 25, "Holdfast <bookings@example.com>"))

    def handle(body: str | bytes | None, metadata: dict[str, object]) -> None:
        # Converts the body as the inbox does, then handles it as the worker does.
        payload = Envelope.model_validate_json(body or b"").model_dump(mode="json")
        asyncio.run(handlers[payload["type"]](AsyncSession(), payload, LONG_AGO))
        handled.add(payload["type"])

    errors = pact.verify(handle, "Async", raises=False)

    assert not errors, "\n".join(map(str, errors))
    assert handled == set(handlers), "every event the worker handles needs an example"
    assert len(sent) == len(EVENTS)
    # Written only after the handlers have accepted every example.
    pact.write_file(PACTS, overwrite=True)
