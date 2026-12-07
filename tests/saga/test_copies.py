"""Messages delivered more than once: every message published twice under its one id, and every
message about money delivered again under a new id long after the saga ended, once the receiver's
inbox had forgotten the first. A copy charges, refunds, settles and tells nothing more."""

import pytest

from faults import MessageTap, deliver_again, publish_twice
from invariants import assert_consistent
from system import Booker, Json, System

pytestmark = pytest.mark.anyio

MONEY_MESSAGES = {
    "bookings.charge_booking",
    "bookings.refund_booking",
    "payments.charge_succeeded",
    "payments.charge_declined",
    "payments.charge_refunded",
}
"""The commands and outcomes the saga's state machines must take more than once. A copy of a booking
event under a new id, which the booking service never sends, would be emailed again under the same
Message-ID, for mail clients to drop."""
ENDINGS = [
    (("confirmed", "paid"), ["confirmed"]),
    (("cancelled", "declined"), ["payment_failed"]),
    (("cancelled", "refunded"), ["cancelled", "confirmed", "refund_issued"]),
]


async def test_every_message_published_twice_is_acted_on_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    publish_twice(monkeypatch)

    bookings = await _paid_declined_and_refunded(system, booker)

    for booking, (ending, emails) in zip(bookings, ENDINGS, strict=True):
        assert await system.state(booking) == ending
        assert await system.emails(booking) == emails
    await assert_consistent(system)


async def test_money_messages_delivered_again_long_after_change_nothing(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    tap = MessageTap(monkeypatch)
    await _paid_declined_and_refunded(system, booker)
    before = await _everything(system)
    copies = [message for message in tap.published if message.type in MONEY_MESSAGES]
    assert {message.type for message in copies} == MONEY_MESSAGES

    await deliver_again(system.infrastructure.rabbitmq_url, copies)
    await system.settle()

    assert await _everything(system) == before
    await assert_consistent(system)


async def _paid_declined_and_refunded(system: System, booker: Booker) -> list[Json]:
    """A booking paid for, one whose card was declined, and one paid for and then cancelled, each
    through to its end."""
    paid, declined, refunded = await booker.book(), await booker.book(), await booker.book()
    await booker.pay(paid)
    await booker.pay(declined, "pm_card_declined")
    await booker.pay(refunded)
    await system.settle()
    await booker.cancel(refunded)
    await system.settle()
    return [paid, declined, refunded]


async def _everything(system: System) -> tuple[object, ...]:
    """What every service holds about every booking, and every email sent."""
    return (
        await system.bookings(),
        await system.ledger(),
        await system.provider_books(),
        sorted(await system.sent_emails()),
    )
