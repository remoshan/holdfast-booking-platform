"""The worker, end to end: commands the booking service's user publishes to RabbitMQ come back as
one reply each, sent by the worker logged in as the service's own user."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from uuid import uuid4

import aio_pika
import pytest
from aio_pika.abc import AbstractChannel, AbstractQueue

from holdfast.messaging.envelope import Envelope
from holdfast.messaging.outbox import get_exchange
from holdfast.messaging.records import JobRecord
from holdfast.payments import worker
from holdfast.payments.config import WorkerSettings
from holdfast.payments.messages import CHARGE_BOOKING, CHARGE_SUCCEEDED
from holdfast.payments.records import ProviderChargeRecord
from tests.support import Json, charge_command

pytestmark = pytest.mark.anyio

type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type Published = Callable[[], Awaitable[list[tuple[str, Json]]]]
type Books = Callable[[], Awaitable[list[ProviderChargeRecord]]]
type BrokerUrl = Callable[[str], str]
type Reply = tuple[str | None, Json]
"""The user a reply names as its sender, and its data."""

WAIT_SECONDS = 30


@pytest.fixture
async def channel(rabbitmq_url: BrokerUrl) -> AsyncIterator[AbstractChannel]:
    """A channel to the broker as its administrator. The service's queue, which the broker's
    definitions declare and bind, is emptied afterwards."""
    async with await aio_pika.connect(rabbitmq_url("holdfast")) as connection:
        channel = await connection.channel()
        yield channel
        await (await channel.get_queue(worker.QUEUE)).purge()


async def test_a_charge_delivered_twice_charges_once_and_replies_once(
    channel: AbstractChannel,
    database_url: str,
    rabbitmq_url: BrokerUrl,
    stored_jobs: StoredJobs,
    published: Published,
    provider_books: Books,
) -> None:
    """The second copy comes as a new message, so only the ledger can stop it. Another booking's
    command is published last: once its reply is back and nothing is left to do, both copies
    have been handled and every reply has reached the broker."""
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
    # The provider's trouble is pinned off, whatever the shell exports for trying failures out.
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
    assert len(await provider_books()) == 2


async def _take_all(queue: AbstractQueue) -> list[Reply]:
    """Every reply waiting in the queue."""
    taken = []
    while (message := await queue.get(no_ack=True, fail=False)) is not None:
        taken.append((message.user_id, Envelope.model_validate_json(message.body).data))
    return taken
