"""Tests of the worker's loops against real Postgres and RabbitMQ."""

import asyncio
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text, update
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.messaging import inbox, worker
from holdfast.messaging.jobs import Handler, Payload, enqueue, run_next_job
from holdfast.messaging.outbox import publish
from holdfast.messaging.records import JobRecord, JobStatus, ReceivedMessageRecord
from holdfast.messaging.worker import MessagingConfig
from tests.support import (
    WAIT_SECONDS,
    FaultyLink,
    Ping,
    Sessions,
    StoredJobs,
    count_received,
    count_waiting,
    envelope_recorder,
    eventually,
    has_items,
    has_no_jobs,
    make_worker,
    running,
)

pytestmark = pytest.mark.anyio


async def test_a_worker_without_messages_runs_its_jobs_and_daily_tasks(
    database_url: str, sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """The worker needs no broker, and runs the daily tasks as soon as it starts.

    They include the library's own: the test checks that an old dead job is deleted.
    """
    ran: list[str] = []

    async def daily_task(session: AsyncSession) -> None:
        ran.append("daily task")

    async with sessions() as session, session.begin():
        await enqueue(session, "long_dead", {}, datetime.now(UTC) - timedelta(days=31))
        await session.execute(update(JobRecord).values(status=JobStatus.DEAD))
    await _queue(sessions, "local")

    async with running(make_worker(database_url, {"local": _recorder(ran)}, daily=[daily_task])):
        await eventually(lambda: has_items(ran, 2))

    assert sorted(ran) == ["daily task", "local"]
    assert await stored_jobs() == []


async def test_jobs_run_and_messages_wait_while_rabbitmq_is_unreachable(
    database_url: str,
    rabbitmq_link_url: str,
    rabbitmq_link: FaultyLink,
    queue: str,
    sessions: Sessions,
) -> None:
    ran: list[str] = []
    handled: list[Payload] = []
    messaging = MessagingConfig(
        rabbitmq_link_url, queue, {"test.ping": envelope_recorder(handled)}, publishes=True
    )
    rabbitmq_link.cut()
    await _queue(sessions, "local")
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=1))

    async with running(make_worker(database_url, {"local": _recorder(ran)}, messaging=messaging)):
        await eventually(lambda: has_items(ran))
        await asyncio.sleep(0.5)  # Time for several failed attempts to connect.
        waiting = await count_waiting(sessions)
        rabbitmq_link.restore()
        await eventually(lambda: has_items(handled))

    assert ran == ["local"]
    assert waiting == 1
    assert [payload["data"] for payload in handled] == [{"number": 1}]
    assert await count_waiting(sessions) == 0


async def test_a_worker_asked_to_stop_finishes_its_current_job(
    database_url: str, sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """The job itself requests the stop, so it always arrives while the job runs."""
    stopping = asyncio.Event()

    async def stop_halfway(*_: Any) -> None:
        stopping.set()

    await _queue(sessions, "local")

    async with asyncio.timeout(WAIT_SECONDS):
        await make_worker(database_url, {"local": stop_halfway})(stopping)

    assert await stored_jobs() == []


async def test_the_worker_continues_after_an_error(
    database_url: str, sessions: Sessions, stored_jobs: StoredJobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    async def fail_the_first_time(*args: Any) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError("The database is unreachable.")
        return await run_next_job(*args)

    monkeypatch.setattr(worker, "run_next_job", fail_the_first_time)
    await _queue(sessions, "local")

    async with running(make_worker(database_url, {"local": _recorder([])})):
        await eventually(lambda: has_no_jobs(stored_jobs))

    assert calls >= 2


async def test_a_failed_statement_leaves_its_values_out_of_the_job_and_its_log_line(
    database_url: str,
    sessions: Sessions,
    stored_jobs: StoredJobs,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The bound values can be personal data, such as a booker's email address."""
    # In a variable, because the logged traceback quotes the line that runs the statement.
    email = "booker@example.com"

    async def fail_with_a_value(session: AsyncSession, *_: Any) -> None:
        await session.execute(text("INSERT INTO no_such_table VALUES (:email)"), {"email": email})

    await _queue(sessions, "local")

    async with running(make_worker(database_url, {"local": fail_with_a_value})):
        await eventually(lambda: _failed_once(stored_jobs))

    [job] = await stored_jobs()
    assert "no_such_table" in (job.last_error or "")
    assert "booker@example.com" not in (job.last_error or "") + caplog.text


@pytest.mark.parametrize(
    ("longest_external_wait", "limit_ms"),
    [
        pytest.param(timedelta(0), 50_000, id="never less than five publish timeouts"),
        pytest.param(timedelta(seconds=60), 300_000, id="five times the longest external wait"),
    ],
)
async def test_the_worker_runs_jobs_in_sessions_that_postgres_ends_if_they_are_left_idle(
    database_url: str,
    sessions: Sessions,
    stored_jobs: StoredJobs,
    longest_external_wait: timedelta,
    limit_ms: int,
) -> None:
    """The limit frees the locks of a worker whose machine failed without closing its connection.

    A limit of zero would disable the timeout.
    """
    limits: list[int] = []

    async def record_the_limit(session: AsyncSession, *_: Any) -> None:
        limits.append(
            await session.scalar(
                text(
                    "SELECT setting::int FROM pg_settings"
                    " WHERE name = 'idle_in_transaction_session_timeout'"
                )
            )
        )

    await _queue(sessions, "local")

    async with running(
        make_worker(
            database_url, {"local": record_the_limit}, longest_external_wait=longest_external_wait
        )
    ):
        await eventually(lambda: has_no_jobs(stored_jobs))

    assert limits == [limit_ms]


async def test_a_worker_reconnects_after_a_silent_connection_times_out(
    database_url: str,
    rabbitmq_link_url: str,
    rabbitmq_link: FaultyLink,
    queue: str,
    sessions: Sessions,
) -> None:
    """The relay and the consumer must treat a CancelledError from aiormq as a lost connection.

    With the link's 2-second heartbeat, aiormq gives up on a connection after nine seconds of
    silence and fails every pending call with CancelledError.
    """
    handled: list[Payload] = []
    messaging = MessagingConfig(
        rabbitmq_link_url, queue, {"test.ping": envelope_recorder(handled)}, publishes=True
    )

    async with running(make_worker(database_url, messaging=messaging)):
        async with sessions() as session, session.begin():
            await publish(session, "test.ping", Ping(number=1))
        await eventually(lambda: has_items(handled))
        rabbitmq_link.stall()
        async with sessions() as session, session.begin():
            await publish(session, "test.ping", Ping(number=2))
        # Long enough for aiormq to give up while a confirm is pending.
        await asyncio.sleep(10)
        rabbitmq_link.restore()
        await eventually(lambda: has_items(handled, 2))

    assert [payload["data"] for payload in handled] == [{"number": 1}, {"number": 2}]
    assert await count_waiting(sessions) == 0


async def test_an_operation_cancelled_by_aiormq_does_not_end_the_consumer(
    database_url: str,
    rabbitmq_url: str,
    queue: str,
    sessions: Sessions,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A CancelledError from aiormq is not a cancellation of the consumer's task.

    The first subscription fails with one, so the consumer must reconnect to receive the message.
    """
    consume = inbox.consume
    given_up = False

    async def give_up_the_first_time(*args: Any) -> None:
        nonlocal given_up
        if not given_up:
            given_up = True
            raise asyncio.CancelledError
        await consume(*args)

    monkeypatch.setattr(worker, "consume", give_up_the_first_time)
    handled: list[Payload] = []
    messaging = MessagingConfig(
        rabbitmq_url, queue, {"test.ping": envelope_recorder(handled)}, publishes=True
    )
    async with sessions() as session, session.begin():
        await publish(session, "test.ping", Ping(number=1))

    async with running(make_worker(database_url, messaging=messaging)):
        await eventually(lambda: has_items(handled))

    assert given_up


async def test_a_worker_whose_task_is_cancelled_ends_instead_of_connecting_again(
    database_url: str, rabbitmq_url: str, queue: str
) -> None:
    """On Windows, Ctrl+C cancels the worker's task. That CancelledError must end the worker."""
    messaging = MessagingConfig(rabbitmq_url, queue, {"test.ping": _recorder([])}, publishes=True)
    stopping = asyncio.Event()
    running_worker = asyncio.create_task(make_worker(database_url, messaging=messaging)(stopping))
    await asyncio.sleep(0.5)

    running_worker.cancel()
    finished, _ = await asyncio.wait({running_worker}, timeout=WAIT_SECONDS)
    # Stops a worker that ignored the cancellation, so that the test ends.
    stopping.set()
    with suppress(asyncio.CancelledError):
        await running_worker

    assert finished == {running_worker}
    assert running_worker.cancelled()


async def test_a_connection_attempt_that_hangs_gives_up_after_its_timeout(
    database_url: str,
    rabbitmq_link_url: str,
    rabbitmq_link: FaultyLink,
    queue: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The link accepts the connection but transfers nothing, so each attempt must time out."""
    monkeypatch.setattr(worker, "CONNECT_TIMEOUT", timedelta(seconds=0.2))
    rabbitmq_link.stall()
    messaging = MessagingConfig(rabbitmq_link_url, queue, {}, publishes=True)

    async with running(make_worker(database_url, messaging=messaging)):
        await eventually(lambda: _accepted_three_connections(rabbitmq_link))


async def test_a_worker_forgets_old_received_ids_when_it_starts(
    database_url: str, sessions: Sessions
) -> None:
    async with sessions() as session, session.begin():
        for days_ago in (8, 6):
            session.add(
                ReceivedMessageRecord(
                    id=uuid4(), received_at=datetime.now(UTC) - timedelta(days=days_ago)
                )
            )

    async with running(make_worker(database_url)):
        await eventually(lambda: _only_one_is_remembered(sessions))


async def test_a_job_kind_that_is_also_a_message_type_is_refused(
    database_url: str, rabbitmq_url: str, queue: str
) -> None:
    messaging = MessagingConfig(rabbitmq_url, queue, {"test.ping": _recorder([])}, publishes=False)

    with pytest.raises(ValueError, match=r"test\.ping"):
        await make_worker(database_url, {"test.ping": _recorder([])}, messaging=messaging)(
            asyncio.Event()
        )


async def _failed_once(stored_jobs: StoredJobs) -> bool:
    return any(job.attempts for job in await stored_jobs())


async def _queue(sessions: Sessions, kind: str) -> None:
    async with sessions() as session, session.begin():
        await enqueue(session, kind, {}, datetime.now(UTC))


def _recorder(ran: list[str]) -> Handler:
    async def record(session: AsyncSession, payload: Payload, now: datetime) -> None:
        ran.append("local")

    return record


async def _accepted_three_connections(link: FaultyLink) -> bool:
    return link.connections >= 3


async def _only_one_is_remembered(sessions: Sessions) -> bool:
    return await count_received(sessions) == 1
