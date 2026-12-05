"""The saga end to end, through the three services and RabbitMQ: a payment, a decline and a refund,
and a charge still in flight when the hold runs out or the booker cancels. Each ends with the
services agreeing on what the booking became, what money moved and what its booker was told."""

import pytest

from faults import Gate, ProviderFaults
from invariants import assert_consistent
from system import Booker, System

pytestmark = pytest.mark.anyio


async def test_a_paid_booking_is_confirmed(system: System, booker: Booker) -> None:
    booking = await booker.book()

    await booker.pay(booking)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_a_declined_card_frees_the_slot_and_tells_the_booker(
    system: System, booker: Booker
) -> None:
    booking = await booker.book()

    await booker.pay(booking, "pm_card_declined")
    await system.settle()

    assert await system.state(booking) == ("cancelled", "declined")
    assert await system.emails(booking) == ["payment_failed"]
    assert (await booker.book_again(booking)).status_code == 201
    await assert_consistent(system)


async def test_a_cancelled_paid_booking_is_refunded_in_full(system: System, booker: Booker) -> None:
    booking = await booker.book()
    await booker.pay(booking)
    await system.settle()

    await booker.cancel(booking)
    await system.settle()

    assert await system.state(booking) == ("cancelled", "refunded")
    assert await system.emails(booking) == ["cancelled", "confirmed", "refund_issued"]
    await assert_consistent(system)


@pytest.mark.usefixtures("short_holds")
@pytest.mark.parametrize(
    ("card", "ending", "emails"),
    [
        ("pm_card_ok", ("expired", "refunded"), ["refund_issued"]),
        ("pm_card_declined", ("expired", "declined"), ["payment_failed"]),
    ],
)
async def test_a_charge_that_lands_after_the_hold_ran_out(
    system: System,
    booker: Booker,
    provider_faults: ProviderFaults,
    card: str,
    ending: tuple[str, str],
    emails: list[str],
) -> None:
    booking = await booker.book()
    in_flight = Gate()
    provider_faults.plan_charge(booking["id"], in_flight)
    await booker.pay(booking, card)
    await system.wait_for(in_flight.reached)
    await system.until(booking, "expired", "charging")

    in_flight.open()
    await system.settle()

    assert await system.state(booking) == ending
    assert await system.emails(booking) == emails
    await assert_consistent(system)


@pytest.mark.parametrize(
    ("card", "ending", "emails"),
    [
        ("pm_card_ok", ("cancelled", "refunded"), ["cancelled", "refund_issued"]),
        ("pm_card_declined", ("cancelled", "declined"), ["cancelled"]),
    ],
)
async def test_a_charge_that_lands_after_the_booker_cancelled(
    system: System,
    booker: Booker,
    provider_faults: ProviderFaults,
    card: str,
    ending: tuple[str, str],
    emails: list[str],
) -> None:
    booking = await booker.book()
    in_flight = Gate()
    provider_faults.plan_charge(booking["id"], in_flight)
    await booker.pay(booking, card)
    await system.wait_for(in_flight.reached)
    await booker.cancel(booking)

    in_flight.open()
    await system.settle()

    assert await system.state(booking) == ending
    assert await system.emails(booking) == emails
    await assert_consistent(system)
