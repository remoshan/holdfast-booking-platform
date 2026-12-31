"""Test of a worker process that is killed while it sends an email."""

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from holdfast.messaging.envelope import Envelope, sender_of
from holdfast.messaging.inbox import receive
from holdfast.messaging.records import JobRecord
from holdfast.notifications.events import BOOKING_CANCELLED
from holdfast.notifications.mailer import Mailer
from tests.support import SentEmails, Sessions, booking_data

pytestmark = pytest.mark.anyio

WAIT_FOR_WORKER_SECONDS = 30


async def test_killing_a_worker_mid_send_loses_nothing_and_duplicates_nothing(
    sessions: Sessions, database_url: str, mailer: Mailer, sent_emails: SentEmails
) -> None:
    booking_id = uuid4()
    await _receive_a_cancellation(sessions, booking_id)
    # A server that accepts the connection but never answers keeps the worker in the send.
    mid_send = asyncio.Event()
    stalling_server = await asyncio.start_server(_stall(mid_send), "127.0.0.1", 0)
    host, port = stalling_server.sockets[0].getsockname()
    async with stalling_server, _worker(database_url, mailer, host, port) as worker:
        async with asyncio.timeout(WAIT_FOR_WORKER_SECONDS):
            await mid_send.wait()
        # The worker's transaction holds the lock on the job.
        assert await _claimable_jobs(sessions) == 0
        worker.kill()
        await worker.wait()
    # Postgres rolls the killed worker's transaction back, which releases the lock.
    await _eventually(lambda: _claimable_jobs_equal(sessions, 1))

    async with _worker(database_url, mailer, mailer.host, mailer.port):
        await _eventually(lambda: _no_jobs_left(sessions))

    emails = await sent_emails()
    assert [email["MessageID"] for email in emails] == [f"cancelled.{booking_id}@holdfast"]
    # The sender is read from MAIL_FROM, with the quotes that the display name needs.
    assert emails[0]["From"] == {"Name": "Holdfast, Inc.", "Address": "bookings@example.com"}


async def _receive_a_cancellation(sessions: Sessions, booking_id: UUID) -> None:
    """Store the event as the worker's consumer does, as a job that is due immediately."""
    now = datetime.now(UTC)
    data = booking_data(start=now + timedelta(days=1)) | {"booking_id": str(booking_id)}
    envelope = Envelope(id=uuid4(), type=BOOKING_CANCELLED, time=now, data=data)
    async with sessions() as session, session.begin():
        await receive(session, envelope.model_dump_json().encode(), sender_of(envelope.type), now)


def _stall(
    mid_send: asyncio.Event,
) -> Callable[[asyncio.StreamReader, asyncio.StreamWriter], Awaitable[None]]:
    async def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        mid_send.set()
        with suppress(ConnectionError):
            # Returns when the worker's end of the connection closes.
            await reader.read()
        writer.close()

    return accept


@asynccontextmanager
async def _worker(
    database_url: str, mailer: Mailer, smtp_host: str, smtp_port: int
) -> AsyncIterator[asyncio.subprocess.Process]:
    """Run a worker in its own process, as in production, and kill it on exit if it still runs.

    Its log goes to the test's output.
    """
    settings = {
        "DATABASE_URL": database_url,
        "SMTP_HOST": smtp_host,
        "SMTP_PORT": str(smtp_port),
        "MAIL_FROM": mailer.sender,
        # Nothing listens here: the job is already stored, so the worker does not need the broker.
        "RABBITMQ_URL": "amqp://notifications:notifications@127.0.0.1:1/",
    }
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "holdfast.notifications.worker", env=os.environ | settings
    )
    try:
        yield process
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def _claimable_jobs(sessions: Sessions) -> int:
    """Return how many jobs are not locked by another transaction."""
    async with sessions() as session, session.begin():
        claimable = await session.scalars(select(JobRecord.id).with_for_update(skip_locked=True))
        return len(claimable.all())


async def _claimable_jobs_equal(sessions: Sessions, expected: int) -> bool:
    return await _claimable_jobs(sessions) == expected


async def _no_jobs_left(sessions: Sessions) -> bool:
    async with sessions() as session:
        return (await session.scalars(select(JobRecord.id).limit(1))).first() is None


async def _eventually(condition: Callable[[], Awaitable[bool]]) -> None:
    """Wait until the condition holds, or raise TimeoutError after WAIT_FOR_WORKER_SECONDS."""
    async with asyncio.timeout(WAIT_FOR_WORKER_SECONDS):
        while True:
            if await condition():
                return
            await asyncio.sleep(0.1)
