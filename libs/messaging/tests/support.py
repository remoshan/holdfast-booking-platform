"""What the library's tests share besides fixtures: a link that fails on demand, a worker to run and
a way to wait for it, and what it takes to look into the broker's queues and the library's
tables."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine, Mapping, Sequence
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
from holdfast.messaging.records import JobRecord, ReceivedMessageRecord
from holdfast.messaging.worker import DailyTask, Messaging, run_worker

WAIT_SECONDS = 10
"""How long a test waits for something that should happen almost at once."""
SENDER = "test"
"""The RabbitMQ user the suites log in as, which sends the test.* messages they publish, as a
service sends the types its name begins."""
NO_MESSAGES = Messaging("", "", {}, publishes=False)
"""Neither sends nor receives messages, so its worker needs no broker."""

type Sessions = async_sessionmaker[AsyncSession]
type StoredJobs = Callable[[], Awaitable[list[JobRecord]]]
type Count = Callable[[], Awaitable[int]]
type Worker = Callable[[asyncio.Event], Coroutine[Any, Any, None]]


class Ping(BaseModel):
    """The data of the messages the suites publish."""

    number: int


class FaultyLink:
    """A TCP proxy in front of a server. Code under test connects through it, and the test can then
    cut every connection, as when the server goes down, or stall them, as when it stops answering,
    and later restore the link."""

    def __init__(self, host: str, port: int) -> None:
        self._target = (host, port)
        self._cut = False
        self._flowing = asyncio.Event()
        self._flowing.set()
        self._writers: set[asyncio.StreamWriter] = set()
        self.connections = 0
        """How many connections the link has accepted, cut or not."""

    async def __aenter__(self) -> Self:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._server.close()
        self.cut()
        self._flowing.set()  # Wakes stalled transfers, which then find their connection closed.
        await self._server.wait_closed()

    @property
    def port(self) -> int:
        port: int = self._server.sockets[0].getsockname()[1]
        return port

    def cut(self) -> None:
        """Drop every connection, and refuse new ones until restored."""
        self._cut = True
        for writer in self._writers:
            writer.close()

    def stall(self) -> None:
        """Keep every connection open, but carry nothing either way until restored."""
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
            if self._cut:  # cut while this connection was being made, so never in its reach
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
            writer.close()  # So the transfer in the other direction ends too.


async def declare_queue(rabbitmq_url: str, queue: str, *message_types: str) -> None:
    """Declare a durable classic queue and bind it to the message types given, as the broker's
    definitions do for each service's queue: the library never declares one."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        channel = await connection.channel()
        exchange = await get_exchange(channel)
        declared = await channel.declare_queue(
            queue, durable=True, arguments={"x-queue-type": "classic"}
        )
        for message_type in message_types:
            await declared.bind(exchange, routing_key=message_type)


async def messages_ready(rabbitmq_url: str, queue: str) -> int:
    """How many messages the queue holds ready for a consumer. A delivery that a consumer holds,
    unacknowledged, is not ready; one it gave back, or that a closed connection returned, is."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).declare_queue(queue, passive=True)
        result = declared.declaration_result
        assert result is not None
        assert result.message_count is not None
        return result.message_count


async def take_all(rabbitmq_url: str, queue: str) -> list[AbstractIncomingMessage]:
    """Take every message out of the queue."""
    messages = []
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).get_queue(queue)
        while (message := await declared.get(no_ack=True, fail=False)) is not None:
            messages.append(message)
    return messages


async def relay_once(sessions: Sessions, rabbitmq_url: str) -> int:
    """One pass of the relay, on a connection of its own."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await get_exchange(await connection.channel(on_return_raises=True))
        return await relay(sessions, exchange, SENDER, asyncio.Event())


async def count_received(sessions: Sessions) -> int:
    """How many ids of received messages the inbox remembers."""
    async with sessions() as session:
        return await session.scalar(select(func.count()).select_from(ReceivedMessageRecord)) or 0


async def has_jobs(stored_jobs: StoredJobs) -> bool:
    return bool(await stored_jobs())


async def has_no_jobs(stored_jobs: StoredJobs) -> bool:
    return not await stored_jobs()


def envelope_recorder(handled: list[Payload]) -> Handler:
    """A message handler that adds each envelope it is given to `handled`."""

    async def record(session: AsyncSession, payload: Payload, now: datetime) -> None:
        handled.append(payload)

    return record


def make_worker(
    database_url: str,
    jobs: Mapping[str, Handler] | None = None,
    *,
    messaging: Messaging = NO_MESSAGES,
    daily: Sequence[DailyTask] = (),
    longest_job: timedelta = timedelta(0),
) -> Worker:
    async def run(stopping: asyncio.Event) -> None:
        await run_worker(
            database_url=database_url,
            jobs=jobs or {},
            longest_job=longest_job,
            daily=daily,
            messaging=messaging,
            stopping=stopping,
        )

    return run


async def eventually(condition: Callable[[], Awaitable[bool]]) -> None:
    """Wait for a condition that the code under test should soon make true."""
    async with asyncio.timeout(WAIT_SECONDS):
        while True:
            if await condition():
                return
            await asyncio.sleep(0.05)


@asynccontextmanager
async def running(*workers: Worker) -> AsyncIterator[None]:
    """Run workers for the length of the block, then stop them as a signal would and wait until
    they have finished what they hold."""
    stopping = asyncio.Event()
    tasks = [asyncio.create_task(worker(stopping)) for worker in workers]
    try:
        yield
    finally:
        stopping.set()
        async with asyncio.timeout(WAIT_SECONDS):
            await asyncio.gather(*tasks)
