"""Tests of the broker configuration in deploy/rabbitmq: topology, permissions and limits.

Each queue is bound to the types its service handles, and each service's user may only read its
own queue and publish its own types. Stolen credentials can therefore neither forge, divert nor
read another service's messages. Without publishing a message, a user can occupy at most tens
of MB of the broker's memory, because connections, channels, consumers and message size are
limited.
"""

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
from holdfast.notifications.handlers import build_handlers as build_notifications_handlers
from holdfast.notifications.mailer import Mailer
from holdfast.payments.handlers import build_handlers as build_payments_handlers
from holdfast.payments.provider import Provider
from system import ADMINISTRATOR, QUEUES, RABBITMQ_CONFIG, Infrastructure, Service

pytestmark = pytest.mark.anyio

type Action = Callable[[AbstractChannel], Awaitable[object]]

DEFINITIONS = json.loads((RABBITMQ_CONFIG / "definitions.json").read_text(encoding="utf-8"))
# RabbitMQ's reply when a user lacks a permission. It closes the channel.
REFUSED = "ACCESS_REFUSED"
# The connection limit and the channel limit of each service's user in definitions.json. A
# worker uses one of each for its relay and one for its consumer, so eight booking or payments
# workers can connect. The notifications worker has no relay, so sixteen can.
LIMIT = 16
# max_message_size in rabbitmq.conf, in bytes: three times the largest message that a service
# can send.
LARGEST_MESSAGE = 8 * 1024


async def test_each_queue_is_bound_to_exactly_the_types_its_service_handles() -> None:
    """Only the definitions bind the queues, so they must match the handlers in the code.

    A type bound to no queue would wait in its sender's outbox. One bound to the wrong queue
    would fail there as a job without a handler.
    """
    bound: defaultdict[str, set[str]] = defaultdict(set)
    for binding in DEFINITIONS["bindings"]:
        assert (binding["source"], binding["destination_type"]) == (EXCHANGE, "queue")
        bound[binding["destination"]].add(binding["routing_key"])

    assert bound == {
        QUEUES[Service.BOOKINGS]: set(bookings_payments.HANDLERS),
        # Only the keys are read, so the handlers need no mailer or provider.
        QUEUES[Service.NOTIFICATIONS]: set(build_notifications_handlers(cast(Mailer, None))),
        QUEUES[Service.PAYMENTS]: set(build_payments_handlers(cast(Provider, None))),
    }


async def test_no_service_user_has_a_tag() -> None:
    """A tag grants rights that the permissions do not limit.

    Depending on the tag, its user could administer the broker, set policies that dead-letter
    or cap any queue, or name any user as the sender of a message.
    """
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
        await _run_as(infrastructure, service, pass_for_the_other)


@pytest.mark.parametrize("copy_header", [None, "CC", "BCC"])
@pytest.mark.parametrize(
    ("service", "other_type"),
    [
        (Service.BOOKINGS, "payments.charge_succeeded"),
        (Service.PAYMENTS, "bookings.verification_requested"),
    ],
)
async def test_no_service_may_publish_another_services_types(
    infrastructure: Infrastructure, service: Service, other_type: str, copy_header: str | None
) -> None:
    """Copying a message with a CC or BCC header must not bypass the permission either.

    The receiver would reject such messages, but a flood of them would delay its real ones. The
    second case targets a service to which the payments service sends nothing.
    """

    async def publish(channel: AbstractChannel) -> None:
        exchange = await get_exchange(channel)
        if copy_header is None:
            await exchange.publish(Message(b"{}", user_id=service), routing_key=other_type)
        else:
            message = Message(b"{}", user_id=service, headers={copy_header: [other_type]})
            await exchange.publish(message, routing_key=f"{service}.any_type")

    with pytest.raises(ChannelClosed, match=f"write access to topic '{other_type}'"):
        await _run_as(infrastructure, service, publish)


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
    """The default exchange routes a message to the queue that its routing key names.

    It would let a service's user reach queues that its own types are not bound to.
    """

    async def publish(channel: AbstractChannel) -> None:
        message = Message(b"{}", user_id=service)
        await channel.default_exchange.publish(message, routing_key=QUEUES[other])

    with pytest.raises(ChannelClosed, match=r"write access to exchange 'amq\.default'"):
        await _run_as(infrastructure, service, publish)


async def test_the_notifications_service_may_not_publish(infrastructure: Infrastructure) -> None:
    async def publish(channel: AbstractChannel) -> None:
        exchange = await channel.get_exchange(EXCHANGE, ensure=False)
        message = Message(b"{}", user_id=Service.NOTIFICATIONS)
        await exchange.publish(message, routing_key="notifications.any_type")

    with pytest.raises(ChannelClosed, match=f"write access to exchange '{EXCHANGE}'"):
        await _run_as(infrastructure, Service.NOTIFICATIONS, publish)


async def _delete_the_exchange(channel: AbstractChannel) -> None:
    await channel.exchange_delete(EXCHANGE)


async def _declare_the_exchange(channel: AbstractChannel) -> None:
    await channel.declare_exchange(EXCHANGE, ExchangeType.TOPIC, durable=True)


@pytest.mark.parametrize("change", [_delete_the_exchange, _declare_the_exchange])
@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_declare_or_delete_the_exchange(
    infrastructure: Infrastructure, service: Service, change: Action
) -> None:
    """Deleting the exchange and declaring it again would drop the bindings of every queue.

    The relays' messages would then reach only the queues that the attacker had bound.
    """
    with pytest.raises(ChannelClosed, match=REFUSED):
        await _run_as(infrastructure, service, change)


async def _bind_to_another_type(channel: AbstractChannel, queue: str) -> None:
    underlay = await channel.get_underlay_channel()
    await underlay.queue_bind(queue=queue, exchange=EXCHANGE, routing_key="any.type")


async def _unbind(channel: AbstractChannel, queue: str) -> None:
    underlay = await channel.get_underlay_channel()
    await underlay.queue_unbind(queue=queue, exchange=EXCHANGE, routing_key="any.type")


async def _delete(channel: AbstractChannel, queue: str) -> None:
    await channel.queue_delete(queue)


async def _refuse_new_messages(channel: AbstractChannel, queue: str) -> None:
    await channel.declare_queue(
        queue,
        durable=True,
        arguments={
            "x-queue-type": "classic",
            "x-overflow": "reject-publish",
            "x-max-length": 0,
        },
    )


async def _dead_letter_into_the_exchange(channel: AbstractChannel, queue: str) -> None:
    await channel.declare_queue(
        f"{queue}-parking",
        durable=True,
        arguments={"x-dead-letter-exchange": EXCHANGE, "x-message-ttl": 50},
    )


@pytest.mark.parametrize(
    "change",
    [
        _bind_to_another_type,
        _unbind,
        _delete,
        _refuse_new_messages,
        _dead_letter_into_the_exchange,
    ],
)
@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_change_its_queue_or_declare_another(
    infrastructure: Infrastructure,
    service: Service,
    change: Callable[[AbstractChannel, str], Awaitable[None]],
) -> None:
    """Each change would let a service read, block or reroute another service's messages.

    Binding its queue to other types would let it read them. A queue that refuses new messages
    would stall the senders' relays. A new queue could dead-letter into the exchange under any
    routing key.
    """
    with pytest.raises(ChannelClosed, match=REFUSED):
        await _run_as(infrastructure, service, lambda channel: change(channel, QUEUES[service]))


@pytest.mark.parametrize(("service", "other"), list(permutations(Service, 2)))
async def test_no_service_may_read_another_services_queue(
    infrastructure: Infrastructure, service: Service, other: Service
) -> None:
    async def read(channel: AbstractChannel) -> None:
        await (await channel.get_queue(QUEUES[other], ensure=False)).get(fail=False)

    with pytest.raises(ChannelClosed, match=REFUSED):
        await _run_as(infrastructure, service, read)


@pytest.mark.parametrize("service", list(Service))
async def test_no_service_may_hold_more_connections_than_its_limit(
    infrastructure: Infrastructure, service: Service
) -> None:
    """Thousands of connections or channels would fill the broker's memory.

    Its memory alarm would then block every relay.
    """
    url = infrastructure.rabbitmq_url(service)
    async with AsyncExitStack() as held:
        for _ in range(LIMIT):
            await held.enter_async_context(await aio_pika.connect(url))
        # The broker answers with Connection.Close where aiormq expects another frame, and
        # aiormq drops the reason. The second pattern matches a client that reports the reason.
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
    """The limit applies before the permissions, so it also covers a user that may not publish.

    RabbitMQ buffers the frames of a message until it is complete. Without the limit, a user could
    start a message of up to 16 MiB on every channel. Sent one byte at a time and never finished,
    each would cost about 80 times its size in memory, until the memory alarm stopped every relay.
    """

    async def publish_oversized(channel: AbstractChannel) -> None:
        exchange = await channel.get_exchange(EXCHANGE, ensure=False)
        message = Message(bytes(LARGEST_MESSAGE + 1), user_id=Service.NOTIFICATIONS)
        await exchange.publish(message, routing_key="notifications.any_type")

    with pytest.raises(ChannelPreconditionFailed, match=f"max size {LARGEST_MESSAGE}$"):
        await _run_as(infrastructure, Service.NOTIFICATIONS, publish_oversized)


async def test_no_channel_may_carry_a_second_consumer(infrastructure: Infrastructure) -> None:
    """Each consumer costs the broker memory, and a worker needs only one."""

    async def consume_twice(channel: AbstractChannel) -> None:
        queue = await channel.get_queue(QUEUES[Service.NOTIFICATIONS], ensure=False)
        for _ in range(2):
            await queue.consume(_leave_for_later)

    with pytest.raises(ConnectionClosed, match=r"reached maximum \(1\) of consumers per channel"):
        await _run_as(infrastructure, Service.NOTIFICATIONS, consume_twice)


async def _leave_for_later(message: AbstractIncomingMessage) -> None:
    """Acknowledge nothing, so that a message delivered to the test returns to its queue."""


async def _run_as(infrastructure: Infrastructure, user: str, action: Action) -> None:
    """Run the action on a new channel, logged in as the user."""
    async with await aio_pika.connect(infrastructure.rabbitmq_url(user)) as connection:
        await action(await connection.channel())
