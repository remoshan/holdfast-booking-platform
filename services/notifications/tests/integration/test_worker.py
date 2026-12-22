"""The worker, end to end: the events the booking service's user publishes to RabbitMQ come out
as emails, received by the worker logged in as the service's own user."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import aio_pika
import pytest
from aio_pika.abc import AbstractChannel

from holdfast.messaging.envelope import Envelope
from holdfast.messaging.outbox import get_exchange
from holdfast.messaging.records import JobRecord
from holdfast.notifications import worker
from holdfast.notifications.config import WorkerSettings
from holdfast.notifications.events import BOOKING_CANCELLED, BOOKING_CONFIRMED
from holdfast.notifications.mail import Mailer

pytestmark = pytest.mark.anyio

type Json = dict[str, Any]
type Inbox = Callable[[], Awaitable[list[Json]]]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type BrokerUrl = Callable[[str], str]

WAIT_SECONDS = 30


@pytest.fixture
async def channel(rabbitmq_url: BrokerUrl) -> AsyncIterator[AbstractChannel]:
    """A channel to the broker as its administrator. The service's queue, which the broker's
    definitions declare and bind, is emptied afterwards."""
    async with await aio_pika.connect(rabbitmq_url("holdfast")) as connection:
        channel = await connection.channel()
        yield channel
        await (await channel.get_queue(worker.QUEUE)).purge()


async def test_a_confirmation_delivered_twice_is_emailed_once(
    channel: AbstractChannel,
    database_url: str,
    rabbitmq_url: BrokerUrl,
    mailer: Mailer,
    inbox: Inbox,
    stored_jobs: StoredJobs,
) -> None:
    """RabbitMQ delivers a message again when a consumer stopped before acknowledging it. The
    cancellation is published last, so once its email is out, both copies of the confirmation
    have arrived."""
    now = datetime.now(UTC)
    booking_id = uuid4()
    booking = {
        "booking_id": str(booking_id),
        "recipient": "ada@example.com",
        "resource_name": "Room 1",
        "location_name": "Central",
        "address": "Damrak 1, Amsterdam",
        "timezone": "Europe/Amsterdam",
        "start": (now + timedelta(days=1)).isoformat(),
        "end": (now + timedelta(days=1, hours=1)).isoformat(),
    }
    confirmed = Envelope(
        id=uuid4(), type=BOOKING_CONFIRMED, time=now, data=booking | {"price": 0, "currency": "EUR"}
    )
    cancelled = Envelope(id=uuid4(), type=BOOKING_CANCELLED, time=now, data=booking)
    async with await aio_pika.connect(rabbitmq_url("bookings")) as connection:
        exchange = await get_exchange(await connection.channel())
        for envelope in (confirmed, confirmed, cancelled):
            body = envelope.model_dump_json().encode()
            message = aio_pika.Message(body, user_id="bookings")
            await exchange.publish(message, routing_key=envelope.type)
    settings = WorkerSettings(
        database_url=database_url,
        rabbitmq_url=rabbitmq_url("notifications"),
        smtp_host=mailer.host,
        smtp_port=mailer.port,
        mail_from=mailer.sender,
    )

    stopping = asyncio.Event()
    running = asyncio.create_task(worker.run_worker(settings, stopping))
    try:
        async with asyncio.timeout(WAIT_SECONDS):
            while True:
                sent = {email["MessageID"] for email in await inbox()}
                if f"cancelled.{booking_id}@holdfast" in sent and await stored_jobs() == []:
                    break
                await asyncio.sleep(0.1)
    finally:
        stopping.set()
        await running

    assert sorted(email["MessageID"] for email in await inbox()) == [
        f"cancelled.{booking_id}@holdfast",
        f"confirmed.{booking_id}@holdfast",
    ]
