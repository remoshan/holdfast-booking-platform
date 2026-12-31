"""The worker that every service runs: the job loop, daily tasks, the consumer and the relay.

Each loop recovers from its errors independently. While RabbitMQ is unavailable, jobs keep
running, and messages wait in the outbox and in the service's queue.

Any number of workers can run in parallel. The broker limits the connections of each service's
user; a worker over the limit runs its jobs and keeps trying to connect.
"""

import asyncio
import logging
import signal
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import aio_pika
from aio_pika.abc import AbstractConnection
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from holdfast.messaging.inbox import UNREADABLE, consume, delete_old_message_ids, retry_unreadable
from holdfast.messaging.jobs import Handler, delete_old_dead_jobs, run_next_job
from holdfast.messaging.outbox import PUBLISH_TIMEOUT, get_exchange, relay

# How long the job loop and the relay wait when they find nothing to do.
POLL_INTERVAL = timedelta(seconds=1)
CONNECT_TIMEOUT = timedelta(seconds=10)
RECONNECT_DELAY = timedelta(seconds=5)
DAILY_INTERVAL = timedelta(days=1)

# Runs when the worker starts and then once a day. It manages its own transaction.
type DailyTask = Callable[[AsyncSession], Awaitable[None]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MessagingConfig:
    """How a service's worker connects to RabbitMQ, and which messages it handles."""

    # Must log in as the RabbitMQ user named after the service, because receivers accept the
    # service's messages only from that user.
    rabbitmq_url: str
    # The broker's definitions declare this queue and bind it to the types in `messages`. The
    # service's user may only read from it.
    queue: str
    # The handler of each message type that the service receives. It runs as a job.
    messages: Mapping[str, Handler]
    # Whether the service sends messages and therefore needs a relay.
    publishes: bool


def idle_in_transaction_limit(longest_external_wait: timedelta) -> timedelta:
    """Return how long a worker's session may stay idle in a transaction before Postgres ends it.

    A worker keeps its job, or its page of the outbox, locked in an open transaction. If its
    machine disappears without closing the connection, ending the session releases the lock.
    The limit must exceed the longest time that a handler or the relay waits for something other
    than the database, so it is five times that.
    """
    return 5 * max(longest_external_wait, PUBLISH_TIMEOUT)


async def run_worker(
    *,
    database_url: str,
    jobs: Mapping[str, Handler],
    longest_external_wait: timedelta,
    daily: Sequence[DailyTask],
    messaging: MessagingConfig,
    stopping: asyncio.Event,
) -> None:
    """Run a service's worker until `stopping` is set, then finish the work in progress.

    The current job commits, the current delivery is stored and acknowledged, and the relay
    completes its page. `jobs` maps the service's own job kinds to their handlers.
    `longest_external_wait` is the longest time that any handler, including those for messages,
    leaves its transaction idle while it waits for something other than the database.
    """
    if clashes := jobs.keys() & messaging.messages.keys():
        raise ValueError(f"Job kinds clash with message types: {', '.join(sorted(clashes))}.")
    handlers = {**jobs, **messaging.messages, UNREADABLE: retry_unreadable}
    daily_tasks = [delete_old_message_ids, delete_old_dead_jobs, *daily]
    limit = idle_in_transaction_limit(longest_external_wait)
    engine = create_async_engine(
        database_url,
        # Keeps SQLAlchemy from listing the bound values, such as email addresses, in its errors,
        # which reach last_error and the log. A logged traceback can still quote some of them:
        # the DETAIL line of a constraint violation contains values of the row.
        hide_parameters=True,
        connect_args={
            "server_settings": {
                "idle_in_transaction_session_timeout": f"{int(limit.total_seconds())}s"
            }
        },
    )
    sessions = async_sessionmaker(engine)

    async def relay_outbox(connection: AbstractConnection) -> None:
        channel = await connection.channel(on_return_raises=True)
        exchange = await get_exchange(channel)
        # The user that the connection logged in as, which is the only sender RabbitMQ accepts.
        # It is None if the URL names no user: aiormq then logs in as guest, and the relay
        # sends nothing.
        sender = (await channel.get_underlay_channel()).connection.url.user
        # A closed channel ends the loop, so that _keep_connected reconnects.
        while not stopping.is_set() and not channel.is_closed:
            if not await relay(sessions, exchange, sender, stopping):
                await _sleep(POLL_INTERVAL, stopping)

    async def consume_queue(connection: AbstractConnection) -> None:
        await consume(connection, sessions, messaging.queue, stopping)

    logger.info("The worker is running")
    try:
        async with asyncio.TaskGroup() as group:
            group.create_task(_run_jobs(sessions, handlers, stopping))
            group.create_task(_run_daily(sessions, daily_tasks, stopping))
            if messaging.publishes:
                group.create_task(
                    _keep_connected("relay", messaging.rabbitmq_url, relay_outbox, stopping)
                )
            if messaging.messages:
                group.create_task(
                    _keep_connected("consumer", messaging.rabbitmq_url, consume_queue, stopping)
                )
    finally:
        await engine.dispose()
        logger.info("The worker has stopped")


def main(run: Callable[[asyncio.Event], Awaitable[None]]) -> None:
    """Run a worker until SIGINT or SIGTERM, then let it finish the work in progress.

    The service must set up its logging and tracing first.
    """
    asyncio.run(_run_until_stopped(run))


async def _run_until_stopped(run: Callable[[asyncio.Event], Awaitable[None]]) -> None:
    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    # As PID 1 in a container, the process ignores signals it has no handler for, so `docker
    # stop` depends on these. Windows event loops do not support them: there, Ctrl+C cancels
    # the job, which rolls back and is retried.
    for stop_signal in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(stop_signal, stopping.set)
    await run(stopping)


async def _run_jobs(
    sessions: async_sessionmaker[AsyncSession],
    handlers: Mapping[str, Handler],
    stopping: asyncio.Event,
) -> None:
    while not stopping.is_set():
        ran_a_job = False
        try:
            ran_a_job = await run_next_job(sessions, handlers, datetime.now(UTC))
        except Exception:
            logger.exception("The job loop hit an error; trying again shortly")
        if not ran_a_job:
            await _sleep(POLL_INTERVAL, stopping)


async def _run_daily(
    sessions: async_sessionmaker[AsyncSession],
    daily_tasks: Sequence[DailyTask],
    stopping: asyncio.Event,
) -> None:
    while not stopping.is_set():
        for task in daily_tasks:
            try:
                async with sessions() as session:
                    await task(session)
            except Exception:
                logger.exception("A daily task failed; it runs again tomorrow")
        await _sleep(DAILY_INTERVAL, stopping)


async def _keep_connected(
    name: str,
    rabbitmq_url: str,
    work: Callable[[AbstractConnection], Awaitable[None]],
    stopping: asyncio.Event,
) -> None:
    """Run `work` on a connection to RabbitMQ, and reconnect whenever it ends, until stopped.

    A missing exchange or queue also ends `work`, so this retries until the broker has declared
    it again.
    """
    while not stopping.is_set():
        try:
            async with await aio_pika.connect(
                rabbitmq_url, timeout=CONNECT_TIMEOUT.total_seconds()
            ) as connection:
                await work(connection)
        except asyncio.CancelledError:
            # aiormq also raises CancelledError, in every pending call, when it gives up on a
            # connection that has been silent for about three heartbeats. Only a cancellation of
            # this task may end the loop.
            if _is_being_cancelled():
                raise
            logger.warning(
                "The %s's connection to RabbitMQ stopped responding; connecting again", name
            )
        except Exception:
            logger.exception("The %s hit an error; connecting to RabbitMQ again shortly", name)
        else:
            if stopping.is_set():
                return
            logger.warning(
                "RabbitMQ ended the %s's connection or subscription; connecting again shortly", name
            )
        await _sleep(RECONNECT_DELAY, stopping)


def _is_being_cancelled() -> bool:
    task = asyncio.current_task()
    return task is None or task.cancelling() > 0


async def _sleep(interval: timedelta, stopping: asyncio.Event) -> None:
    """Wait for the interval, or until `stopping` is set."""
    with suppress(TimeoutError):
        async with asyncio.timeout(interval.total_seconds()):
            await stopping.wait()
