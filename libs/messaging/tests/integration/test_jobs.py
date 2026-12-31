"""Tests of the job queue against real Postgres."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from holdfast.messaging.jobs import (
    FIRST_RETRY_DELAY,
    MAX_ATTEMPTS,
    Payload,
    claim_next,
    delete_old_dead_jobs,
    enqueue,
    run_next_job,
)
from holdfast.messaging.records import JobRecord, JobStatus
from tests.support import WAIT_SECONDS, Sessions, StoredJobs

pytestmark = pytest.mark.anyio


async def test_a_failing_job_is_retried_later_until_its_last_attempt_leaves_it_dead(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    async def fail(*_: Any) -> None:
        raise LookupError("Booking 42 was not found.")

    handlers = {"fail": fail}
    now = datetime.now(UTC)
    await _queue(sessions, "fail", now)

    await run_next_job(sessions, handlers, now)
    [first_failure] = await stored_jobs()
    for _ in range(MAX_ATTEMPTS - 1):
        [job] = await stored_jobs()
        await run_next_job(sessions, handlers, job.run_at)
    [dead] = await stored_jobs()

    assert (first_failure.status, first_failure.attempts) == (JobStatus.QUEUED, 1)
    assert first_failure.run_at == now + FIRST_RETRY_DELAY
    assert first_failure.last_error == "LookupError: Booking 42 was not found."
    assert (dead.status, dead.attempts) == (JobStatus.DEAD, MAX_ATTEMPTS)
    assert not await run_next_job(sessions, handlers, dead.run_at + timedelta(days=365))


async def test_a_job_that_fails_at_the_database_leaves_only_its_failure_behind(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """The savepoint keeps the transaction usable after the database rejects a statement.

    It undoes the job's own writes, and the failure is recorded in the same transaction.
    """

    async def write_then_fail(session: AsyncSession, payload: Payload, now: datetime) -> None:
        await enqueue(session, "written_by_the_failing_job", {}, now)
        await session.execute(text("SELECT 1 / 0"))

    now = datetime.now(UTC)
    await _queue(sessions, "write_then_fail", now)

    ran = await run_next_job(sessions, {"write_then_fail": write_then_fail}, now)

    [job] = await stored_jobs()
    assert ran
    assert (job.kind, job.attempts, job.run_at) == ("write_then_fail", 1, now + FIRST_RETRY_DELAY)
    assert "division by zero" in (job.last_error or "")


async def test_a_worker_skips_a_locked_job_and_runs_the_most_overdue_of_the_rest(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """Every job fails, so the recorded attempt shows which one ran.

    Without SKIP LOCKED, the worker would wait for the job that the other worker has locked.
    """

    async def fail(*_: Any) -> None:
        raise LookupError("Gone.")

    now = datetime.now(UTC)
    for minutes_overdue in (1, 3, 2):
        await _queue(sessions, "fail", now - timedelta(minutes=minutes_overdue), minutes_overdue)

    async with sessions() as other_worker, other_worker.begin():
        held = await claim_next(other_worker, now)
        async with asyncio.timeout(WAIT_SECONDS):
            ran = await run_next_job(sessions, {"fail": fail}, now)

    attempts = {job.payload["minutes_overdue"]: job.attempts for job in await stored_jobs()}
    assert held is not None
    assert held.payload["minutes_overdue"] == 3
    assert ran
    assert attempts == {1: 0, 2: 1, 3: 0}


async def test_a_job_whose_kind_has_no_handler_fails_like_any_other(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """During a deployment, a retry lets a newer worker run a job that an older one cannot."""
    now = datetime.now(UTC)
    await _queue(sessions, "learnt_later", now)

    ran = await run_next_job(sessions, {}, now)

    [job] = await stored_jobs()
    assert ran
    assert (job.status, job.attempts) == (JobStatus.QUEUED, 1)
    assert job.last_error == "LookupError: No handler runs jobs of kind 'learnt_later'."


async def test_a_dead_job_requeued_as_the_readme_shows_runs_once_more(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    runs = 0

    async def count(*_: Any) -> None:
        nonlocal runs
        runs += 1

    now = datetime.now(UTC)
    await _queue(sessions, "fixed_since", now)
    async with sessions() as session, session.begin():
        await session.execute(
            update(JobRecord).values(status=JobStatus.DEAD, attempts=MAX_ATTEMPTS)
        )
        dead = await session.scalar(select(JobRecord.id))
        # The statement that the README gives operators for replaying a dead job.
        await session.execute(
            text("UPDATE jobs SET status = 'queued', attempts = 0, run_at = now() WHERE id = :id"),
            {"id": dead},
        )

    while await run_next_job(sessions, {"fixed_since": count}, datetime.now(UTC)):
        pass

    assert runs == 1
    assert await stored_jobs() == []


async def test_jobs_dead_for_more_than_30_days_are_deleted_and_counted_in_the_log(
    sessions: Sessions, stored_jobs: StoredJobs, caplog: pytest.LogCaptureFixture
) -> None:
    """A queued job is kept however overdue it is, because it has not run yet."""
    now = datetime.now(UTC)
    await _queue(sessions, "overdue", now - timedelta(days=31))
    for kind, days_dead in (("charge", 31), ("charge", 40), ("email", 31), ("recent", 29)):
        await _queue(sessions, kind, now - timedelta(days=days_dead))
    async with sessions() as session, session.begin():
        await session.execute(
            update(JobRecord).where(JobRecord.kind != "overdue").values(status=JobStatus.DEAD)
        )

    async with sessions() as session:
        await delete_old_dead_jobs(session)
        await delete_old_dead_jobs(session)

    assert [job.kind for job in await stored_jobs()] == ["overdue", "recent"]
    assert sorted((record.levelno, record.getMessage()) for record in caplog.records) == [
        (logging.WARNING, "Deleted charge jobs that had been dead for 30 days: 2"),
        (logging.WARNING, "Deleted email jobs that had been dead for 30 days: 1"),
    ]


async def test_the_purge_of_dead_jobs_skips_a_locked_one(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """An operator who is replaying the job may hold its lock in an open transaction.

    Waiting for that lock would block the worker, even when it is asked to stop.
    """
    await _queue(sessions, "held", datetime.now(UTC) - timedelta(days=31))
    async with sessions() as session, session.begin():
        await session.execute(update(JobRecord).values(status=JobStatus.DEAD))

    async with sessions() as operator, operator.begin():
        await operator.execute(update(JobRecord).values(status=JobStatus.QUEUED))
        async with asyncio.timeout(WAIT_SECONDS), sessions() as session:
            await delete_old_dead_jobs(session)

    [job] = await stored_jobs()
    assert job.status is JobStatus.QUEUED


async def _queue(sessions: Sessions, kind: str, run_at: datetime, minutes_overdue: int = 0) -> None:
    async with sessions() as session, session.begin():
        await enqueue(session, kind, {"minutes_overdue": minutes_overdue}, run_at)
