"""Test of a forged payment outcome, published with the booking service's credentials.

The outcome reports a success while the real charge is in flight. RabbitMQ lets no user name
another as the sender, and normally rejects a message whose type belongs to another service. A
broker that kept the direct exchange of an older deployment does not check types, however. The
inbox must then reject the message, because its sender is not the payments service.
"""

from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from testcontainers.core.container import DockerContainer

from faults import Gate, ProviderFaults, publish_as
from holdfast.messaging.envelope import Envelope
from invariants import assert_consistent
from system import BROKER_DEFINITIONS, Booker, Service, System

pytestmark = pytest.mark.anyio


@pytest.fixture
def unchecked_types(rabbitmq: DockerContainer) -> Iterator[None]:
    """Let the booking service's user publish any type, until the definitions are imported again."""
    _rabbitmqctl(rabbitmq, "clear_topic_permissions", "--vhost", "/", Service.BOOKINGS)
    yield
    _rabbitmqctl(rabbitmq, "import_definitions", BROKER_DEFINITIONS)


@pytest.mark.usefixtures("unchecked_types")
async def test_a_charge_outcome_the_payments_service_did_not_send_settles_nothing(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    """If the forged outcome were accepted, it would confirm a booking whose card is then declined.

    It is stored as an unreadable dead job instead. That job fails again when it is replayed,
    and the real outcome settles the booking.
    """
    booking = await booker.book()
    in_flight = Gate()
    provider_faults.plan_charge(booking["id"], in_flight)
    await booker.pay(booking, "pm_card_declined")
    await system.wait_for(in_flight.reached)
    forged = Envelope(
        id=uuid4(),
        type="payments.charge_succeeded",
        time=datetime.now(UTC),
        data={"organisation_id": booking["organisation_id"], "booking_id": booking["id"]},
    )

    await publish_as(system.infrastructure.rabbitmq_url, "bookings", forged)
    await system.eventually(
        lambda: _forgery_is(system, "dead"), "the forged message to be stored as a dead job"
    )
    await system.replay_dead_jobs(Service.BOOKINGS)
    await system.eventually(lambda: _forgery_is(system, "queued"), "the replay to fail")
    while_in_flight = await system.state(booking)
    in_flight.open()
    await system.settle()

    assert while_in_flight == ("held", "charging")
    assert await system.state(booking) == ("cancelled", "declined")
    assert await system.emails(booking) == ["payment_failed"]
    # The only problem left is the forged message's job, which fails on every run until it is
    # dead. It also counts as pending work while its next attempt is due soon.
    with pytest.raises(
        AssertionError,
        match=r"^(Pending work: a bookings job, unreadable\n)?"
        r"A bookings job that failed: unreadable, now (queued|dead)$",
    ):
        await assert_consistent(system)


async def _forgery_is(system: System, status: str) -> bool:
    """Return whether the forged message's job has this status and is the only failed one."""
    return await system.failed_jobs(Service.BOOKINGS) == [("unreadable", status)]


def _rabbitmqctl(rabbitmq: DockerContainer, *arguments: str) -> None:
    exit_code, output = rabbitmq.exec(["rabbitmqctl", "--quiet", *arguments])
    assert exit_code == 0, output
