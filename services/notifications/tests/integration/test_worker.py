"""End-to-end test of the worker: events published to RabbitMQ are sent as emails.

The events are published and received as the two services' own RabbitMQ users.
"""

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import aio_pika
import pytest

from holdfast.messaging.envelope import Envelope
from holdfast.messaging.outbox import get_exchange
from holdfast.notifications import worker
from holdfast.notifications.config import WorkerSettings
from holdfast.notifications.events import BOOKING_CANCELLED, BOOKING_CONFIRMED
from holdfast.notifications.mailer import Mailer
from tests.support import BrokerUrl, SentEmails, StoredJobs, booking_data

pytestmark = pytest.mark.anyio

WAIT_SECONDS = 30


async def test_a_confirmation_delivered_twice_is_emailed_once(
    database_url: str,
    rabbitmq_url: BrokerUrl,
    mailer: Mailer,
    sent_emails: SentEmails,
    stored_jobs: StoredJobs,
) -> None:
    """RabbitMQ redelivers a message when a consumer stops before acknowledging it.

    The cancellation is published last, so its email shows that both copies of the confirmation
    have arrived.
    """
    now = datetime.now(UTC)
    booking = booking_data(start=now + timedelta(days=1))
    booking_id = booking["booking_id"]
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
                sent = {email["MessageID"] for email in await sent_emails()}
                if f"cancelled.{booking_id}@holdfast" in sent and await stored_jobs() == []:
                    break
                await asyncio.sleep(0.1)
    finally:
        stopping.set()
        await running

    assert sorted(email["MessageID"] for email in await sent_emails()) == [
        f"cancelled.{booking_id}@holdfast",
        f"confirmed.{booking_id}@holdfast",
    ]
