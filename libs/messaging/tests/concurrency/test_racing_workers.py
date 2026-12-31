"""Tests of several workers of one service that share its outbox, queue and job table."""

from collections import Counter
from datetime import datetime

import aio_pika
import pytest
from aio_pika import Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.messaging.envelope import Envelope
from holdfast.messaging.jobs import Payload
from holdfast.messaging.outbox import get_exchange, publish, to_envelope
from holdfast.messaging.records import OutboxRecord
from holdfast.messaging.worker import MessagingConfig
from tests.support import (
    SENDER,
    Ping,
    Sessions,
    StoredJobs,
    count_waiting,
    eventually,
    has_items,
    has_no_jobs,
    make_worker,
    messages_ready,
    running,
)

pytestmark = pytest.mark.anyio

WORKERS = 3
MESSAGES = 200


async def test_racing_workers_handle_each_message_exactly_once(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    sessions: Sessions,
    stored_jobs: StoredJobs,
) -> None:
    """The test publishes a duplicate of every message, as a relay would after a failed commit."""
    handled: Counter[str] = Counter()

    async def handle(session: AsyncSession, payload: Payload, now: datetime) -> None:
        handled[payload["id"]] += 1

    async with sessions() as session, session.begin():
        for number in range(MESSAGES):
            await publish(session, "test.ping", Ping(number=number))
    copies = await _envelopes_in_the_outbox(sessions)
    async with await aio_pika.connect(rabbitmq_url) as connection:
        channel = await connection.channel()
        exchange = await get_exchange(channel)
        for copy in copies:
            message = Message(copy.model_dump_json().encode(), user_id=SENDER)
            await exchange.publish(message, routing_key=copy.type)
    messaging = MessagingConfig(rabbitmq_url, queue, {"test.ping": handle}, publishes=True)

    async with running(*(make_worker(database_url, messaging=messaging) for _ in range(WORKERS))):
        await eventually(lambda: has_items(handled, MESSAGES))
        await eventually(lambda: has_no_jobs(stored_jobs))

    assert handled == Counter({str(copy.id): 1 for copy in copies})
    assert await count_waiting(sessions) == 0


async def test_racing_relays_publish_each_message_exactly_once(
    database_url: str, rabbitmq_url: str, queue: str, sessions: Sessions
) -> None:
    """The messages are counted in the queue, because an inbox would drop duplicates.

    SKIP LOCKED gives each page of the outbox to one relay.
    """
    async with sessions() as session, session.begin():
        for number in range(MESSAGES):
            await publish(session, "test.ping", Ping(number=number))
    relay_only = MessagingConfig(rabbitmq_url, queue, {}, publishes=True)

    async with running(*(make_worker(database_url, messaging=relay_only) for _ in range(WORKERS))):
        await eventually(lambda: _outbox_is_empty(sessions))

    assert await messages_ready(rabbitmq_url, queue) == MESSAGES


async def _envelopes_in_the_outbox(sessions: Sessions) -> list[Envelope]:
    async with sessions() as session:
        return [to_envelope(row) for row in await session.scalars(select(OutboxRecord))]


async def _outbox_is_empty(sessions: Sessions) -> bool:
    return await count_waiting(sessions) == 0
