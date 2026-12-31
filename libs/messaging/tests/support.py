"""Helpers of the messaging library's tests: a faulty TCP proxy, workers, and queries."""

import asyncio
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Mapping,
    Sequence,
    Sized,
)
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timedelta
from typing import Any, Self

import aio_pika
from aio_pika.abc import AbstractIncomingMessage
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging.jobs import Handler, Payload
from holdfast.messaging.outbox import get_exchange, relay
from holdfast.messaging.records import JobRecord, OutboxRecord, ReceivedMessageRecord
from holdfast.messaging.worker import DailyTask, MessagingConfig, run_worker

# The longest a test waits for a condition that should hold almost immediately.
WAIT_SECONDS = 10
# The RabbitMQ user that the tests log in as. It is the sender of the test.* message types.
SENDER = "test"
# Neither sends nor receives messages, so its worker needs no broker.
NO_MESSAGES = MessagingConfig("", "", {}, publishes=False)

type Sessions = async_sessionmaker[AsyncSession]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type Worker = Callable[[asyncio.Event], Coroutine[Any, Any, None]]


class Ping(BaseModel):
    """The data of the messages the tests publish."""

    number: int


class FaultyLink:
    """A TCP proxy in front of a server, whose connections a test can cut or stall.

    cut() acts like a server that goes down, stall() like one that stops answering.
    """

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._cut = False
        self._flowing = asyncio.Event()
        self._flowing.set()
        self._writers: set[asyncio.StreamWriter] = set()
        # Counts every accepted connection, including those closed because the link is cut.
        self.connections = 0

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._server.close()
        self.cut()
        # Resumes the stalled transfers, which then find their connections closed.
        self._flowing.set()
        await self._server.wait_closed()

    @property
    def port(self) -> int:
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    def cut(self) -> None:
        """Drop every connection, and close new ones immediately, until restore() is called."""
        self._cut = True
        for writer in self._writers:
            writer.close()

    def stall(self) -> None:
        """Keep every connection open but transfer nothing until restore() is called."""
        self._flowing.clear()

    def restore(self) -> None:
        self._cut = False
        self._flowing.set()

    async def _accept(
        self, client_reader: asyncio.StreamReader, client: asyncio.StreamWriter
    ) -> None:
        self.connections += 1
        writers = [client]
        try:
            if self._cut:
                return
            server_reader, server = await asyncio.open_connection(*self._target)
            writers.append(server)
            # The link was cut while this connection was being opened, so cut() did not close it.
            if self._cut:
                return
            self._writers.update(writers)
            await asyncio.gather(
                self._carry(client_reader, server), self._carry(server_reader, client)
            )
        except OSError:
            pass
        finally:
            for writer in writers:
                self._writers.discard(writer)
                writer.close()
                with suppress(OSError):
                    await writer.wait_closed()

    async def _carry(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                await self._flowing.wait()
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            # Ends the transfer in the other direction as well.
            writer.close()


async def declare_queue(rabbitmq_url: str, queue: str, *message_types: str) -> None:
    """Declare a durable classic queue and bind it to the message types.

    The library never declares queues. In production, the broker does it from its definitions.
    """
    async with await aio_pika.connect(rabbitmq_url) as connection:
        channel = await connection.channel()
        exchange = await get_exchange(channel)
        declared = await channel.declare_queue(
            queue, durable=True, arguments={"x-queue-type": "classic"}
        )
        for message_type in message_types:
            await declared.bind(exchange, routing_key=message_type)


async def messages_ready(rabbitmq_url: str, queue: str) -> int:
    """Return how many messages in the queue are ready for delivery.

    Unacknowledged deliveries do not count until they are returned to the queue.
    """
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).declare_queue(queue, passive=True)
        result = declared.declaration_result
        assert result is not None
        assert result.message_count is not None
        return result.message_count


async def take_all(rabbitmq_url: str, queue: str) -> list[AbstractIncomingMessage]:
    """Remove and return every message in the queue."""
    messages = []
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).get_queue(queue)
        while (message := await declared.get(no_ack=True, fail=False)) is not None:
            messages.append(message)
    return messages


async def relay_once(sessions: Sessions, rabbitmq_url: str) -> int:
    """Run one pass of the relay on a new connection and return how many messages it published."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await get_exchange(await connection.channel(on_return_raises=True))
        return await relay(sessions, exchange, SENDER, asyncio.Event())


async def count_received(sessions: Sessions) -> int:
    """Return how many message ids the inbox has recorded."""
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(ReceivedMessageRecord)) or 0


async def count_waiting(sessions: Sessions) -> int:
    """Return how many messages wait in the outbox."""
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(OutboxRecord)) or 0


async def has_items(items: Sized, count: int = 1) -> bool:
    return len(items) >= count


async def has_jobs(stored_jobs: StoredJobs) -> bool:
    return bool(await stored_jobs())


async def has_no_jobs(stored_jobs: StoredJobs) -> bool:
    return not await stored_jobs()


def envelope_recorder(handled: list[Payload]) -> Handler:
    """Return a message handler that appends each envelope to `handled`."""

    async def record(session: AsyncSession, payload: Payload, now: datetime) -> None:
        handled.append(payload)

    return record


def make_worker(
    database_url: str,
    jobs: Mapping[str, Handler] | None = None,
    *,
    messaging: MessagingConfig = NO_MESSAGES,
    daily: Sequence[DailyTask] = (),
    longest_external_wait: timedelta = timedelta(0),
) -> Worker:
    async def run(stopping: asyncio.Event) -> None:
        await run_worker(
            database_url=database_url,
            jobs=jobs or {},
            longest_external_wait=longest_external_wait,
            daily=daily,
            messaging=messaging,
            stopping=stopping,
        )

    return run


async def eventually(condition: Callable[[], Awaitable[bool]]) -> None:
    """Wait until the condition holds, or raise TimeoutError after WAIT_SECONDS."""
    async with asyncio.timeout(WAIT_SECONDS):
        while True:
            if await condition():
                return
            await asyncio.sleep(0.05)


@asynccontextmanager
async def running(*workers: Worker) -> AsyncIterator[None]:
    """Run the workers during the block, then stop them as a signal would.

    Raises TimeoutError if a worker does not finish its current work within WAIT_SECONDS.
    """
    stopping = asyncio.Event()
    tasks = [asyncio.create_task(worker(stopping)) for worker in workers]
    try:
        yield
    finally:
        stopping.set()
        async with asyncio.timeout(WAIT_SECONDS):
            await asyncio.gather(*tasks)
