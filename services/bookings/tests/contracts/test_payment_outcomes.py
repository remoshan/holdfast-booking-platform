"""The booking service's contract for the payment outcomes that it receives.

The examples contain only the fields that this service reads. The test writes the contract to
pacts/, and the payments service's tests check its outcomes against that file.
"""

from pathlib import Path
from typing import Any

from pact import Pact, match

from holdfast.bookings.services import payments
from holdfast.messaging.envelope import Envelope

PACTS = Path(__file__).parents[4] / "pacts"
TIMESTAMP = r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-]\d{2}:\d{2})$"
OUTCOMES = [
    ("an outcome saying a charge succeeded", payments.CHARGE_SUCCEEDED),
    ("an outcome saying a charge was declined", payments.CHARGE_DECLINED),
    ("an outcome saying a charge was refunded", payments.CHARGE_REFUNDED),
]


def _envelope(message_type: str) -> dict[str, Any]:
    return {
        "id": match.uuid("01a20000-0000-7000-8000-000000000021", format="lowercase"),
        "type": message_type,
        "time": match.regex("2026-12-01T09:00:00.123456Z", regex=TIMESTAMP),
        "data": {
            "organisation_id": match.uuid(
                "01a20000-0000-7000-8000-000000000022", format="lowercase"
            ),
            "booking_id": match.uuid("01a20000-0000-7000-8000-000000000023", format="lowercase"),
        },
    }


def test_the_service_handles_every_outcome_the_payments_service_sends() -> None:
    pact = Pact("bookings", "payments")
    for description, message_type in OUTCOMES:
        pact.upon_receiving(description, "Async").with_body(
            _envelope(message_type), "application/json"
        )

    handled: set[str] = set()

    def handle(body: str | bytes | None, metadata: dict[str, object]) -> None:
        # The inbox reads the envelope, and each handler reads its data as an Outcome.
        envelope = Envelope.model_validate_json(body or b"")
        payments.Outcome.model_validate(envelope.data)
        handled.add(envelope.type)

    errors = pact.verify(handle, "Async", raises=False)

    assert not errors, "\n".join(map(str, errors))
    assert handled == set(payments.HANDLERS), "every outcome the worker handles needs an example"
    # Written only after every example has passed the validation.
    pact.write_file(PACTS, overwrite=True)
