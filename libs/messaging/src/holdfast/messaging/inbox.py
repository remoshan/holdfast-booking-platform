"""Receiving messages. Each delivery is stored as a job of the receiving service, once per message
id, before RabbitMQ is told it arrived; from then on the job queue runs it, retries it and keeps it
when it dies, exactly as it does the service's own jobs.

A message is stored only if the service its type names sent it: the user its delivery names as the
sender, which RabbitMQ checked against the login of the relay that published it. Any other is kept
as unreadable, so that a service whose credentials leak cannot pass for another, such as by
reporting a payment that never happened. So is a delivery RabbitMQ dead-lettered, which re-sends
another's message along whatever route the queue it left was given.

A copy of a message, which RabbitMQ sends when a consumer stopped before acknowledging one, or a
relay sends when it stopped before deleting one it had published, finds the id it left behind and
is dropped. Ids are kept for RETENTION, far longer than any of those copies can take to arrive.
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

UNREADABLE = "unreadable"
"""The kind of the dead job that keeps a delivery the service does not accept: one that is not a
storable envelope, that the service its type names did not send, or that RabbitMQ dead-lettered."""
DEAD_LETTERED = (
    "RabbitMQ dead-lettered this delivery, which Holdfast never asks it to do: whoever gave the"
    " queue it left a dead-letter route, by its arguments or by a policy, chose where it went."
)
RETENTION = timedelta(days=7)
PREFETCH_COUNT = 1
"""Deliveries RabbitMQ sends a consumer ahead. One keeps stopping simple and shares work evenly
between instances."""
STORE_RETRY_INTERVAL = timedelta(seconds=1)

logger = logging.getLogger(__name__)


class UnreadableMessageError(Exception):
    """A delivery the service does not accept: not an envelope it can store, not sent by the
    service its type names, or dead-lettered by RabbitMQ."""


async def receive(session: AsyncSession, body: bytes, sender: str | None, now: datetime) -> None:
    """Queue the message in a delivery's body as a job due now, in the trace in hand, unless a
    copy of it already arrived. Raises UnreadableMessageError, before writing anything, if the
    body is not an envelope the service can store, or if `sender`, the user the delivery names as
    its sender, is not the service its type names."""
    try:
        envelope = Envelope.model_validate_json(body)
        payload = envelope.model_dump(mode="json")
    # Both validation and serialisation errors are ValueErrors.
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


async def bury(
    session: AsyncSession,
    body: bytes,
    sender: str | None,
    error: UnreadableMessageError,
    now: datetime,
) -> UUID:
    """Keep an unreadable delivery as a dead job, with its body, its sender and why it was not
    accepted, rather than lose it or retry it for ever, and return the job's id. Until it is
    deleted, as every dead job is after DEAD_JOB_RETENTION, requeuing the job reads the body again,
    as sent by the same user, in the trace in hand when it was buried."""
    job = JobRecord(
        kind=UNREADABLE,
        payload={"body": _storable_text(body.decode(errors="replace")), "sender": sender},
        status=JobStatus.DEAD,
        attempts=1,
        run_at=now,
        last_error=_storable_text(f"{type(error).__name__}: {error}"),
        trace_context=tracing.current(),
    )
    session.add(job)
    await session.flush()
    return job.id


async def receive_again(session: AsyncSession, payload: jobs.Payload, now: datetime) -> None:
    """Run the receive step again for a buried delivery that someone requeued, as after a fix.
    If it is still refused, the job fails like any other: requeuing never lets a message in
    that its sender had no right to send."""
    await receive(session, payload["body"].encode(), payload.get("sender"), now)


async def consume(
    connection: AbstractConnection,
    sessions: async_sessionmaker[AsyncSession],
    queue: str,
    stopping: asyncio.Event,
) -> None:
    """Store each delivery from the service's queue, then acknowledge it, until told to stop, or
    until the connection closes or RabbitMQ cancels the subscription; then return, and the caller
    connects again.

    The broker declares the queue, and binds it to the types the service handles, from its
    definitions; the service's user may only read from it. A broker that lacks the queue refuses
    the subscription, so the caller connects again until the queue is back.

    The consumer never rejects a delivery. Storing one can fail only while the database is
    unavailable, so it keeps the delivery and tries again until it can."""
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=PREFETCH_COUNT)
    subscribed = await channel.get_queue(queue, ensure=False)
    # RabbitMQ cancels the subscription, and keeps the connection open, when the queue is
    # deleted. Ending the loop then lets the caller connect again, and subscribe once the queue
    # is back.
    cancelled = asyncio.Event()
    underlay = await channel.get_underlay_channel()
    underlay.on_consumer_cancel_callbacks.add(lambda _: cancelled.set())
    async with subscribed.iterator() as deliveries:
        closer = asyncio.create_task(_close_when_set(deliveries, stopping, cancelled))
        try:
            async for delivery in deliveries:
                if not await _store(sessions, delivery, stopping):
                    # Told to stop with the database still away: closing the connection hands
                    # the unacknowledged delivery back to RabbitMQ.
                    return
                await delivery.ack()
        finally:
            closer.cancel()


async def forget_received(session: AsyncSession) -> None:
    """Delete the ids of messages received more than RETENTION ago."""
    async with session.begin():
        await session.execute(
            delete(ReceivedMessageRecord).where(
                ReceivedMessageRecord.received_at < func.now() - RETENTION
            )
        )


async def _close_when_set(deliveries: AbstractQueueIterator, *events: asyncio.Event) -> None:
    """Close the iterator once any of the events is set. That cancels the subscription, hands any
    delivery RabbitMQ sent ahead back to the queue, and ends the consumer's loop."""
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
    """Store a delivery, retrying while the database is unavailable. Return False if told to stop
    before it could.

    Each attempt is a span in the trace the delivery's headers carry, which the job it queues
    continues. The span ends after the attempt's transaction does, so an attempt whose commit
    fails is an error too, and so is a delivery buried as unreadable, which is logged at ERROR
    once its job is stored."""
    trace_headers = {
        key: value for key, value in delivery.headers.items() if isinstance(value, str)
    }
    attributes = {"messaging.system": "rabbitmq", "messaging.operation.type": "receive"}
    if delivery.message_id is not None:
        attributes["messaging.message.id"] = delivery.message_id
    # RabbitMQ re-publishes a dead-lettered message under the user that first sent it, to whatever
    # exchange and routing key the queue it left names. Holdfast dead-letters nothing, so someone
    # gave that queue its route, which only the broker's administrator may do, and could have
    # chosen it to re-route or replay another service's messages: such a delivery vouches for no
    # sender, and is kept without one.
    dead_lettered = "x-death" in delivery.headers
    sender = None if dead_lettered else delivery.user_id
    while True:
        buried: UUID | None = None
        # The relay routes each message by its type.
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
                        buried = await bury(session, delivery.body, sender, error, now)
            except Exception as error:
                span.record_exception(error)
                span.set_status(StatusCode.ERROR, type(error).__name__)
                # Within the span, so that the line names the trace of the delivery.
                logger.exception("A delivery could not be stored; trying again shortly")
            else:
                if buried is not None:
                    # Neither the body nor the error, which quotes it: a forged delivery can
                    # hold anything. The job keeps both. The sender is safe to name: RabbitMQ
                    # checked it.
                    logger.error(
                        "An unreadable delivery (routing key %s, message id %s, from %s) was kept "
                        "as dead job %s",
                        delivery.routing_key,
                        delivery.message_id,
                        sender or "no named user",
                        buried,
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
