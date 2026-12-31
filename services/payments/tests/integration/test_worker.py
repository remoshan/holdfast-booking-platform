"""End-to-end test of the worker: a charge command from RabbitMQ gets exactly one reply.

The commands and the replies are published as the two services' own RabbitMQ users.
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from uuid import uuid4

import aio_pika
import pytest
from aio_pika.abc import AbstractChannel, AbstractQueue

from holdfast.messaging.envelope import Envelope
from holdfast.messaging.outbox import get_exchange
from holdfast.payments import worker
from holdfast.payments.config import WorkerSettings
from holdfast.payments.messages import CHARGE_BOOKING, CHARGE_SUCCEEDED
from tests.support import BrokerUrl, Json, ProviderCharges, Published, StoredJobs, charge_command

pytestmark = pytest.mark.anyio

# The sender that a reply names, and its data.
type Reply = tuple[str | None, Json]

WAIT_SECONDS = 30


@pytest.fixture
async def channel(rabbitmq_url: BrokerUrl) -> AsyncIterator[AbstractChannel]:
    """A channel to the broker, opened as the administrator."""
    async with await aio_pika.connect(rabbitmq_url("holdfast")) as connection:
        yield await connection.channel()


async def test_a_charge_delivered_twice_charges_once_and_replies_once(
    channel: AbstractChannel,
    database_url: str,
    rabbitmq_url: BrokerUrl,
    stored_jobs: StoredJobs,
    published: Published,
    provider_charges: ProviderCharges,
) -> None:
    """The second copy has a new message id, so only the ledger can reject it.

    The command for another booking is published last. Once its reply has arrived and no job or
    reply is waiting, both copies have been handled.
    """
    now = datetime.now(UTC)
    twice, last = uuid4(), uuid4()
    exchange = await get_exchange(channel)
    replies = await channel.declare_queue(exclusive=True)
    await replies.bind(exchange, routing_key=CHARGE_SUCCEEDED)
    async with await aio_pika.connect(rabbitmq_url("bookings")) as connection:
        bookings_exchange = await get_exchange(await connection.channel())
        for booking_id in (twice, twice, last):
            envelope = Envelope(
                id=uuid4(), type=CHARGE_BOOKING, time=now, data=charge_command(booking_id)
            )
            message = aio_pika.Message(envelope.model_dump_json().encode(), user_id="bookings")
            await bookings_exchange.publish(message, routing_key=CHARGE_BOOKING)
    # Overrides failure settings exported by the developer's shell.
    settings = WorkerSettings(
        database_url=database_url,
        rabbitmq_url=rabbitmq_url("payments"),
        provider_delay_seconds=0,
        provider_failure_rate=0,
    )
    received: list[Reply] = []

    stopping = asyncio.Event()
    running = asyncio.create_task(worker.run_worker(settings, stopping))
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            while True:
                received += await _take_all(replies)
                answered = {reply["booking_id"] for _, reply in received}
                if str(last) in answered and await stored_jobs() == [] and await published() == []:
                    break
                await asyncio.sleep(0.1)
    finally:
        stopping.set()
        await running
    received += await _take_all(replies)

    assert sorted(reply["booking_id"] for _, reply in received) == sorted([str(twice), str(last)])
    assert {sender for sender, _ in received} == {"payments"}
    assert len(await provider_charges()) == 2


async def _take_all(queue: AbstractQueue) -> list[Reply]:
    """Remove and return every reply in the queue."""
    replies = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        replies.append((message.user_id, Envelope.model_validate_json(message.body).data))
    return replies
