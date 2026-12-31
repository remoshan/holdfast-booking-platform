"""Tests of messages that are delivered more than once.

Either every message is published twice under the same id, or every message about money is
delivered again under a new id after the saga has ended. Duplicates must have no effect.
"""

import pytest

from faults import MessageTap, deliver_again, publish_twice
from invariants import assert_consistent
from system import Booker, Json, System

pytestmark = pytest.mark.anyio

# The commands and outcomes that the payment state machines must accept more than once. Booking
# events are left out: delivered under a new id, which the booking service never does, they
# would be emailed again with the same Message-ID.
MONEY_MESSAGES = {
    "bookings.charge_booking",
    "bookings.refund_booking",
    "payments.charge_succeeded",
    "payments.charge_declined",
    "payments.charge_refunded",
}
# The expected state and emails of the bookings that _paid_declined_and_refunded returns, in
# the same order.
ENDINGS = [
    (("confirmed", "paid"), ["confirmed"]),
    (("cancelled", "declined"), ["payment_failed"]),
    (("cancelled", "refunded"), ["cancelled", "confirmed", "refund_issued"]),
]


async def test_every_message_published_twice_takes_effect_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_twice(monkeypatch)

    bookings = await _paid_declined_and_refunded(system, booker)

    for booking, (ending, emails) in zip(bookings, ENDINGS, strict=True):
        assert await system.state(booking) == ending
        assert await system.emails(booking) == emails
    await assert_consistent(system)


async def test_late_duplicates_of_payment_messages_change_nothing(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    tap = MessageTap(monkeypatch)
    await _paid_declined_and_refunded(system, booker)
    before = await _snapshot(system)
    copies = [message for message in tap.published if message.type in MONEY_MESSAGES]
    assert {message.type for message in copies} == MONEY_MESSAGES

    await deliver_again(system.infrastructure.rabbitmq_url, copies)
    await system.settle()

    assert await _snapshot(system) == before
    await assert_consistent(system)


async def _paid_declined_and_refunded(system: System, booker: Booker) -> list[Json]:
    """Return a paid, a declined, and a paid and then cancelled booking, each settled."""
    paid, declined, refunded = await booker.book(), await booker.book(), await booker.book()
    await booker.pay(paid)
    await booker.pay(declined, "pm_card_declined")
    await booker.pay(refunded)
    await system.settle()
    await booker.cancel(refunded)
    await system.settle()
    return [paid, declined, refunded]


async def _snapshot(system: System) -> tuple[object, ...]:
    """Return what every service stores about the bookings, and every email sent."""
    return (
        await system.bookings(),
        await system.ledger(),
        await system.provider_charges(),
        sorted(await system.sent_emails()),
    )
