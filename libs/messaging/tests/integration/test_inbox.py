"""Tests of the inbox against real Postgres and RabbitMQ."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import aio_pika
import pytest
from aio_pika import Message
from sqlalchemy import select, text

from holdfast.messaging import inbox
from holdfast.messaging.envelope import Envelope
from holdfast.messaging.inbox import (
    DEAD_LETTERED,
    UNREADABLE,
    UnreadableMessageError,
    delete_old_message_ids,
    receive,
    retry_unreadable,
)
from holdfast.messaging.jobs import Payload, run_next_job
from holdfast.messaging.outbox import EXCHANGE, get_exchange
from holdfast.messaging.records import JobRecord, JobStatus, ReceivedMessageRecord
from holdfast.messaging.worker import MessagingConfig
from tests.support import (
    SENDER,
    FaultyLink,
    Sessions,
    StoredJobs,
    Worker,
    count_received,
    declare_queue,
    envelope_recorder,
    eventually,
    has_items,
    has_jobs,
    has_no_jobs,
    make_worker,
    messages_ready,
    running,
)

pytestmark = pytest.mark.anyio


async def test_duplicate_deliveries_of_a_message_become_one_job(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """A duplicate is dropped both while the first job is queued and after it has run."""
    envelope = _envelope()
    for _ in range(2):
        await _receive(sessions, envelope.model_dump_json().encode())
    [job] = await stored_jobs()

    await run_next_job(sessions, {"test.ping": _do_nothing}, datetime.now(UTC))
    await _receive(sessions, envelope.model_dump_json().encode())

    assert (job.kind, job.payload) == ("test.ping", envelope.model_dump(mode="json"))
    assert await stored_jobs() == []


async def test_received_ids_are_forgotten_after_seven_days(sessions: Sessions) -> None:
    async with sessions() as session, session.begin():
        for days_ago in (8, 6):
            session.add(
                ReceivedMessageRecord(
                    id=uuid4(), received_at=datetime.now(UTC) - timedelta(days=days_ago)
                )
            )

    async with sessions() as session:
        await delete_old_message_ids(session)

    async with sessions() as session:
        kept = await session.scalars(select(ReceivedMessageRecord.received_at))
        assert [(datetime.now(UTC) - received_at).days for received_at in kept] == [6]


async def test_a_delivery_stored_but_not_acknowledged_is_redelivered_and_becomes_one_job(
    database_url: str,
    rabbitmq_url: str,
    rabbitmq_link_url: str,
    rabbitmq_link: FaultyLink,
    queue: str,
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The link drops after the store has committed and before the acknowledgement.

    RabbitMQ redelivers the message, and the inbox drops it because its id is already stored.
    """
    handled: list[Payload] = []
    store = inbox._store
    dropped = False

    async def store_then_drop_the_link(*args: Any) -> bool:
        nonlocal dropped
        stored = await store(*args)
        if not dropped:
            dropped = True
            rabbitmq_link.cut()
            asyncio.get_running_loop().call_later(0.5, rabbitmq_link.restore)
        return stored

    monkeypatch.setattr(inbox, "_store", store_then_drop_the_link)
    envelope = _envelope()

    async with running(_consumer(database_url, rabbitmq_link_url, queue, handled)):
        await _deliver(rabbitmq_url, envelope.model_dump_json().encode())
        await eventually(lambda: has_items(handled))
        await eventually(lambda: _no_messages_left(rabbitmq_url, queue))
        await asyncio.sleep(0.5)  # Time for a second job to run, if one was stored.

    assert dropped
    assert [payload["id"] for payload in handled] == [str(envelope.id)]
    assert await count_received(sessions) == 1


async def test_without_its_database_a_consumer_holds_its_delivery_until_it_can_store_it(
    database_link_url: str,
    database_link: FaultyLink,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The delivery stays unacknowledged while the database is unavailable, so it cannot be lost.

    The consumer retries the store without closing its connection to RabbitMQ, which the last
    assertion checks.
    """
    handled: list[Payload] = []

    async with running(_consumer(database_link_url, rabbitmq_url, queue, handled)):
        database_link.cut()
        await _deliver(rabbitmq_url, _envelope().model_dump_json().encode())
        await eventually(lambda: _no_messages_left(rabbitmq_url, queue))
        await asyncio.sleep(0.5)  # Time for several failed attempts.
        jobs_during_the_outage = await stored_jobs()
        database_link.restore()
        await eventually(lambda: has_items(handled))

    assert jobs_during_the_outage == []
    assert len(handled) == 1
    assert await _no_messages_left(rabbitmq_url, queue)
    assert not [record for record in caplog.records if "connecting" in record.getMessage()]


async def test_a_worker_stopped_while_it_cannot_store_a_delivery_requeues_it(
    database_link_url: str,
    database_link: FaultyLink,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
) -> None:
    """The worker must stop without waiting for the database.

    It must not acknowledge the delivery either, because that would lose it.
    """
    async with running(_consumer(database_link_url, rabbitmq_url, queue, [])):
        database_link.cut()
        await _deliver(rabbitmq_url, _envelope().model_dump_json().encode())
        await eventually(lambda: _no_messages_left(rabbitmq_url, queue))
        await asyncio.sleep(0.5)  # Time for several failed attempts.

    assert await messages_ready(rabbitmq_url, queue) == 1
    assert await stored_jobs() == []


async def test_a_consumer_whose_queue_is_deleted_subscribes_again_once_it_exists(
    database_url: str, rabbitmq_url: str, queue: str
) -> None:
    """RabbitMQ cancels the consumer of a deleted queue but keeps the connection open.

    The service may not declare the queue, so the consumer reconnects until the broker has
    declared it again. Otherwise the queue's messages would wait until the worker restarts.
    """
    handled: list[Payload] = []
    first, second = _envelope(), _envelope()

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(rabbitmq_url, first.model_dump_json().encode())
        await eventually(lambda: has_items(handled))
        async with await aio_pika.connect(rabbitmq_url) as connection:
            await (await connection.channel()).queue_delete(queue)
        await declare_queue(rabbitmq_url, queue, "test.ping")
        await eventually(lambda: _is_consumed(rabbitmq_url, queue))
        await _deliver(rabbitmq_url, second.model_dump_json().encode())
        await eventually(lambda: has_items(handled, 2))

    assert [payload["id"] for payload in handled] == [str(first.id), str(second.id)]


async def test_an_envelope_too_deep_to_store_is_kept_as_a_dead_job_and_the_next_is_received(
    database_url: str, rabbitmq_url: str, queue: str, stored_jobs: StoredJobs
) -> None:
    """Data this deep can be parsed but not serialised, so its job could never be stored.

    The body becomes a dead job instead. Endless retries would block the deliveries behind it.
    """
    handled: list[Payload] = []
    deep = (
        f'{{"id": "{uuid4()}", "type": "test.ping", "time": "{datetime.now(UTC).isoformat()}",'
        f' "data": {{"rooms": {"[" * 150}{"]" * 150}}}}}'
    )

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(rabbitmq_url, deep.encode())
        await _deliver(rabbitmq_url, _envelope().model_dump_json().encode())
        await eventually(lambda: has_items(handled))

    [dead_job] = await stored_jobs()
    assert (dead_job.kind, dead_job.status) == (UNREADABLE, JobStatus.DEAD)
    assert len(handled) == 1


async def test_an_unreadable_delivery_is_kept_as_a_dead_job_and_not_delivered_again(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is logged at ERROR for alerting, but without its body, which the sender controls."""
    handled: list[Payload] = []

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(rabbitmq_url, b"not an envelope", message_id="message-1")
        await eventually(lambda: has_jobs(stored_jobs))

    [dead_job] = await stored_jobs()
    assert (dead_job.kind, dead_job.status, dead_job.payload) == (
        UNREADABLE,
        JobStatus.DEAD,
        {"body": "not an envelope", "sender": SENDER},
    )
    assert (dead_job.last_error or "").startswith("UnreadableMessageError: ")
    assert handled == []
    assert await _no_messages_left(rabbitmq_url, queue)
    assert [
        record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
    ] == [
        "An unreadable delivery (routing key test.ping, message id message-1, from test) was kept"
        f" as dead job {dead_job.id}"
    ]
    assert "not an envelope" not in caplog.text


@pytest.mark.parametrize("sender", ["other", None], ids=["another user", "no user"])
async def test_a_message_from_the_wrong_sender_is_refused_before_its_id_is_recorded(
    sessions: Sessions, stored_jobs: StoredJobs, sender: str | None
) -> None:
    """The consumer commits the transaction that refused a delivery, to store it as a dead job.

    If that transaction also recorded the message id, a forged message with a real message's id
    would make the inbox drop the real one as a duplicate.
    """
    async with sessions() as session, session.begin():
        with pytest.raises(UnreadableMessageError, match=r"^Only test sends test\.ping; this one "):
            await receive(
                session, _envelope().model_dump_json().encode(), sender, datetime.now(UTC)
            )

    assert await stored_jobs() == []
    assert await count_received(sessions) == 0


@pytest.mark.parametrize(
    ("message_type", "sender", "named"),
    [("other.ping", SENDER, SENDER), ("test.ping", None, "no named user")],
    ids=["another service's type", "no sender"],
)
async def test_a_delivery_from_the_wrong_sender_is_kept_as_a_dead_job(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
    message_type: str,
    sender: str | None,
    named: str,
) -> None:
    """The sender, which RabbitMQ has verified, must be the service that the message type names.

    The log line names the sender, and a real message with the same id is accepted afterwards.
    """
    handled: list[Payload] = []
    forged = Envelope(id=uuid4(), type=message_type, time=datetime.now(UTC), data={"number": 1})
    real = Envelope(id=forged.id, type="test.ping", time=datetime.now(UTC), data={"number": 2})
    await declare_queue(rabbitmq_url, queue, "test.ping", "other.ping")

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(
            rabbitmq_url,
            forged.model_dump_json().encode(),
            str(forged.id),
            routing_key=message_type,
            sender=sender,
        )
        await _deliver(rabbitmq_url, real.model_dump_json().encode(), str(real.id))
        await eventually(lambda: has_items(handled))

    [dead_job] = await stored_jobs()
    assert (dead_job.kind, dead_job.status, dead_job.payload) == (
        UNREADABLE,
        JobStatus.DEAD,
        {"body": forged.model_dump_json(), "sender": sender},
    )
    owner = message_type.partition(".")[0]
    assert dead_job.last_error == (
        f"UnreadableMessageError: Only {owner} sends {message_type}; this one came from {named}."
    )
    assert handled == [real.model_dump(mode="json")]
    assert [
        record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
    ] == [
        f"An unreadable delivery (routing key {message_type}, message id {forged.id}, from"
        f" {named}) was kept as dead job {dead_job.id}"
    ]


async def test_requeuing_a_dead_delivery_never_accepts_a_message_from_the_wrong_sender(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """An operator may replay every dead job after a fix, forged messages included.

    Each replay validates the delivery again with its stored sender, so a forged message fails
    again and its handler never runs.
    """
    handled: list[Payload] = []
    async with sessions() as session, session.begin():
        session.add(
            JobRecord(
                kind=UNREADABLE,
                payload={"body": _envelope().model_dump_json(), "sender": "other"},
                status=JobStatus.DEAD,
                attempts=1,
                run_at=datetime.now(UTC),
                last_error="UnreadableMessageError: Only test sends test.ping",
            )
        )
        # The statement that the README gives operators for replaying a dead job, without its
        # WHERE clause.
        await session.execute(
            text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now()")
        )

    ran = await run_next_job(
        sessions,
        {UNREADABLE: retry_unreadable, "test.ping": envelope_recorder(handled)},
        datetime.now(UTC),
    )

    [job] = await stored_jobs()
    assert ran
    assert handled == []
    assert (job.kind, job.status, job.attempts) == (UNREADABLE, JobStatus.QUEUED, 1)
    assert "Only test sends test.ping; this one came from other." in (job.last_error or "")
    assert await count_received(sessions) == 0


async def test_a_dead_delivery_that_a_fix_makes_readable_is_received_once_requeued(
    database_url: str, rabbitmq_url: str, queue: str, sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """The stored body is a valid envelope, as if a fix had made the service able to read it.

    The replayed job runs through the worker's own handlers.
    """
    envelope = _envelope()
    async with sessions() as session, session.begin():
        session.add(
            JobRecord(
                kind=UNREADABLE,
                payload={"body": envelope.model_dump_json(), "sender": SENDER},
                status=JobStatus.DEAD,
                attempts=1,
                run_at=datetime.now(UTC),
                last_error="UnreadableMessageError: before the fix",
            )
        )
        # The statement that the README gives operators for replaying a dead job, without its
        # WHERE clause.
        await session.execute(
            text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now()")
        )
    handled: list[Payload] = []

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await eventually(lambda: has_items(handled))
        await eventually(lambda: has_no_jobs(stored_jobs))

    assert [payload["id"] for payload in handled] == [str(envelope.id)]


async def test_a_delivery_rabbitmq_dead_lettered_is_kept_as_a_dead_job_without_a_sender(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RabbitMQ republishes a dead-lettered message under its original user id.

    Only the broker's administrator can configure a dead-letter route, and could use one to
    redirect or replay another service's messages. Holdfast configures none, so the user id
    proves nothing here. The job keeps no sender, so replaying it fails as well.
    """
    handled: list[Payload] = []
    genuine = _envelope()
    parking = f"{queue}-parking"

    try:
        async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
            async with await aio_pika.connect(rabbitmq_url) as connection:
                channel = await connection.channel()
                await channel.declare_queue(
                    parking,
                    durable=True,
                    arguments={
                        "x-dead-letter-exchange": EXCHANGE,
                        "x-dead-letter-routing-key": "test.ping",
                        "x-message-ttl": 50,
                    },
                )
                body = genuine.model_dump_json().encode()
                message = Message(body, message_id=str(genuine.id), user_id=SENDER)
                await channel.default_exchange.publish(message, routing_key=parking)
            await eventually(lambda: has_jobs(stored_jobs))
    finally:
        async with await aio_pika.connect(rabbitmq_url) as connection:
            await (await connection.channel()).queue_delete(parking)

    [dead_job] = await stored_jobs()
    assert (dead_job.kind, dead_job.status, dead_job.payload) == (
        UNREADABLE,
        JobStatus.DEAD,
        {"body": genuine.model_dump_json(), "sender": None},
    )
    assert dead_job.last_error == f"UnreadableMessageError: {DEAD_LETTERED}"
    assert handled == []
    assert [
        record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
    ] == [
        f"An unreadable delivery (routing key test.ping, message id {genuine.id}, from no named"
        f" user) was kept as dead job {dead_job.id}"
    ]


def _envelope() -> Envelope:
    return Envelope(id=uuid4(), type="test.ping", time=datetime.now(UTC), data={"number": 1})


async def _receive(sessions: Sessions, body: bytes) -> None:
    async with sessions() as session, session.begin():
        await receive(session, body, SENDER, datetime.now(UTC))


async def _do_nothing(*_: object) -> None:
    pass


def _consumer(database_url: str, rabbitmq_url: str, queue: str, handled: list[Payload]) -> Worker:
    """Return a worker that receives test.ping messages and appends each to `handled`."""
    messages = {"test.ping": envelope_recorder(handled)}
    messaging = MessagingConfig(rabbitmq_url, queue, messages, publishes=False)
    return make_worker(database_url, messaging=messaging)


async def _deliver(
    rabbitmq_url: str,
    body: bytes,
    message_id: str | None = None,
    *,
    routing_key: str = "test.ping",
    sender: str | None = SENDER,
) -> None:
    """Publish a message directly to the exchange, without the outbox.

    RabbitMQ rejects any sender but the user of the connection, so `sender` must be that user
    or None.
    """
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await get_exchange(await connection.channel())
        message = Message(body, message_id=message_id, user_id=sender)
        await exchange.publish(message, routing_key=routing_key)


async def _no_messages_left(rabbitmq_url: str, queue: str) -> bool:
    return await messages_ready(rabbitmq_url, queue) == 0


async def _is_consumed(rabbitmq_url: str, queue: str) -> bool:
    """Return whether the queue exists and has a consumer."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        try:
            declared = await (await connection.channel()).declare_queue(queue, passive=True)
        except aio_pika.exceptions.ChannelNotFoundEntity:
            return False
        result = declared.declaration_result
        return result is not None and bool(result.consumer_count)
