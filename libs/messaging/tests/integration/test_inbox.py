"""The inbox against real Postgres and RabbitMQ: every message becomes one job however many copies
arrive, a delivery stored but never acknowledged comes back and still makes one job, a consumer
without its database holds its delivery until it can store it and hands it back if stopped, a
consumer whose queue is deleted subscribes again once the broker has it back, an unreadable
delivery is kept as a dead job that can be read again after a fix, and so is a delivery the
service its type names did not send, or that RabbitMQ dead-lettered, which no replay lets in."""

import asyncio
import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import aio_pika
import pytest
from aio_pika import Message
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging import inbox
from holdfast.messaging.envelope import Envelope
from holdfast.messaging.inbox import (
    DEAD_LETTERED,
    UNREADABLE,
    UnreadableMessageError,
    forget_received,
    receive,
    receive_again,
)
from holdfast.messaging.jobs import Handler, Payload, run_next_job
from holdfast.messaging.outbox import EXCHANGE, get_exchange
from holdfast.messaging.records import JobRecord, JobStatus, ReceivedMessageRecord
from holdfast.messaging.worker import Messaging, run_worker
from tests.support import (
    SENDER,
    FaultyLink,
    StoredJobs,
    Worker,
    declare_queue,
    eventually,
    running,
)

pytestmark = pytest.mark.anyio

type Sessions = async_sessionmaker[AsyncSession]


async def test_a_message_becomes_one_job_however_many_copies_arrive(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """A copy is dropped whether the first one's job is still queued or has already run."""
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
        await forget_received(session)

    async with sessions() as session:
        kept = await session.scalars(select(ReceivedMessageRecord.received_at))
        assert [(datetime.now(UTC) - received_at).days for received_at in kept] == [6]


async def test_a_delivery_stored_but_not_acknowledged_comes_back_and_makes_one_job(
    database_url: str,
    rabbitmq_url: str,
    rabbitmq_url_through: str,
    rabbitmq_link: FaultyLink,
    queue: str,
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The link to RabbitMQ drops after the store commits and before the acknowledgement: RabbitMQ
    delivers the message again, and its id, already stored, drops the copy."""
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

    async with running(_consumer(database_url, rabbitmq_url_through, queue, handled)):
        await _deliver(rabbitmq_url, envelope.model_dump_json().encode())
        await eventually(lambda: _was_handled(handled))
        await eventually(lambda: _no_messages_left(rabbitmq_url, queue))
        await asyncio.sleep(0.5)  # Time enough to store a copy, if one slipped through.

    assert dropped
    assert [payload["id"] for payload in handled] == [str(envelope.id)]
    assert await _count(sessions, ReceivedMessageRecord) == 1


async def test_without_its_database_a_consumer_holds_its_delivery_until_it_can_store_it(
    database_url_through: str,
    database_link: FaultyLink,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The delivery stays with the consumer, unacknowledged, so nothing is lost or counted while
    the database is away, and it is stored the moment the database is back. The consumer keeps its
    connection to RabbitMQ throughout: it retries the store in place."""
    handled: list[Payload] = []

    async with running(_consumer(database_url_through, rabbitmq_url, queue, handled)):
        database_link.cut()
        await _deliver(rabbitmq_url, _envelope().model_dump_json().encode())
        await eventually(lambda: _no_messages_left(rabbitmq_url, queue))
        await asyncio.sleep(0.5)  # The consumer keeps failing to store it meanwhile.
        jobs_while_away = await stored_jobs()
        database_link.restore()
        await eventually(lambda: _was_handled(handled))

    assert jobs_while_away == []
    assert len(handled) == 1
    assert await _no_messages_left(rabbitmq_url, queue)
    assert not [record for record in caplog.records if "lost RabbitMQ" in record.getMessage()]


async def test_a_worker_stopped_while_it_cannot_store_a_delivery_hands_it_back(
    database_url_through: str,
    database_link: FaultyLink,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
) -> None:
    """It must neither acknowledge a delivery it could not store, which would lose it, nor wait
    for the database before it stops."""

    async with running(_consumer(database_url_through, rabbitmq_url, queue, [])):
        database_link.cut()
        await _deliver(rabbitmq_url, _envelope().model_dump_json().encode())
        await eventually(lambda: _no_messages_left(rabbitmq_url, queue))
        await asyncio.sleep(0.5)  # The consumer keeps failing to store it meanwhile.

    assert await _ready(rabbitmq_url, queue) == 1
    assert await stored_jobs() == []


async def test_a_consumer_whose_queue_is_deleted_subscribes_again_once_it_is_back(
    database_url: str, rabbitmq_url: str, queue: str
) -> None:
    """Deleting a queue, from the management UI for example, makes RabbitMQ cancel its consumer and
    keep the connection open. The service may not declare the queue, so the consumer connects again
    until the broker has it back, as its definitions declare it when it next starts, and then
    subscribes, or every message of its types would wait until the worker restarted."""
    handled: list[Payload] = []
    first, second = _envelope(), _envelope()

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(rabbitmq_url, first.model_dump_json().encode())
        await eventually(lambda: _was_handled(handled))
        async with await aio_pika.connect(rabbitmq_url) as connection:
            await (await connection.channel()).queue_delete(queue)
        await _bind(rabbitmq_url, queue)
        await eventually(lambda: _is_consumed(rabbitmq_url, queue))
        await _deliver(rabbitmq_url, second.model_dump_json().encode())
        await eventually(lambda: _handled_twice(handled))

    assert [payload["id"] for payload in handled] == [str(first.id), str(second.id)]


async def test_an_envelope_too_deep_to_store_is_buried_and_the_next_message_is_received(
    database_url: str, rabbitmq_url: str, queue: str, stored_jobs: StoredJobs
) -> None:
    """Data nested deeper than the envelope allows could be read, but not stored again. Buried at
    once, it cannot hold up the deliveries behind it."""
    handled: list[Payload] = []
    deep = (
        f'{{"id": "{uuid4()}", "type": "test.ping", "time": "{datetime.now(UTC).isoformat()}",'
        f' "data": {{"rooms": {"[" * 150}{"]" * 150}}}}}'
    )

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(rabbitmq_url, deep.encode())
        await _deliver(rabbitmq_url, _envelope().model_dump_json().encode())
        await eventually(lambda: _was_handled(handled))

    [buried] = await stored_jobs()
    assert (buried.kind, buried.status) == (UNREADABLE, JobStatus.DEAD)
    assert len(handled) == 1


async def test_an_unreadable_delivery_is_kept_as_a_dead_job_and_not_delivered_again(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """It is logged at ERROR, so that alerting sees it, though without its body, which a forged
    delivery could fill with anything."""
    handled: list[Payload] = []

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(rabbitmq_url, b"not an envelope", message_id="message-1")
        await eventually(lambda: _has_jobs(stored_jobs))

    [buried] = await stored_jobs()
    assert (buried.kind, buried.status, buried.payload) == (
        UNREADABLE,
        JobStatus.DEAD,
        {"body": "not an envelope", "sender": SENDER},
    )
    assert (buried.last_error or "").startswith("UnreadableMessageError: ")
    assert handled == []
    assert await _no_messages_left(rabbitmq_url, queue)
    assert [
        record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
    ] == [
        "An unreadable delivery (routing key test.ping, message id message-1, from test) was kept"
        f" as dead job {buried.id}"
    ]
    assert "not an envelope" not in caplog.text


@pytest.mark.parametrize("sender", ["other", None], ids=["another user", "no user"])
async def test_a_message_its_types_service_did_not_send_is_refused_before_its_id_is_recorded(
    sessions: Sessions, stored_jobs: StoredJobs, sender: str | None
) -> None:
    """The consumer buries a refused delivery in the transaction it was refused in, which then
    commits, as here: had the id been recorded, a forgery that reuses a real message's id would
    get the real one dropped as its copy."""
    async with sessions() as session, session.begin():
        with pytest.raises(UnreadableMessageError, match=r"^Only test sends test\.ping; this one "):
            await receive(
                session, _envelope().model_dump_json().encode(), sender, datetime.now(UTC)
            )

    assert await stored_jobs() == []
    assert await _count(sessions, ReceivedMessageRecord) == 0


@pytest.mark.parametrize(
    ("message_type", "sender", "named"),
    [("other.ping", SENDER, SENDER), ("test.ping", None, "no named user")],
    ids=["another service's type", "no sender"],
)
async def test_a_delivery_its_types_service_did_not_send_is_kept_as_a_dead_job(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
    message_type: str,
    sender: str | None,
    named: str,
) -> None:
    """The user the delivery names as its sender, which RabbitMQ checked against the publisher's
    login, must be the service the message's type begins with. The line logged names the user, and
    the real message the forgery took its id from still gets through after it."""
    handled: list[Payload] = []
    forged = Envelope(id=uuid4(), type=message_type, time=datetime.now(UTC), data={"number": 1})
    real = Envelope(id=forged.id, type="test.ping", time=datetime.now(UTC), data={"number": 2})
    await _bind(rabbitmq_url, queue, ["test.ping", "other.ping"])

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await _deliver(
            rabbitmq_url,
            forged.model_dump_json().encode(),
            str(forged.id),
            routing_key=message_type,
            sender=sender,
        )
        await _deliver(rabbitmq_url, real.model_dump_json().encode(), str(real.id))
        await eventually(lambda: _was_handled(handled))

    [buried] = await stored_jobs()
    assert (buried.kind, buried.status, buried.payload) == (
        UNREADABLE,
        JobStatus.DEAD,
        {"body": forged.model_dump_json(), "sender": sender},
    )
    owner = message_type.partition(".")[0]
    assert buried.last_error == (
        f"UnreadableMessageError: Only {owner} sends {message_type}; this one came from {named}."
    )
    assert handled == [real.model_dump(mode="json")]
    assert [
        record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
    ] == [
        f"An unreadable delivery (routing key {message_type}, message id {forged.id}, from"
        f" {named}) was kept as dead job {buried.id}"
    ]


async def test_requeuing_a_buried_delivery_never_lets_in_a_message_its_sender_could_not_send(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """Replaying every dead job, as an operator might after a fix, reads each buried delivery as
    sent by the same user: a forged one fails again, like any job that fails, and its handler
    never runs."""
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
        # The replay statement from the README.
        await session.execute(
            text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now()")
        )

    ran = await run_next_job(
        sessions, {UNREADABLE: receive_again, "test.ping": _recorder(handled)}, datetime.now(UTC)
    )

    [job] = await stored_jobs()
    assert ran
    assert handled == []
    assert (job.kind, job.status, job.attempts) == (UNREADABLE, JobStatus.QUEUED, 1)
    assert "Only test sends test.ping; this one came from other." in (job.last_error or "")
    assert await _count(sessions, ReceivedMessageRecord) == 0


async def test_a_buried_delivery_that_can_be_read_after_a_fix_is_received_once_requeued(
    database_url: str, rabbitmq_url: str, queue: str, sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """The body here is an envelope, as it would be once a fix lets the service read it. The
    worker's own handlers run the replayed job."""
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
        # The replay statement from the README.
        await session.execute(
            text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now()")
        )
    handled: list[Payload] = []

    async with running(_consumer(database_url, rabbitmq_url, queue, handled)):
        await eventually(lambda: _was_handled(handled))
        await eventually(lambda: _queue_is_empty(stored_jobs))

    assert [payload["id"] for payload in handled] == [str(envelope.id)]


async def test_a_delivery_rabbitmq_dead_lettered_is_kept_as_a_dead_job_without_a_sender(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """RabbitMQ re-publishes a dead-lettered message under the user that first sent it, to the
    exchange and routing key the queue it left names, so whoever may give a queue that route,
    which only the broker's administrator may, could re-route or replay another service's
    messages. Holdfast dead-letters nothing, so the delivery vouches for no sender: it is
    buried with none, which no replay lets in."""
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
            await eventually(lambda: _has_jobs(stored_jobs))
    finally:
        async with await aio_pika.connect(rabbitmq_url) as connection:
            await (await connection.channel()).queue_delete(parking)

    [buried] = await stored_jobs()
    assert (buried.kind, buried.status, buried.payload) == (
        UNREADABLE,
        JobStatus.DEAD,
        {"body": genuine.model_dump_json(), "sender": None},
    )
    assert buried.last_error == f"UnreadableMessageError: {DEAD_LETTERED}"
    assert handled == []
    assert [
        record.getMessage() for record in caplog.records if record.levelno == logging.ERROR
    ] == [
        f"An unreadable delivery (routing key test.ping, message id {genuine.id}, from no named"
        f" user) was kept as dead job {buried.id}"
    ]


def _envelope() -> Envelope:
    return Envelope(id=uuid4(), type="test.ping", time=datetime.now(UTC), data={"number": 1})


async def _receive(sessions: Sessions, body: bytes) -> None:
    async with sessions() as session, session.begin():
        await receive(session, body, SENDER, datetime.now(UTC))


async def _do_nothing(*_: object) -> None:
    pass


def _recorder(handled: list[Payload]) -> Handler:
    async def record(session: AsyncSession, payload: Payload, now: datetime) -> None:
        handled.append(payload)

    return record


def _consumer(database_url: str, rabbitmq_url: str, queue: str, handled: list[Payload]) -> Worker:
    """A worker that receives test.ping messages and records each one it handles."""
    messaging = Messaging(rabbitmq_url, queue, {"test.ping": _recorder(handled)}, publishes=False)

    async def run(stopping: asyncio.Event) -> None:
        await run_worker(
            database_url=database_url,
            jobs={},
            longest_job=timedelta(0),
            daily=[],
            messaging=messaging,
            stopping=stopping,
        )

    return run


async def _bind(
    rabbitmq_url: str, queue: str, message_types: Collection[str] = ("test.ping",)
) -> None:
    """Declare the test's queue and bind it to the types given, as the broker does from its
    definitions: again once a test deleted it, or to more types than the fixture's one."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        await declare_queue(await connection.channel(), queue, message_types)


async def _deliver(
    rabbitmq_url: str,
    body: bytes,
    message_id: str | None = None,
    *,
    routing_key: str = "test.ping",
    sender: str | None = SENDER,
) -> None:
    """Publish straight to the exchange, as `sender`: RabbitMQ refuses any user but the one the
    connection logged in as, so a test names that one, or none."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await get_exchange(await connection.channel())
        message = Message(body, message_id=message_id, user_id=sender)
        await exchange.publish(message, routing_key=routing_key)


async def _no_messages_left(rabbitmq_url: str, queue: str) -> bool:
    """Whether the queue holds nothing ready for a consumer. A delivery that a consumer holds,
    unacknowledged, is not ready; one it gave back, or that a closed connection returned, is."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).declare_queue(queue, passive=True)
        result = declared.declaration_result
        return result is not None and result.message_count == 0


async def _ready(rabbitmq_url: str, queue: str) -> int:
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).declare_queue(queue, passive=True)
        result = declared.declaration_result
        return 0 if result is None else result.message_count or 0


async def _is_consumed(rabbitmq_url: str, queue: str) -> bool:
    """Whether the queue exists and a consumer has subscribed to it."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        try:
            declared = await (await connection.channel()).declare_queue(queue, passive=True)
        except aio_pika.exceptions.ChannelNotFoundEntity:
            return False
        result = declared.declaration_result
        return result is not None and bool(result.consumer_count)


async def _was_handled(handled: list[Payload]) -> bool:
    return bool(handled)


async def _handled_twice(handled: list[Payload]) -> bool:
    return len(handled) == 2


async def _queue_is_empty(stored_jobs: StoredJobs) -> bool:
    return not await stored_jobs()


async def _has_jobs(stored_jobs: StoredJobs) -> bool:
    return bool(await stored_jobs())


async def _count(sessions: Sessions, record: type[ReceivedMessageRecord]) -> int:
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(record)) or 0
