"""Tests of many simultaneous payments, with racing requests and random faults.

Each random run follows a fixed seed. The services must agree at the end in every interleaving.
"""

import asyncio
import random
from collections import Counter
from dataclasses import dataclass
from datetime import timedelta

import pytest

from faults import Fault, LostAnswer, MessageTap, ProviderFaults, Unavailable
from holdfast.bookings.domain import bookings
from invariants import assert_consistent
from system import Booker, Service, System

pytestmark = pytest.mark.anyio

RACING_PAYMENTS = 20
SEEDS = (1, 2, 3)
BOOKINGS = 16
DISTURBANCES = 6
CARDS = ("pm_card_ok", "pm_card_ok", "pm_card_declined", "pm_card_slow")
# Long enough to confirm an undisturbed booking, short enough for a delayed charge to arrive
# after the hold has expired.
HOLD = timedelta(seconds=3)
# Seconds after booking at which the last payments are made. It exceeds HOLD slightly, so that
# some payments race the expiry and some come too late.
LAST_PAYMENT = 3.3


@dataclass(frozen=True, slots=True)
class Plan:
    """What happens to one booking, with times in seconds.

    `card` is None if the booking is never paid for. `cancel_after` counts from the payment.
    """

    card: str | None
    pay_after: float
    cancel_after: float | None
    charge_faults: tuple[Fault, ...]
    refund_faults: tuple[Fault, ...]


@dataclass(frozen=True, slots=True)
class Disturbance:
    """A pause of `after` seconds, then a fault that lasts `lasting` seconds.

    The fault kills every worker of the `target` service, or cuts the broker link if `target`
    is None.
    """

    after: float
    target: Service | None
    lasting: float


async def test_racing_payments_request_at_most_one_charge_despite_a_racing_cancellation(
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

    # A repeated payment gets 202 and the booking's current state. A payment that arrives after
    # the unpaid booking was cancelled gets 409.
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


@pytest.mark.usefixtures("short_provider_timeout")
@pytest.mark.parametrize("seed", SEEDS)
async def test_the_services_agree_after_random_faults(
    seed: int,
    system: System,
    booker: Booker,
    provider_faults: ProviderFaults,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bookings, "HOLD_DURATION", HOLD)
    rng = random.Random(seed)  # noqa: S311 - a repeatable run, not a secret
    plans = [_plan(rng) for _ in range(BOOKINGS)]
    disturbances = [_disturbance(rng) for _ in range(DISTURBANCES)]
    for service in Service:
        system.start(service)  # A second worker of every service.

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
            if disturbance.target is None:
                system.broker.cut()
                await asyncio.sleep(disturbance.lasting)
                system.broker.restore()
            else:
                killed = await system.crash(disturbance.target)
                await asyncio.sleep(disturbance.lasting)
                for _ in range(killed):
                    system.start(disturbance.target)

    async with asyncio.TaskGroup() as group:
        for plan in plans:
            group.create_task(follow(plan))
        group.create_task(disturb())
    await system.settle()

    await assert_consistent(system)


def _plan(rng: random.Random) -> Plan:
    faults: tuple[type[Unavailable | LostAnswer], ...] = (Unavailable, LostAnswer)
    return Plan(
        card=rng.choice((None, *CARDS)),
        pay_after=rng.uniform(0, LAST_PAYMENT),
        cancel_after=rng.uniform(0, 1.5) if rng.random() < 0.4 else None,
        charge_faults=tuple(rng.choice(faults)() for _ in range(rng.randint(0, 2))),
        refund_faults=tuple(Unavailable() for _ in range(rng.randint(0, 1))),
    )


def _disturbance(rng: random.Random) -> Disturbance:
    return Disturbance(
        after=rng.uniform(0.1, 0.5),
        target=rng.choice((None, *Service)),
        lasting=rng.uniform(0.1, 0.6),
    )
