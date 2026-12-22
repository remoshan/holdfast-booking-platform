"""Sending messages. A message is a row of the outbox, written in the transaction of the change that
sends it, so it exists exactly when the change does. The relay publishes committed rows to
RabbitMQ, and deletes each one only once RabbitMQ has confirmed that it stored it.

Each message names, as its user id, the RabbitMQ user the relay logged in as. RabbitMQ refuses a
message that names any other, so a receiver can trust the name, and accept each type of message
only from the service that sends it.

A row has no attempt count and is never given up: a broker that is down, or a message type that no
queue takes yet, is never the message's fault, so it simply waits for the next pass.
"""

import asyncio
import logging
from collections import Counter
from datetime import timedelta
from uuid import UUID

from aio_pika import DeliveryMode, Message
from aio_pika.abc import AbstractChannel, AbstractExchange
from aio_pika.exceptions import PublishError
from opentelemetry.trace import SpanKind
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging import tracing
from holdfast.messaging.envelope import Envelope, check_type, sender_of
from holdfast.messaging.records import OutboxRecord

EXCHANGE = "holdfast"
"""The one exchange every message goes through, routing each message by its type. The broker
declares it from its definitions, as a topic exchange, so that it can let each service's user
publish only its own service's types; the services only look it up."""
PAGE_SIZE = 100
PUBLISH_TIMEOUT = timedelta(seconds=10)
"""How long a publish may wait for RabbitMQ to confirm it, so a broker that stopped answering
cannot hold a page of the outbox, and its locks, for ever."""

logger = logging.getLogger(__name__)


async def publish(session: AsyncSession, message_type: str, data: BaseModel) -> None:
    """Send a message once the caller's transaction commits. It rolls back with the transaction,
    including a failing job's savepoint, so no message ever announces a change that did not
    happen. It continues the trace in hand."""
    session.add(
        OutboxRecord(
            type=check_type(message_type),
            data=data.model_dump(mode="json"),
            trace_context=tracing.current(),
        )
    )
    await session.flush()


async def get_exchange(channel: AbstractChannel) -> AbstractExchange:
    """The exchange, which every relay looks up on each connection. A service's user may not
    declare, change or delete it, nor any queue or binding; a broker that lacks it refuses the
    lookup, and the caller connects again."""
    return await channel.get_exchange(EXCHANGE)


async def relay(
    sessions: async_sessionmaker[AsyncSession],
    exchange: AbstractExchange,
    sender: str | None,
    stopping: asyncio.Event,
) -> int:
    """Make one pass over the outbox: publish every committed message, page by page in id order,
    and delete the ones RabbitMQ confirmed. Return how many were published.

    Each message names `sender` as the user that sent it: the user the exchange's connection
    logged in as, the only one RabbitMQ accepts. A message whose type another service sends, or
    any message if `sender` is None, stays in the outbox instead, since every receiver would
    refuse it: a relay logged in as the wrong user sends nothing until it logs in as its own.

    The exchange's channel must have on_return_raises set. A message that no queue takes then
    comes back as a PublishError: it stays in the outbox for the next pass, and the pass carries on
    after it, so it never holds back the messages behind it. Any other failure, such as a negative
    acknowledgement, a timeout or a lost connection, rolls the page back, so every message in it
    is published again; the receiver drops the copies of those that had already arrived.
    """
    published = 0
    waiting: Counter[str] = Counter()
    not_ours: Counter[str] = Counter()
    after: UUID | None = None
    while not stopping.is_set():
        async with sessions() as session, session.begin():
            query = (
                select(OutboxRecord)
                .order_by(OutboxRecord.id)
                .limit(PAGE_SIZE)
                .with_for_update(skip_locked=True)
            )
            if after is not None:
                query = query.where(OutboxRecord.id > after)
            page = list(await session.scalars(query))
            if not page:
                break
            # Read now: committing expires the rows.
            after = page[-1].id
            ours = [record for record in page if sender_of(record.type) == sender]
            not_ours.update(record.type for record in page if sender_of(record.type) != sender)
            outcomes = await asyncio.gather(
                *(_publish(exchange, record, sender) for record in ours), return_exceptions=True
            )
            confirmed = []
            for record, outcome in zip(ours, outcomes, strict=True):
                if isinstance(outcome, PublishError):
                    waiting[record.type] += 1
                elif isinstance(outcome, asyncio.CancelledError):
                    # aiormq fails a confirm this way when it gives up on a silent connection.
                    raise ConnectionError("RabbitMQ went silent before confirming") from outcome
                elif isinstance(outcome, BaseException):
                    raise outcome
                else:
                    confirmed.append(record.id)
            await session.execute(delete(OutboxRecord).where(OutboxRecord.id.in_(confirmed)))
        published += len(confirmed)
    for message_type, count in waiting.items():
        logger.warning(
            "No queue takes messages of type %s yet; %d of them wait in the outbox",
            message_type,
            count,
        )
    # Never expected, unlike a type no queue takes yet: the worker's login is wrong.
    for message_type, count in not_ours.items():
        logger.error(
            "Only %s may send messages of type %s, and the relay logs in as %s; %d of them wait in"
            " the outbox",
            sender_of(message_type),
            message_type,
            sender or "no named user",
            count,
        )
    return published


def envelope_of(record: OutboxRecord) -> Envelope:
    """A message waiting in the outbox, in the envelope it travels in."""
    return Envelope(id=record.id, type=record.type, time=record.created_at, data=record.data)


async def _publish(exchange: AbstractExchange, record: OutboxRecord, sender: str | None) -> None:
    envelope = envelope_of(record)
    with tracing.span(
        f"publish {envelope.type}",
        record.trace_context,
        SpanKind.PRODUCER,
        {
            "messaging.system": "rabbitmq",
            "messaging.operation.type": "send",
            "messaging.destination.name": EXCHANGE,
            "messaging.rabbitmq.destination.routing_key": envelope.type,
            "messaging.message.id": str(envelope.id),
        },
    ):
        message = Message(
            envelope.model_dump_json().encode(),
            message_id=str(envelope.id),
            type=envelope.type,
            content_type="application/json",
            # Stored on disk by RabbitMQ before it confirms, so a confirmed message survives a
            # restart.
            delivery_mode=DeliveryMode.PERSISTENT,
            # This span's context, which receiving the message continues.
            headers={**(tracing.current() or {})},
            user_id=sender,
        )
        await exchange.publish(
            message,
            routing_key=envelope.type,
            mandatory=True,
            timeout=PUBLISH_TIMEOUT.total_seconds(),
        )
