"""Compose's RabbitMQ definitions, from deploy/rabbitmq: the broker declares the exchange, each
service's queue and the bindings that route the service's message types to it, and each service's
user may only read from its own queue and, for the services that send messages, publish its own
service's types, naming no other user as their sender, over a few connections and channels. A
service's stolen credentials can then neither forge another service's messages nor divert,
re-send or read what is sent to another service, nor send anything to a service their own never
sends to, nor make the broker hold more than tens of MB without publishing: rabbitmq.conf caps
the size of a message and the consumers on a channel for every client."""

import json
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack
from itertools import permutations
from typing import cast

import aio_pika
import pytest
from aio_pika import ExchangeType, Message
from aio_pika.abc import AbstractChannel, AbstractIncomingMessage
from aio_pika.exceptions import (
    ChannelClosed,
    ChannelPreconditionFailed,
    ConnectionClosed,
    InvalidFrameError,
)

from holdfast.bookings.services import payments as bookings_payments
from holdfast.messaging.outbox import EXCHANGE, get_exchange
from holdfast.notifications.handlers import handlers as notifications_handlers
from holdfast.notifications.mail import Mailer
from holdfast.payments.handlers import handlers as payments_handlers
from holdfast.payments.provider import Provider
from system import ADMINISTRATOR, QUEUES, RABBITMQ_CONFIG, Infrastructure, Service

pytestmark = pytest.mark.anyio

type Action = Callable[[AbstractChannel], Awaitable[object]]

DEFINITIONS = json.loads((RABBITMQ_CONFIG / "definitions.json").read_text(encoding="utf-8"))
REFUSED = "ACCESS_REFUSED"
"""How RabbitMQ answers what a user's permissions do not allow, closing the channel."""
LIMIT = 16
"""How many connections, and how many channels, each service's user may hold at once. A worker
holds two of each, one for its relay and one for its consumer, so the booking and payments services
can run eight that reach RabbitMQ; a notifications worker, which has no relay, holds one."""
LARGEST_MESSAGE = 8 * 1024
"""The largest message the broker takes from anyone, three times the largest a service can
send."""


async def test_each_queue_is_bound_to_exactly_the_types_its_service_handles() -> None:
    """The services no longer bind their queues, so the definitions must keep up with the code: a
    type bound to no queue would wait in its sender's outbox, and one bound to the wrong queue
    would fail there as a job no handler takes."""
    bound: defaultdict[str, set[str]] = defaultdict(set)
    for binding in DEFINITIONS["bindings"]:
        assert (binding["source"], binding["destination_type"]) == (EXCHANGE, "queue")
        bound[binding["destination"]].add(binding["routing_key"])

    assert bound == {
        QUEUES[Service.BOOKINGS]: set(bookings_payments.HANDLERS),
        # The handlers are only listed, never run, so they need no mailer or provider.
        QUEUES[Service.NOTIFICATIONS]: set(notifications_handlers(cast(Mailer, None))),
        QUEUES[Service.PAYMENTS]: set(payments_handlers(cast(Provider, None))),
    }


async def test_no_service_user_has_a_tag() -> None:
    """A tag grants what no permission limits: administering the broker, setting the policies that
    could dead-letter or cap any queue, or naming any user as a message's sender."""
    tags = {user["name"]: user["tags"] for user in DEFINITIONS["users"]}

    assert tags == {ADMINISTRATOR: ["administrator"]} | {service: [] for service in Service}


@pytest.mark.parametrize(
    ("service", "other"),
    [(Service.BOOKINGS, Service.PAYMENTS), (Service.PAYMENTS, Service.BOOKINGS)],
)
async def test_no_service_may_name_another_as_a_messages_sender(
    infrastructure: Infrastructure, service: Service, other: Service
) -> None:
    async def pass_for_the_other(channel: AbstractChannel) -> None:
        exchange = await get_exchange(channel)
        await exchange.publish(Message(b"{}", user_id=other), routing_key=f"{service}.any_type")

    with pytest.raises(ChannelPreconditionFailed, match=f"user_id property set to '{other}'"):
        await _as(infrastructure, service, pass_for_the_other)


@pytest.mark.parametrize("copied_by", [None, "CC", "BCC"])
@pytest.mark.parametrize(
    ("service", "other_type"),
    [
        (Service.BOOKINGS, "payments.charge_succeeded"),
        (Service.PAYMENTS, "bookings.verification_requested"),
    ],
)
async def test_no_service_may_publish_another_services_types(
    infrastructure: Infrastructure, service: Service, other_type: str, copied_by: str | None
) -> None:
    """Not even copied there by a CC or BCC header. The service that receives them would refuse
    each one, but a flood of them would hold up what it is really sent, even a service the thief's
    never sends to."""

    async def publish(channel: AbstractChannel) -> None:
        exchange = await get_exchange(channel)
        if copied_by is None:
            await exchange.publish(Message(b"{}", user_id=service), routing_key=other_type)
        else:
            message = Message(b"{}", user_id=service, headers={copied_by: [other_type]})
            await exchange.publish(message, routing_key=f"{service}.any_type")

    with pytest.raises(ChannelClosed, match=f"write access to topic '{other_type}'"):
        await _as(infrastructure, service, publish)


@pytest.mark.parametrize(
    ("service", "other"),
    [
        (Service.BOOKINGS, Service.BOOKINGS),
        (Service.PAYMENTS, Service.NOTIFICATIONS),
        (Service.NOTIFICATIONS, Service.BOOKINGS),
    ],
)
async def test_no_service_may_publish_through_the_default_exchange(
    infrastructure: Infrastructure, service: Service, other: Service
) -> None:
    """It routes a message to the queue its routing key names, whatever its type, so it would let
    a service's user reach a queue its types never go to."""

    async def publish(channel: AbstractChannel) -> None:
        message = Message(b"{}", user_id=service)
        await channel.default_exchange.publish(message, routing_key=QUEUES[other])

    with pytest.raises(ChannelClosed, match=r"write access to exchange 'amq\.default'"):
        await _as(infrastructure, service, publish)


async def test_the_notifications_service_may_not_publish(infrastructure: Infrastructure) -> None:
    async def publish(channel: AbstractChannel) -> None:
        exchange = await channel.get_exchange(EXCHANGE, ensure=False)
        message = Message(b"{}", user_id=Service.NOTIFICATIONS)
        await exchange.publish(message, routing_key="notifications.any_type")

    with pytest.raises(ChannelClosed, match=f"write access to exchange '{EXCHANGE}'"):
        await _as(infrastructure, Service.NOTIFICATIONS, publish)


async def _delete_the_exchange(channel: AbstractChannel) -> None:
    await channel.exchange_delete(EXCHANGE)


async def _declare_the_exchange(channel: AbstractChannel) -> None:
    await channel.declare_exchange(EXCHANGE, ExchangeType.TOPIC, durable=True)


@pytest.mark.parametrize("change", [_delete_the_exchange, _declare_the_exchange])
@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_declare_or_delete_the_exchange(
    infrastructure: Infrastructure, service: Service, change: Action
) -> None:
    """Deleting it and declaring it again would drop every queue's bindings, so that the relays'
    messages reached only queues the thief had bound."""
    with pytest.raises(ChannelClosed, match=REFUSED):
        await _as(infrastructure, service, change)


def _queue_changes(queue: str) -> list[Action]:
    """Every way a service could reshape its own queue, or add one: binding it to another
    service's types to read their messages, unbinding it, deleting it, declaring it again to refuse
    what it is sent, which would stall the senders' relays, or declaring a queue of its own that
    dead-letters what it holds back into the exchange under any routing key."""

    async def bind_to_another_type(channel: AbstractChannel) -> None:
        underlay = await channel.get_underlay_channel()
        await underlay.queue_bind(queue=queue, exchange=EXCHANGE, routing_key="any.type")

    async def unbind(channel: AbstractChannel) -> None:
        underlay = await channel.get_underlay_channel()
        await underlay.queue_unbind(queue=queue, exchange=EXCHANGE, routing_key="any.type")

    async def delete(channel: AbstractChannel) -> None:
        await channel.queue_delete(queue)

    async def refuse_what_it_is_sent(channel: AbstractChannel) -> None:
        await channel.declare_queue(
            queue,
            durable=True,
            arguments={
                "x-queue-type": "classic",
                "x-overflow": "reject-publish",
                "x-max-length": 0,
            },
        )

    async def dead_letter_into_the_exchange(channel: AbstractChannel) -> None:
        await channel.declare_queue(
            f"{queue}-parking",
            durable=True,
            arguments={"x-dead-letter-exchange": EXCHANGE, "x-message-ttl": 50},
        )

    return [
        bind_to_another_type,
        unbind,
        delete,
        refuse_what_it_is_sent,
        dead_letter_into_the_exchange,
    ]


@pytest.mark.parametrize(
    "change", range(5), ids=["bind", "unbind", "delete", "refuse", "dead-letter"]
)
@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_change_its_queue_or_declare_another(
    infrastructure: Infrastructure, service: Service, change: int
) -> None:
    with pytest.raises(ChannelClosed, match=REFUSED):
        await _as(infrastructure, service, _queue_changes(QUEUES[service])[change])


@pytest.mark.parametrize(("service", "other"), list(permutations(Service, 2)))
async def test_no_service_may_read_another_services_queue(
    infrastructure: Infrastructure, service: Service, other: Service
) -> None:
    async def read(channel: AbstractChannel) -> None:
        await (await channel.get_queue(QUEUES[other], ensure=False)).get(fail=False)

    with pytest.raises(ChannelClosed, match=REFUSED):
        await _as(infrastructure, service, read)


@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_hold_more_connections_than_its_limit(
    infrastructure: Infrastructure, service: Service
) -> None:
    """Nor more channels, as the next test checks: thousands of either would fill the broker's
    memory, and its alarm would hold up every relay."""
    url = infrastructure.rabbitmq_url(service)
    async with AsyncExitStack() as held:
        for _ in range(LIMIT):
            await held.enter_async_context(await aio_pika.connect(url))
        # aiormq expects the broker to open the connection, is told it closed it instead, and
        # leaves the reason out; a client that kept it would name the user's connection limit.
        with pytest.raises(
            (InvalidFrameError, ConnectionClosed),
            match=r"got <Connection\.Close|connection limit \(16\) is reached",
        ):
            async with await aio_pika.connect(url):
                pass


@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_hold_more_channels_than_its_limit(
    infrastructure: Infrastructure, service: Service
) -> None:
    async with await aio_pika.connect(infrastructure.rabbitmq_url(service)) as connection:
        for _ in range(LIMIT):
            await connection.channel()
        with pytest.raises(ConnectionClosed, match=f"maximum allowed user limit of {LIMIT}"):
            await connection.channel()


async def test_no_message_may_be_larger_than_8_kib(infrastructure: Infrastructure) -> None:
    """Not even one sent to an exchange its user may not publish to: RabbitMQ keeps a message's
    frames until it is whole, before it checks where it goes, so without the cap any user could
    start one of up to 16 MiB on each of its channels, which sent a byte at a time and never
    finished would cost the broker about 80 times as much, until its memory alarm stopped every
    relay."""

    async def publish_too_much(channel: AbstractChannel) -> None:
        exchange = await channel.get_exchange(EXCHANGE, ensure=False)
        message = Message(bytes(LARGEST_MESSAGE + 1), user_id=Service.NOTIFICATIONS)
        await exchange.publish(message, routing_key="notifications.any_type")

    with pytest.raises(ChannelPreconditionFailed, match=f"max size {LARGEST_MESSAGE}$"):
        await _as(infrastructure, Service.NOTIFICATIONS, publish_too_much)


async def test_no_channel_may_carry_a_second_consumer(infrastructure: Infrastructure) -> None:
    """Each costs the broker memory, and a worker needs only one."""

    async def consume_twice(channel: AbstractChannel) -> None:
        queue = await channel.get_queue(QUEUES[Service.NOTIFICATIONS], ensure=False)
        for _ in range(2):
            await queue.consume(_leave_for_later)

    with pytest.raises(ConnectionClosed, match=r"reached maximum \(1\) of consumers per channel"):
        await _as(infrastructure, Service.NOTIFICATIONS, consume_twice)


async def _leave_for_later(message: AbstractIncomingMessage) -> None:
    """Acknowledge nothing, so that whatever a test consumer is given goes back to its queue."""


async def _as(infrastructure: Infrastructure, user: str, action: Action) -> None:
    """Do something on a channel of the user's own."""
    async with await aio_pika.connect(infrastructure.rabbitmq_url(user)) as connection:
        await action(await connection.channel())
