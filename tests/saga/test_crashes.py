"""Workers killed at the worst moments, mid-step, as if their process died, and then restarted: what
each held rolls back and runs again, a message goes out twice or is delivered twice, and still
nothing is charged, refunded, settled or told twice."""

import pytest

from faults import DeathPoint
from holdfast.bookings.services import events
from holdfast.messaging import inbox, outbox
from holdfast.payments.provider import Provider
from invariants import assert_consistent
from system import Booker, Service, System

pytestmark = pytest.mark.anyio


async def test_the_payments_worker_dies_after_the_provider_charged(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    death = DeathPoint(monkeypatch, Provider, "charge")
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(death.reached)

    await system.crash(Service.PAYMENTS)
    system.start(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_the_payments_worker_dies_after_the_provider_refunded(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    booking = await booker.book()
    await booker.pay(booking)
    await system.settle()
    death = DeathPoint(monkeypatch, Provider, "refund")
    await booker.cancel(booking)
    await system.wait_for(death.reached)

    await system.crash(Service.PAYMENTS)
    system.start(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("cancelled", "refunded")
    assert await system.emails(booking) == ["cancelled", "confirmed", "refund_issued"]
    await assert_consistent(system)


async def test_the_payments_worker_dies_after_sending_an_outcome_before_deleting_it(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    death = DeathPoint(
        monkeypatch,
        outbox,
        "_publish",
        lambda exchange, record, sender: record.type == "payments.charge_succeeded",
    )
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(death.reached)

    await system.crash(Service.PAYMENTS)
    system.start(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_the_bookings_worker_dies_after_storing_an_outcome_before_acknowledging_it(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    death = DeathPoint(
        monkeypatch,
        inbox,
        "_store",
        lambda sessions, delivery, stopping: b'"payments.charge_succeeded"' in delivery.body,
    )
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(death.reached)

    await system.crash(Service.BOOKINGS)
    system.start(Service.BOOKINGS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_the_bookings_worker_dies_while_settling_an_outcome(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    death = DeathPoint(monkeypatch, events, "publish_confirmed")
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(death.reached)

    await system.crash(Service.BOOKINGS)
    system.start(Service.BOOKINGS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)
