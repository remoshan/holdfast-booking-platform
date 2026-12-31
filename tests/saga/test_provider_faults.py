"""Tests of payment provider failures: lost answers, late answers and refused calls.

The provider must never move money twice, and the services must agree at the end.
"""

import pytest

from faults import Gate, LostAnswer, ProviderFaults, Unavailable
from holdfast.messaging import jobs
from invariants import assert_consistent
from system import Booker, Service, System

pytestmark = pytest.mark.anyio


async def test_a_charge_whose_answer_was_lost_is_found_by_its_retry(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    booking = await booker.book()
    provider_faults.plan_charge(booking["id"], LostAnswer())

    await booker.pay(booking)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


@pytest.mark.usefixtures("short_provider_timeout")
async def test_a_charge_that_times_out_is_found_by_its_retry(
    system: System, booker: Booker
) -> None:
    booking = await booker.book()

    await booker.pay(booking, "pm_card_slow")
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


async def test_a_provider_that_refuses_calls_for_a_while_charges_once_it_answers(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    booking = await booker.book()
    provider_faults.plan_charge(booking["id"], Unavailable(), Unavailable())

    await booker.pay(booking)
    await system.settle()

    assert await system.state(booking) == ("confirmed", "paid")
    assert await system.emails(booking) == ["confirmed"]
    await assert_consistent(system)


@pytest.mark.usefixtures("short_holds")
async def test_a_charge_refused_until_the_hold_ran_out_is_refunded(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    booking = await booker.book()
    late = Gate()
    provider_faults.plan_charge(booking["id"], Unavailable(), Unavailable(), late)
    await booker.pay(booking)
    await system.wait_for(late.reached)
    await system.wait_for_state(booking, "expired", "charging")

    late.open()
    await system.settle()

    assert await system.state(booking) == ("expired", "refunded")
    assert await system.emails(booking) == ["refund_issued"]
    await assert_consistent(system)


async def test_a_refund_refused_at_first_is_made_once(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    booking = await booker.book()
    await booker.pay(booking)
    await system.settle()
    provider_faults.plan_refund(booking["id"], Unavailable(), Unavailable())

    await booker.cancel(booking)
    await system.settle()

    assert await system.state(booking) == ("cancelled", "refunded")
    assert await system.emails(booking) == ["cancelled", "confirmed", "refund_issued"]
    await assert_consistent(system)


@pytest.mark.usefixtures("short_holds")
async def test_a_dead_charge_job_replayed_after_the_hold_ran_out_is_refunded(
    system: System,
    booker: Booker,
    provider_faults: ProviderFaults,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(jobs, "MAX_ATTEMPTS", 3)
    booking = await booker.book()
    provider_faults.plan_charge(booking["id"], Unavailable(), Unavailable(), Unavailable())
    await booker.pay(booking)
    await system.settle()
    assert await system.failed_jobs(Service.PAYMENTS) == [("bookings.charge_booking", "dead")]
    assert await system.state(booking) == ("expired", "charging")

    await system.replay_dead_jobs(Service.PAYMENTS)
    await system.settle()

    assert await system.state(booking) == ("expired", "refunded")
    assert await system.emails(booking) == ["refund_issued"]
    await assert_consistent(system)
