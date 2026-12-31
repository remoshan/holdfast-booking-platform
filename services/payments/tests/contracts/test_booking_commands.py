"""The payments service's contract with the booking service, as the consumer of its commands.

Each example holds only the fields that this service reads, and must pass the validation of its
handler. The test writes the contract to pacts/, and the booking service's tests check its
commands against that file.
"""

from pathlib import Path
from typing import Any

from pact import Pact, match
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import async_sessionmaker

from holdfast.messaging.envelope import Envelope
from holdfast.payments.handlers import build_handlers
from holdfast.payments.messages import CHARGE_BOOKING, REFUND_BOOKING, ChargeBooking, RefundBooking
from holdfast.payments.provider import Provider

PACTS = Path(__file__).parents[4] / "pacts"
TIMESTAMP = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$"
MODELS: dict[str, type[BaseModel]] = {CHARGE_BOOKING: ChargeBooking, REFUND_BOOKING: RefundBooking}


def _envelope(message_type: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": match.uuid("01a20000-0000-7000-8000-000000000011", format="lowercase"),
        "type": message_type,
        "time": match.regex("2026-12-01T09:00:00.123456Z", regex=TIMESTAMP),
        "data": data,
    }


def _booking() -> dict[str, Any]:
    return {
        "organisation_id": match.uuid("01a20000-0000-7000-8000-000000000012", format="lowercase"),
        "booking_id": match.uuid("01a20000-0000-7000-8000-000000000013", format="lowercase"),
    }


def test_the_service_handles_every_command_the_booking_service_sends() -> None:
    pact = Pact("payments", "bookings")
    charge = _booking() | {
        "amount": match.int(2000),
        "currency": match.regex("EUR", regex=r"^[A-Z]{3}$"),
        "payment_method": match.str("pm_card_ok"),
    }
    pact.upon_receiving("a command to charge a booking", "Async").with_body(
        _envelope(CHARGE_BOOKING, charge), "application/json"
    )
    pact.upon_receiving("a command to refund a booking", "Async").with_body(
        _envelope(REFUND_BOOKING, _booking()), "application/json"
    )
    handlers = build_handlers(Provider(async_sessionmaker()))
    handled: set[str] = set()

    def handle(body: str | bytes | None, metadata: dict[str, object]) -> None:
        # Each handler validates its command like this before it calls the provider.
        envelope = Envelope.model_validate_json(body or b"")
        MODELS[envelope.type].model_validate(envelope.data)
        handled.add(envelope.type)

    errors = pact.verify(handle, "Async", raises=False)

    assert not errors, "\n".join(map(str, errors))
    assert handled == set(handlers), "every command the worker handles needs an example"
    # Written only after every example has passed the validation.
    pact.write_file(PACTS, overwrite=True)
