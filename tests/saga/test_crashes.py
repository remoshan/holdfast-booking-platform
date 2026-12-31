"""Tests of workers killed at critical points and then restarted.

Their open work is rolled back and repeated, and some messages are published or delivered
twice. No charge, refund, state change or email may happen twice.
"""

import pytest

from faults import CrashPoint
from holdfast.bookings.services import events
from holdfast.messaging import inbox, outbox
from holdfast.payments.provider import Provider
from invariants import assert_consistent
from system import Booker, Service, System

pytestmark = pytest.mark.anyio


async def test_a_payments_worker_killed_after_the_provider_charged_charges_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_point = CrashPoint(monkeypatch, Provider, "charge")
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(crash_point.reached)

    await system.crash(Service.PAYMENTS)
    system.start(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_a_payments_worker_killed_after_the_provider_refunded_refunds_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    booking = await booker.book()
    await booker.pay(booking)
    await system.settle()
    crash_point = CrashPoint(monkeypatch, Provider, "refund")
    await booker.cancel(booking)
    await system.wait_for(crash_point.reached)

    await system.crash(Service.PAYMENTS)
    system.start(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("cancelled", "refunded")
    assert await system.emails(booking) == ["cancelled", "confirmed", "refund_issued"]
    await assert_consistent(system)


async def test_an_outcome_sent_again_after_a_payments_worker_was_killed_is_settled_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_point = CrashPoint(
        monkeypatch,
        outbox,
        "_publish",
        lambda exchange, record, sender: record.type == "payments.charge_succeeded",
    )
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(crash_point.reached)

    await system.crash(Service.PAYMENTS)
    system.start(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_an_outcome_delivered_again_after_a_bookings_worker_was_killed_is_settled_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_point = CrashPoint(
        monkeypatch,
        inbox,
        "_store",
        lambda sessions, delivery, stopping: b'"payments.charge_succeeded"' in delivery.body,
    )
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(crash_point.reached)

    await system.crash(Service.BOOKINGS)
    system.start(Service.BOOKINGS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_an_outcome_whose_settling_was_interrupted_is_settled_once(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    crash_point = CrashPoint(monkeypatch, events, "publish_booking_confirmed")
    booking = await booker.book()
    await booker.pay(booking)
    await system.wait_for(crash_point.reached)

    await system.crash(Service.BOOKINGS)
    system.start(Service.BOOKINGS)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)
