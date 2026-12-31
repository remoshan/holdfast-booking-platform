"""Receives messages from RabbitMQ into the job queue.

Each delivery is stored as a job, once per message id, before it is acknowledged; the job queue
then runs and retries it.

A message is accepted only from the service that its type names. The sender is the delivery's
user id, which RabbitMQ checks against the publisher's login, so a service whose credentials
leak cannot forge another's messages, such as a successful payment. Rejected deliveries,
including all dead-lettered ones, are kept as unreadable dead jobs.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from aio_pika.abc import AbstractConnection, AbstractIncomingMessage, AbstractQueueIterator
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import delete, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging import jobs, tracing
from holdfast.messaging.envelope import Envelope, sender_of
from holdfast.messaging.records import JobRecord, JobStatus, ReceivedMessageRecord

# The kind of the dead job that keeps an unreadable delivery.
UNREADABLE = "unreadable"
DEAD_LETTERED = (
    "RabbitMQ dead-lettered this delivery. Holdfast configures no dead-letter routes, so its"
    " sender cannot be trusted."
)
# How long duplicates are recognised. A duplicate arrives if a consumer stopped before
# acknowledging a delivery, or a relay before deleting a published message, normally as soon as
# either runs again.
MESSAGE_ID_RETENTION = timedelta(days=7)
# The number of unacknowledged deliveries per consumer. One shares the work evenly between
# workers and leaves at most one delivery to return when a worker stops.
PREFETCH_COUNT = 1
STORE_RETRY_INTERVAL = timedelta(seconds=1)

logger = logging.getLogger(__name__)


class UnreadableMessageError(Exception):
    """The delivery is not a storable envelope, has the wrong sender or was dead-lettered."""


async def receive(session: AsyncSession, body: bytes, sender: str | None, now: datetime) -> None:
    """Queue the message in a delivery as a job that is due now, unless it is a duplicate.

    The message id and the job are written in the caller's transaction. Raises
    UnreadableMessageError before writing anything if the body is not a storable envelope, or
    if `sender`, the delivery's user id, is not the service that the type names. A forged
    message therefore cannot use up the id of a genuine one.
    """
    try:
        envelope = Envelope.model_validate_json(body)
        payload = envelope.model_dump(mode="json")
    # Pydantic's validation and serialisation errors are both subclasses of ValueError.
    except ValueError as error:
        raise UnreadableMessageError(str(error)) from error
    if sender != (owner := sender_of(envelope.type)):
        raise UnreadableMessageError(
            f"Only {owner} sends {envelope.type}; this one came from {sender or 'no named user'}."
        )
    first_copy = await session.scalar(
        insert(ReceivedMessageRecord)
        .values(id=envelope.id)
        .on_conflict_do_nothing()
        .returning(ReceivedMessageRecord.id)
    )
    if first_copy is not None:
        await jobs.enqueue(session, envelope.type, payload, now)


async def store_unreadable(
    session: AsyncSession,
    body: bytes,
    sender: str | None,
    error: UnreadableMessageError,
    now: datetime,
) -> UUID:
    """Store a rejected delivery as a dead job and return the job's id.

    The payload keeps the body and the sender, so requeuing the job validates the same delivery
    again.
    """
    job = JobRecord(
        kind=UNREADABLE,
        payload={"body": _storable_text(body.decode(errors="replace")), "sender": sender},
        status=JobStatus.DEAD,
        attempts=1,
        run_at=now,
        last_error=_storable_text(f"{type(error).__name__}: {error}"),
        trace_context=tracing.current_context(),
    )
    session.add(job)
    await session.flush()
    return job.id


async def retry_unreadable(session: AsyncSession, payload: jobs.Payload, now: datetime) -> None:
    """Receive an unreadable delivery again after an operator has requeued its job.

    The same checks apply, so a message from the wrong sender is rejected again and its job
    fails.
    """
    await receive(session, payload["body"].encode(), payload.get("sender"), now)


async def consume(
    connection: AbstractConnection,
    sessions: async_sessionmaker[AsyncSession],
    queue: str,
    stopping: asyncio.Event,
) -> None:
    """Store each delivery from the queue, then acknowledge it, until `stopping` is set.

    Also returns if the connection closes or RabbitMQ cancels the subscription, and raises if
    the queue does not exist; the caller then reconnects. An unreadable delivery is stored and
    acknowledged as well. Storing can only fail while the database is unavailable, so it is
    retried until it succeeds.
    """
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=PREFETCH_COUNT)
    subscribed = await channel.get_queue(queue, ensure=False)
    # If the queue is deleted, RabbitMQ cancels the subscription but keeps the connection open,
    # so only this callback ends the loop. The caller then reconnects until the queue exists
    # again.
    cancelled = asyncio.Event()
    underlay = await channel.get_underlay_channel()
    underlay.on_consumer_cancel_callbacks.add(lambda _: cancelled.set())
    async with subscribed.iterator() as deliveries:
        closer = asyncio.create_task(_close_when_set(deliveries, stopping, cancelled))
        try:
            async for delivery in deliveries:
                if not await _store(sessions, delivery, stopping):
                    # Stopped while the database is unavailable. RabbitMQ requeues the
                    # unacknowledged delivery when the connection closes.
                    return
                await delivery.ack()
        finally:
            closer.cancel()


async def delete_old_message_ids(session: AsyncSession) -> None:
    async with session.begin():
        await session.execute(
            delete(ReceivedMessageRecord).where(
                ReceivedMessageRecord.received_at < func.now() - MESSAGE_ID_RETENTION
            )
        )


async def _close_when_set(deliveries: AbstractQueueIterator, *events: asyncio.Event) -> None:
    """Close the iterator once any of the events is set.

    Closing cancels the subscription, returns a buffered delivery to the queue and ends the
    consumer's loop.
    """
    waits = [asyncio.create_task(event.wait()) for event in events]
    try:
        await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for wait in waits:
            wait.cancel()
    await deliveries.close()


async def _store(
    sessions: async_sessionmaker[AsyncSession],
    delivery: AbstractIncomingMessage,
    stopping: asyncio.Event,
) -> bool:
    """Store a delivery, retrying while the database is unavailable.

    Returns False if the worker is stopped first. Each attempt is a span in the delivery's
    trace. The span ends after the transaction, so that a failed commit also marks it as an
    error.
    """
    trace_headers = {
        key: value for key, value in delivery.headers.items() if isinstance(value, str)
    }
    attributes = {"messaging.system": "rabbitmq", "messaging.operation.type": "receive"}
    if delivery.message_id is not None:
        attributes["messaging.message.id"] = delivery.message_id
    # RabbitMQ republishes a dead-lettered message under its original user id. Holdfast
    # configures no dead-letter routes, and one that an administrator added could redirect or
    # replay another service's messages, so here the user id does not prove who the sender is.
    dead_lettered = "x-death" in delivery.headers
    sender = None if dead_lettered else delivery.user_id
    while True:
        dead_job_id: UUID | None = None
        # The routing key is the message's type.
        with tracing.span(
            f"receive {delivery.routing_key}", trace_headers, SpanKind.CONSUMER, attributes
        ) as span:
            try:
                async with sessions() as session, session.begin():
                    now = datetime.now(UTC)
                    try:
                        if dead_lettered:
                            raise UnreadableMessageError(DEAD_LETTERED)
                        await receive(session, delivery.body, sender, now)
                    except UnreadableMessageError as error:
                        span.record_exception(error)
                        span.set_status(StatusCode.ERROR, type(error).__name__)
                        dead_job_id = await store_unreadable(
                            session, delivery.body, sender, error, now
                        )
            except Exception as error:
                span.record_exception(error)
                span.set_status(StatusCode.ERROR, type(error).__name__)
                # Logged inside the span, so that the line contains the delivery's trace id.
                logger.exception("A delivery could not be stored; trying again shortly")
            else:
                if dead_job_id is not None:
                    # Do not log the body, or the error that quotes it: a forged delivery can
                    # contain anything. The dead job keeps both. The sender is safe to log,
                    # because RabbitMQ verified it.
                    logger.error(
                        "An unreadable delivery (routing key %s, message id %s, from %s) was kept "
                        "as dead job %s",
                        delivery.routing_key,
                        delivery.message_id,
                        sender or "no named user",
                        dead_job_id,
                    )
                return True
        try:
            async with asyncio.timeout(STORE_RETRY_INTERVAL.total_seconds()):
                await stopping.wait()
        except TimeoutError:
            continue
        return False


def _storable_text(text: str) -> str:
    # Postgres cannot store U+0000 in jsonb or text.
    return text.replace("\x00", "\N{REPLACEMENT CHARACTER}")
