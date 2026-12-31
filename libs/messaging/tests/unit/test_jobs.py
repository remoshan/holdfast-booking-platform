from datetime import UTC, datetime, timedelta
from uuid import uuid4

from holdfast.messaging.jobs import MAX_ATTEMPTS, Job
from holdfast.messaging.records import JobStatus

NOW = datetime(2026, 11, 12, 9, 0, tzinfo=UTC)


def _job(attempts: int = 0) -> Job:
    return Job(
        id=uuid4(),
        kind="send_reminder",
        payload={},
        status=JobStatus.QUEUED,
        attempts=attempts,
        run_at=NOW,
        last_error=None,
        trace_context=None,
    )


def test_a_failed_job_is_retried_after_a_delay_that_doubles_each_time() -> None:
    job = _job()
    delays = []
    for _ in range(MAX_ATTEMPTS - 1):
        job = job.fail("SMTPConnectError: the mail server is down", NOW)
        delays.append(job.run_at - NOW)

    assert delays == [timedelta(seconds=30) * 2**retry for retry in range(MAX_ATTEMPTS - 1)]
    assert (job.status, job.attempts) == (JobStatus.QUEUED, MAX_ATTEMPTS - 1)
    assert job.last_error == "SMTPConnectError: the mail server is down"


def test_a_job_that_fails_for_the_last_time_is_dead_from_then_on() -> None:
    """The retention period counts from the last attempt, not from the due time.

    The two can be far apart if no worker was running.
    """
    died_at = NOW + timedelta(days=40)

    job = _job(attempts=MAX_ATTEMPTS - 1).fail("NotFoundError: gone", died_at)

    assert (job.status, job.attempts, job.run_at, job.last_error) == (
        JobStatus.DEAD,
        MAX_ATTEMPTS,
        died_at,
        "NotFoundError: gone",
    )
