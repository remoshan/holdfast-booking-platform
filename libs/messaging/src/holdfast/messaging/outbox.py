"""The transactional outbox, and the relay that publishes it to RabbitMQ.

A message is a row written in the transaction of the change that sends it, so it exists exactly
when the change does. The relay deletes a row only after RabbitMQ has confirmed the message. If
it stops in between, the message is published again, and the receiver drops the duplicate.

A message has no attempt limit. While the broker is unavailable, or no queue is bound to the
message's type, it waits in the outbox.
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
from holdfast.messaging.envelope import Envelope, sender_of, validate_message_type
from holdfast.messaging.records import OutboxRecord

# Routes every message by its type. The broker's definitions declare it as a topic exchange,
# because RabbitMQ can restrict a user's routing keys only on that kind: each service may
# publish only its own types.
EXCHANGE = "holdfast"
PAGE_SIZE = 100
# How long to wait for RabbitMQ to confirm a message, so that a broker that stops responding
# cannot keep a page of rows locked. The worker's idle-in-transaction limit depends on it.
PUBLISH_TIMEOUT = timedelta(seconds=10)

logger = logging.getLogger(__name__)


async def publish(session: AsyncSession, message_type: str, data: BaseModel) -> None:
    """Send a message when the caller's transaction commits.

    It rolls back with the transaction, or with the savepoint of a failing job. It continues
    the current trace.
    """
    session.add(
        OutboxRecord(
            type=validate_message_type(message_type),
            data=data.model_dump(mode="json"),
            trace_context=tracing.current_context(),
        )
    )
    await session.flush()


async def get_exchange(channel: AbstractChannel) -> AbstractExchange:
    """Look up the exchange. Raises if it does not exist.

    The broker declares it from its definitions; the service's user may not.
    """
    return await channel.get_exchange(EXCHANGE)


async def relay(
    sessions: async_sessionmaker[AsyncSession],
    exchange: AbstractExchange,
    sender: str | None,
    stopping: asyncio.Event,
) -> int:
    """Publish the committed messages in one pass over the outbox, and return how many were sent.

    `sender` must be the user that the connection logged in as: RabbitMQ rejects a message that
    names any other. The exchange's channel must have on_return_raises set, so that a message
    that no queue accepts raises PublishError. Such a message stays for the next pass and does
    not hold back later ones. Any other failure rolls back the current page, whose messages are
    then published again.
    """
    published = 0
    unroutable: Counter[str] = Counter()
    foreign: Counter[str] = Counter()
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
            # Read before the commit, which expires the rows.
            after = page[-1].id
            # Receivers would reject a type that names a service other than `sender`, so such
            # rows stay in the outbox until the worker logs in as the right user.
            own = [record for record in page if sender_of(record.type) == sender]
            foreign.update(record.type for record in page if sender_of(record.type) != sender)
            outcomes = await asyncio.gather(
                *(_publish(exchange, record, sender) for record in own), return_exceptions=True
            )
            confirmed = []
            for record, outcome in zip(own, outcomes, strict=True):
                if isinstance(outcome, PublishError):
                    unroutable[record.type] += 1
                elif isinstance(outcome, asyncio.CancelledError):
                    # aiormq cancels a pending confirmation when it gives up on a silent
                    # connection.
                    raise ConnectionError(
                        "RabbitMQ stopped responding before confirming the message."
                    ) from outcome
                elif isinstance(outcome, BaseException):
                    raise outcome
                else:
                    confirmed.append(record.id)
            await session.execute(delete(OutboxRecord).where(OutboxRecord.id.in_(confirmed)))
        published += len(confirmed)
    for message_type, count in unroutable.items():
        logger.warning(
            "No queue accepts messages of type %s yet; %d of them wait in the outbox",
            message_type,
            count,
        )
    # An error, unlike an unroutable type: the worker logs in as the wrong user.
    for message_type, count in foreign.items():
        logger.error(
            "Only %s may send messages of type %s, and the relay logs in as %s; %d of them wait in"
            " the outbox",
            sender_of(message_type),
            message_type,
            sender or "no named user",
            count,
        )
    return published


def to_envelope(record: OutboxRecord) -> Envelope:
    return Envelope(id=record.id, type=record.type, time=record.created_at, data=record.data)


async def _publish(exchange: AbstractExchange, record: OutboxRecord, sender: str | None) -> None:
    envelope = to_envelope(record)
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
            # RabbitMQ writes the message to disk before it confirms it, so a confirmed message
            # survives a restart of the broker.
            delivery_mode=DeliveryMode.PERSISTENT,
            # The receiver's span continues this one.
            headers={**(tracing.current_context() or {})},
            user_id=sender,
        )
        await exchange.publish(
            message,
            routing_key=envelope.type,
            mandatory=True,
            timeout=PUBLISH_TIMEOUT.total_seconds(),
        )
