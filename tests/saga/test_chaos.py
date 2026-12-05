"""Many payments at once: racing requests to pay for one booking, and for another as its booker
cancels it; and many bookings paid for, declined and cancelled while two workers of every service
share the work, workers die and come back, the broker drops out and the provider misbehaves, each
run following a fixed seed. Whatever the interleaving, the services agree at the end."""

import asyncio
import random
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

import pytest

from faults import Fault, LostAnswer, MessageTap, ProviderFaults, Unavailable
from holdfast.bookings.domain import bookings
from holdfast.payments import handlers
from invariants import assert_consistent
from system import Booker, Service, System

pytestmark = pytest.mark.anyio

RACING_PAYMENTS = 20
SEEDS = (1, 2, 3)
BOOKINGS = 16
DISTURBANCES = 6
CARDS = ("pm_card_ok", "pm_card_ok", "pm_card_declined", "pm_card_slow")
HOLD = timedelta(seconds=3)
"""Long enough for a charge that meets no trouble to confirm its booking, short enough for one held
up by the trouble to land after the hold ran out."""
LAST_PAYMENT = 3.3
"""How many seconds after booking the last payments are made: some of them after the hold ran out,
and some just before, racing the expiry."""
IMPATIENCE = timedelta(seconds=0.5)
"""How long the payments service waits for the provider, so that slow cards time out quickly."""


@dataclass(frozen=True, slots=True)
class Plan:
    """What happens to one booking: its card, or none if it is never paid for, when it is paid for
    and cancelled, and the faults its charge and its refund meet."""

    card: str | None
    pay_after: float
    cancel_after: float | None
    charge_faults: tuple[Fault, ...]
    refund_faults: tuple[Fault, ...]


@dataclass(frozen=True, slots=True)
class Disturbance:
    """A pause, then the broker cut, or every worker of a service killed, for a while."""

    after: float
    victim: Service | None
    lasting: float


async def test_racing_payments_ask_for_one_charge_whatever_a_racing_cancellation_does(
    system: System, booker: Booker, monkeypatch: pytest.MonkeyPatch
) -> None:
    tap = MessageTap(monkeypatch)
    paid, contested = await booker.book(), await booker.book()

    payments = await asyncio.gather(*(booker.ask_to_pay(paid) for _ in range(RACING_PAYMENTS)))
    cancellation, *racing = await asyncio.gather(
        booker.ask_to_cancel(contested),
        *(booker.ask_to_pay(contested) for _ in range(RACING_PAYMENTS)),
    )
    await system.settle()

    # Every payment after the first is a repeat, answered with the booking as it is now; one that
    # comes after the booking was cancelled unpaid is refused.
    cancelled_unpaid = cancellation.json()["payment_status"] is None
    assert cancellation.status_code == 200
    assert {payment.status_code for payment in payments} == {202}
    assert {payment.status_code for payment in racing} == ({409} if cancelled_unpaid else {202})
    charged = Counter(
        message.data["booking_id"]
        for message in tap.published
        if message.type == "bookings.charge_booking"
    )
    assert charged == Counter([paid["id"]] if cancelled_unpaid else [paid["id"], contested["id"]])
    assert await system.state(paid) == ("confirmed", "paid")
    assert await system.state(contested) == (
        ("cancelled", None) if cancelled_unpaid else ("cancelled", "refunded")
    )
    await assert_consistent(system)


@pytest.mark.parametrize("seed", SEEDS)
async def test_the_services_agree_whatever_happens(
    seed: int,
    system: System,
    booker: Booker,
    provider_faults: ProviderFaults,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bookings, "HOLD_DURATION", HOLD)
    monkeypatch.setattr(handlers, "PROVIDER_TIMEOUT", IMPATIENCE)
    chance = random.Random(seed)  # noqa: S311 - a repeatable run, not a secret
    plans = [_plan(chance) for _ in range(BOOKINGS)]
    disturbances = [_disturbance(chance) for _ in range(DISTURBANCES)]
    for service in Service:
        system.start(service)  # a second worker of every service

    async def follow(plan: Plan) -> None:
        booking = await booker.book()
        provider_faults.plan_charge(booking["id"], *plan.charge_faults)
        provider_faults.plan_refund(booking["id"], *plan.refund_faults)
        await asyncio.sleep(plan.pay_after)
        if plan.card is not None:
            assert (await booker.ask_to_pay(booking, plan.card)).status_code in {202, 409}
        if plan.cancel_after is not None:
            await asyncio.sleep(plan.cancel_after)
            assert (await booker.ask_to_cancel(booking)).status_code == 200

    async def disturb() -> None:
        for disturbance in disturbances:
            await asyncio.sleep(disturbance.after)
            if disturbance.victim is None:
                system.broker.cut()
                await asyncio.sleep(disturbance.lasting)
                system.broker.restore()
            else:
                killed = await system.crash(disturbance.victim)
                await asyncio.sleep(disturbance.lasting)
                for _ in range(killed):
                    system.start(disturbance.victim)

    async with asyncio.TaskGroup() as group:
        for plan in plans:
            group.create_task(follow(plan))
        group.create_task(disturb())
    await system.settle()

    await assert_consistent(system)


def _plan(chance: random.Random) -> Plan:
    faults: tuple[type[Unavailable | LostAnswer], ...] = (Unavailable, LostAnswer)
    return Plan(
        card=chance.choice((None, *CARDS)),
        pay_after=chance.uniform(0, LAST_PAYMENT),
        cancel_after=chance.uniform(0, 1.5) if chance.random() < 0.4 else None,
        charge_faults=tuple(chance.choice(faults)() for _ in range(chance.randint(0, 2))),
        refund_faults=tuple(Unavailable() for _ in range(chance.randint(0, 1))),
    )


def _disturbance(chance: random.Random) -> Disturbance:
    return Disturbance(
        after=chance.uniform(0.1, 0.5),
        victim=chance.choice((None, *Service)),
        lasting=chance.uniform(0.1, 0.6),
    )
