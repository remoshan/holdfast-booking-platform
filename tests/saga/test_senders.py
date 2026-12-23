"""A message its type's service did not send, as with a service's stolen credentials: the booking
service's own user reports that a charge succeeded while the real charge is still in flight.
RabbitMQ lets no user name another as the sender, nor publish another service's types, but a
broker whose exchange is still the direct one an older stack declared checks no user's types. On
such a broker only the booking service's own rule stops the forgery: it accepts a payment's outcome
only from the payments service."""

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
    """The booking service's user may publish any type, as on a broker that checks no user's
    types, until the broker imports its definitions again."""
    _rabbitmqctl(rabbitmq, "clear_topic_permissions", "--vhost", "/", Service.BOOKINGS)
    yield
    _rabbitmqctl(rabbitmq, "import_definitions", BROKER_DEFINITIONS)


@pytest.mark.usefixtures("unchecked_types")
async def test_a_charge_outcome_the_payments_service_did_not_send_settles_nothing(
    system: System, booker: Booker, provider_faults: ProviderFaults
) -> None:
    """Accepted, the forged success would confirm a booking whose card the provider then declines.
    It is kept as an unreadable dead job instead, which replaying every dead job, as an operator
    might after a fix, only fails again, and the real outcome settles the booking."""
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

    await publish_as(system.infrastructure.rabbitmq_url, "bookings", [forged])
    await system.eventually(lambda: _forgery_is(system, "dead"), "the forgery to be buried")
    await system.replay_dead_jobs(Service.BOOKINGS)
    await system.eventually(lambda: _forgery_is(system, "queued"), "the replay to fail")
    while_in_flight = await system.state(booking)
    in_flight.open()
    await system.settle()

    assert while_in_flight == ("held", "charging")
    assert await system.state(booking) == ("cancelled", "declined")
    assert await system.emails(booking) == ["payment_failed"]
    # Everything agrees but for the forgery, which fails each time it runs, until it dies again.
    # It counts as work in hand too while its next attempt is due soon.
    with pytest.raises(
        AssertionError,
        match=r"^(Work in hand: a bookings job, unreadable\n)?"
        r"A bookings job that failed: unreadable, now (queued|dead)$",
    ):
        await assert_consistent(system)


async def _forgery_is(system: System, status: str) -> bool:
    """Whether the booking service's only failed job is the forgery, in the status given."""
    return await system.failed_jobs(Service.BOOKINGS) == [("unreadable", status)]


def _rabbitmqctl(rabbitmq: DockerContainer, *arguments: str) -> None:
    exit_code, output = rabbitmq.exec(["rabbitmqctl", "--quiet", *arguments])
    assert exit_code == 0, output
