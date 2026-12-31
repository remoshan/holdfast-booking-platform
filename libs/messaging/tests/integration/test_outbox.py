"""Tests of the outbox and its relay against real Postgres and RabbitMQ."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

import aio_pika
import pytest
from aio_pika import DeliveryMode
from aio_pika.abc import AbstractExchange, AbstractIncomingMessage
from sqlalchemy import text

from holdfast.messaging import outbox
from holdfast.messaging.envelope import Envelope
from holdfast.messaging.inbox import receive
from holdfast.messaging.outbox import get_exchange, publish, relay
from holdfast.messaging.records import OutboxRecord
from tests.support import (
    SENDER,
    WAIT_SECONDS,
    FaultyLink,
    Ping,
    Sessions,
    StoredJobs,
    count_received,
    count_waiting,
    declare_queue,
    relay_once,
    take_all,
)

pytestmark = pytest.mark.anyio


async def test_a_message_is_sent_only_if_its_transaction_commits(
    sessions: Sessions, rabbitmq_url: str, queue: str
) -> None:
    async with sessions() as session:
        await session.begin()
        await publish(session, "test.ping", Ping(number=1))
        await session.rollback()
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=2))

    published = await relay_once(sessions, rabbitmq_url)

    [message] = await take_all(rabbitmq_url, queue)
    envelope = Envelope.model_validate_json(message.body)
    assert published == 1
    assert (envelope.type, envelope.data) == ("test.ping", {"number": 2})
    assert (message.message_id, message.type) == (str(envelope.id), "test.ping")
    assert message.user_id == SENDER
    assert message.content_type == "application/json"
    assert message.delivery_mode == DeliveryMode.PERSISTENT
    assert await count_waiting(sessions) == 0


async def test_a_message_published_again_after_its_relay_lost_its_commit_is_received_once(
    sessions: Sessions,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The relay fails after RabbitMQ has confirmed the message and before it deletes the row.

    The next pass publishes the message again, and the receiver drops the duplicate.
    """
    real_publish = outbox._publish
    commit_lost = False

    async def publish_then_lose_the_commit(
        exchange: AbstractExchange, row: OutboxRecord, sender: str | None
    ) -> None:
        nonlocal commit_lost
        await real_publish(exchange, row, sender)
        if not commit_lost:
            commit_lost = True
            raise ConnectionError("The relay lost its database before it could commit.")

    monkeypatch.setattr(outbox, "_publish", publish_then_lose_the_commit)
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=1))

    with pytest.raises(ConnectionError):
        await relay_once(sessions, rabbitmq_url)
    rows_after_the_lost_commit = await count_waiting(sessions)
    await relay_once(sessions, rabbitmq_url)
    copies = await take_all(rabbitmq_url, queue)
    for copy in copies:
        async with sessions() as session, session.begin():
            await receive(session, copy.body, copy.user_id, datetime.now(UTC))

    assert rows_after_the_lost_commit == 1
    assert len(copies) == 2
    assert len({copy.message_id for copy in copies}) == 1
    assert [job.payload["data"] for job in await stored_jobs()] == [{"number": 1}]
    assert await count_received(sessions) == 1
    assert await count_waiting(sessions) == 0


async def test_a_confirmation_cancelled_by_aiormq_rolls_the_page_back_as_a_lost_connection(
    sessions: Sessions,
    rabbitmq_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When aiormq gives up on a connection, it fails the pending confirms with CancelledError.

    The relay raises ConnectionError instead, so that its caller reconnects.
    """

    async def give_up(exchange: AbstractExchange, row: OutboxRecord, sender: str | None) -> None:
        raise asyncio.CancelledError

    monkeypatch.setattr(outbox, "_publish", give_up)
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=1))

    with pytest.raises(ConnectionError):
        await relay_once(sessions, rabbitmq_url)

    assert await count_waiting(sessions) == 1


async def test_unroutable_messages_wait_without_holding_back_the_others(
    sessions: Sessions,
    rabbitmq_url: str,
    queue: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three messages of an unbound type fill more than a page ahead of one that can be routed.

    The relay pages past them, and publishes them once a queue is bound to their type.
    """
    monkeypatch.setattr(outbox, "PAGE_SIZE", 2)
    async with sessions() as session, session.begin():
        for number in range(3):
            await publish(session, "test.unbound", Ping(number=number))
        await publish(session, "test.ping", Ping(number=3))

    first_pass = await relay_once(sessions, rabbitmq_url)
    routed_at_once = await take_all(rabbitmq_url, queue)
    waiting = await count_waiting(sessions)
    await declare_queue(rabbitmq_url, queue, "test.unbound")
    second_pass = await relay_once(sessions, rabbitmq_url)
    routed_later = await take_all(rabbitmq_url, queue)

    assert (first_pass, waiting, second_pass) == (1, 3, 3)
    assert _numbers(routed_at_once) == [3]
    assert sorted(_numbers(routed_later)) == [0, 1, 2]
    assert await count_waiting(sessions) == 0


@pytest.mark.parametrize(
    ("sender", "named"), [("other", "other"), (None, "no named user")], ids=["other", "none"]
)
async def test_a_relay_logged_in_as_another_service_leaves_its_messages_waiting(
    sessions: Sessions,
    rabbitmq_url: str,
    queue: str,
    caplog: pytest.LogCaptureFixture,
    sender: str | None,
    named: str,
) -> None:
    """Receivers would store the messages as dead jobs that fail on every replay.

    The messages wait in the outbox until the relay logs in as the service that sends them.
    """
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=1))

    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await get_exchange(await connection.channel(on_return_raises=True))
        published = await relay(sessions, exchange, sender, asyncio.Event())

    assert published == 0
    assert await count_waiting(sessions) == 1
    assert await take_all(rabbitmq_url, queue) == []
    assert [(record.levelno, record.getMessage()) for record in caplog.records] == [
        (
            logging.ERROR,
            f"Only test may send messages of type test.ping, and the relay logs in as {named}; 1"
            " of them wait in the outbox",
        )
    ]


async def test_a_page_sent_to_an_unresponsive_broker_rolls_back_within_its_timeout(
    sessions: Sessions,
    rabbitmq_url: str,
    rabbitmq_link_url: str,
    rabbitmq_link: FaultyLink,
    queue: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Without the timeout, a silent broker would keep the transaction open and its rows locked."""
    monkeypatch.setattr(outbox, "PUBLISH_TIMEOUT", timedelta(seconds=0.5))
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=1))

    async with await aio_pika.connect(rabbitmq_link_url) as connection:
        exchange = await get_exchange(await connection.channel(on_return_raises=True))
        rabbitmq_link.stall()
        async with asyncio.timeout(WAIT_SECONDS):
            with pytest.raises(TimeoutError):
                await relay(sessions, exchange, SENDER, asyncio.Event())
        rows_while_silent = await count_waiting(sessions)
        open_transactions = await _idle_in_transaction(sessions)
        rabbitmq_link.restore()
    published_later = await relay_once(sessions, rabbitmq_url)

    assert (rows_while_silent, open_transactions) == (1, 0)
    assert published_later == 1
    assert _numbers(await take_all(rabbitmq_url, queue))[-1:] == [1]
    assert await count_waiting(sessions) == 0


def _numbers(messages: list[AbstractIncomingMessage]) -> list[int]:
    return [Envelope.model_validate_json(message.body).data["number"] for message in messages]


async def _idle_in_transaction(sessions: Sessions) -> int:
    async with sessions() as session:
        return (
            await session.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                    " AND state = 'idle in transaction'"
                )
            )
            or 0
        )
