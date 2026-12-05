"""RabbitMQ going down in the middle of the saga: the API still takes payments, holds still run out
on time, messages wait in their outboxes, and once the broker is back the saga ends as it would
have, the hold deciding between a confirmation and a refund."""

import pytest

from faults import Gate, ProviderFaults
from invariants import assert_consistent
from system import Booker, Json, Service, System

pytestmark = pytest.mark.anyio


@pytest.mark.usefixtures("short_holds")
async def test_a_payment_made_while_the_broker_is_down_is_refunded_after_the_hold_ran_out(
    system: System, booker: Booker
) -> None:
    booking = await booker.book()
    system.broker.cut()

    await booker.pay(booking)
    await system.until(booking, "expired", "charging")
    assert await system.outbox(Service.BOOKINGS) == ["bookings.charge_booking"]
    system.broker.restore()
    await system.settle()

    assert await system.state(booking) == ("expired", "refunded")
    assert await system.emails(booking) == ["refund_issued"]
    await assert_consistent(system)


async def test_an_outcome_held_up_by_an_outage_within_the_hold_confirms_the_booking(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    booking = await _charged_while_the_broker_is_down(system, booker, provider_faults)

    system.broker.restore()
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


@pytest.mark.usefixtures("short_holds")
async def test_an_outcome_held_up_by_an_outage_past_the_hold_is_refunded(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    booking = await _charged_while_the_broker_is_down(system, booker, provider_faults)
    await system.until(booking, "expired", "charging")

    system.broker.restore()
    await system.settle()

    assert await system.state(booking) == ("expired", "refunded")
    assert await system.emails(booking) == ["refund_issued"]
    await assert_consistent(system)


async def _charged_while_the_broker_is_down(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> Json:
    """A booking whose charge succeeds after the broker went down, so that its outcome waits in
    the payments service's outbox."""
    booking = await booker.book()
    in_flight = Gate()
    provider_faults.plan_charge(booking["id"], in_flight)
    await booker.pay(booking)
    await system.wait_for(in_flight.reached)
    system.broker.cut()
    in_flight.open()

    async def outcome_waits() -> bool:
        return await system.outbox(Service.PAYMENTS) == ["payments.charge_succeeded"]

    await system.eventually(outcome_waits, "the outcome to wait in the payments outbox")
    return booking
