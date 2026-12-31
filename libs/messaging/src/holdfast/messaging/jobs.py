"""The job queue: work that runs after the transaction that queued it commits.

A job runs in the transaction that claimed it, and its writes commit together with its removal
from the queue. A worker that stops at any point therefore neither loses a job's database work
nor applies it twice. Effects outside the database, such as an email or a call to the payment
provider, can be repeated, because the worker can stop after them but before the commit.

A job that has failed MAX_ATTEMPTS times is dead: it is kept, but runs again only if an
operator requeues it.
"""

import logging
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from holdfast.messaging import tracing
from holdfast.messaging.records import JobRecord, JobStatus
from holdfast.messaging.tracing import TraceContext

MAX_ATTEMPTS = 10
# Counted from the start of the failed attempt. Doubles after every failure, so MAX_ATTEMPTS
# attempts span about four hours.
FIRST_RETRY_DELAY = timedelta(seconds=30)
# Long enough to notice a dead job, fix its cause and requeue it. Not longer, because its
# payload and last error can contain personal data, such as an email address.
DEAD_JOB_RETENTION = timedelta(days=30)

type Payload = dict[str, Any]
# Runs one job inside the transaction that claimed it, which it must not commit. The datetime
# is the time of the attempt.
type Handler = Callable[[AsyncSession, Payload, datetime], Awaitable[None]]

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Job:
    """A job as JobRecord stores it. A job that succeeds is deleted."""

    id: UUID
    kind: str
    payload: Payload
    status: JobStatus
    attempts: int
    run_at: datetime
    last_error: str | None
    trace_context: TraceContext | None

    def fail(self, error: str, now: datetime) -> Job:
        """Return the job after a failed attempt: due again later, or dead if it was the last."""
        attempts = self.attempts + 1
        if attempts >= MAX_ATTEMPTS:
            return replace(
                self, attempts=attempts, status=JobStatus.DEAD, run_at=now, last_error=error
            )
        retry_at = now + FIRST_RETRY_DELAY * 2 ** (attempts - 1)
        return replace(self, attempts=attempts, run_at=retry_at, last_error=error)


async def enqueue(session: AsyncSession, kind: str, payload: Payload, run_at: datetime) -> None:
    """Queue a job that is due at `run_at`.

    The job is part of the caller's transaction, so it exists only if that transaction commits.
    It continues the current trace.
    """
    session.add(
        JobRecord(
            kind=kind,
            payload=payload,
            status=JobStatus.QUEUED,
            attempts=0,
            run_at=run_at,
            trace_context=tracing.current_context(),
        )
    )
    await session.flush()


async def claim_next(session: AsyncSession, now: datetime) -> Job | None:
    """Lock and return the most overdue job, or None if no job is due.

    SKIP LOCKED lets workers claim different jobs without blocking each other. The lock is held
    until the transaction ends, so a crashed worker releases its job immediately.
    """
    record = await session.scalar(
        select(JobRecord)
        .where(JobRecord.status == JobStatus.QUEUED, JobRecord.run_at <= now)
        .order_by(JobRecord.run_at)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    return None if record is None else _to_job(record)


async def run_next_job(
    sessions: async_sessionmaker[AsyncSession], handlers: Mapping[str, Handler], now: datetime
) -> bool:
    """Run the most overdue job, if one is due, and return whether one ran.

    A job whose kind has no handler fails like any other. During a deployment, a newer worker
    that has the handler can therefore run it on a later attempt.
    """
    async with sessions() as session, session.begin():
        job = await claim_next(session, now)
        if job is None:
            return False
        with tracing.span(
            f"run {job.kind}",
            job.trace_context,
            SpanKind.INTERNAL,
            {"holdfast.job.id": str(job.id), "holdfast.job.attempt": job.attempts + 1},
        ) as span:
            failure: tuple[Job, Exception] | None = None
            try:
                # The savepoint undoes the writes of a failed job but keeps the transaction and
                # its lock, so the failure is recorded before another worker can claim the job.
                async with session.begin_nested():
                    handler = handlers.get(job.kind)
                    if handler is None:
                        raise LookupError(f"No handler runs jobs of kind {job.kind!r}.")
                    await handler(session, job.payload, now)
            except Exception as error:
                span.record_exception(error)
                span.set_status(StatusCode.ERROR, type(error).__name__)
                failure = (job.fail(f"{type(error).__name__}: {error}", now), error)
                await _save_failure(session, failure[0])
            else:
                await session.execute(delete(JobRecord).where(JobRecord.id == job.id))
            # Commit inside the span, so that a failed commit marks the attempt as an error in
            # its trace. Log after the commit, so that the log never reports an attempt that
            # was rolled back.
            await session.commit()
            if failure is None:
                logger.info("Job %s (%s) succeeded", job.id, job.kind)
            else:
                _log_failure(*failure)
    return True


async def delete_old_dead_jobs(session: AsyncSession) -> None:
    """Delete the jobs that have been dead for longer than DEAD_JOB_RETENTION.

    Their work will never run, so a warning reports how many of each kind were deleted. A job
    that another transaction has locked, such as an operator's, is left for the next day, so
    that the worker never waits for it.
    """
    old_dead_jobs = (
        select(JobRecord.id)
        .where(
            JobRecord.status == JobStatus.DEAD,
            JobRecord.run_at < func.now() - DEAD_JOB_RETENTION,
        )
        .with_for_update(skip_locked=True)
    )
    async with session.begin():
        kinds = await session.scalars(
            delete(JobRecord).where(JobRecord.id.in_(old_dead_jobs)).returning(JobRecord.kind)
        )
        deleted = Counter(kinds)
    for kind, count in deleted.items():
        logger.warning(
            "Deleted %s jobs that had been dead for %d days: %d",
            kind,
            DEAD_JOB_RETENTION.days,
            count,
        )


async def _save_failure(session: AsyncSession, job: Job) -> None:
    await session.execute(
        update(JobRecord)
        .where(JobRecord.id == job.id)
        .values(
            status=job.status, attempts=job.attempts, run_at=job.run_at, last_error=job.last_error
        )
    )


def _log_failure(job: Job, error: Exception) -> None:
    if job.status is JobStatus.DEAD:
        logger.error(
            "Job %s (%s) failed %d times and is dead",
            job.id,
            job.kind,
            job.attempts,
            exc_info=error,
        )
    else:
        logger.warning(
            "Job %s (%s) failed; retrying at %s", job.id, job.kind, job.run_at, exc_info=error
        )


def _to_job(record: JobRecord) -> Job:
    return Job(
        id=record.id,
        kind=record.kind,
        payload=record.payload,
        status=record.status,
        attempts=record.attempts,
        run_at=record.run_at,
        last_error=record.last_error,
        trace_context=record.trace_context,
    )
