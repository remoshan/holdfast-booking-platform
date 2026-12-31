"""Tests of trace propagation through the outbox, RabbitMQ, the inbox and the job queue."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import aio_pika
import pytest
from aio_pika import Message
from opentelemetry import baggage, context, trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext, SpanKind, StatusCode
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from holdfast.messaging import inbox, tracing
from holdfast.messaging.envelope import Envelope
from holdfast.messaging.inbox import UNREADABLE, consume
from holdfast.messaging.jobs import Payload, enqueue, run_next_job
from holdfast.messaging.outbox import get_exchange, publish
from holdfast.messaging.records import JobRecord, JobStatus
from tests.support import (
    SENDER,
    WAIT_SECONDS,
    Ping,
    Sessions,
    StoredJobs,
    eventually,
    has_jobs,
    relay_once,
    take_all,
)

pytestmark = pytest.mark.anyio

type Spans = Callable[[], list[ReadableSpan]]

SPAN_EXPORTER = InMemorySpanExporter()
tracer = trace.get_tracer("tests")


@pytest.fixture(scope="module", autouse=True)
def record_spans() -> None:
    """Record every span that the process finishes.

    OpenTelemetry allows one tracer provider per process, so it stays for the rest of the run.
    """
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(SPAN_EXPORTER))
    trace.set_tracer_provider(provider)
    assert trace.get_tracer_provider() is provider, "A tracer provider was set before this one."


@pytest.fixture
def spans() -> Spans:
    """A function that returns the spans finished since the test started."""
    SPAN_EXPORTER.clear()

    def finished() -> list[ReadableSpan]:
        return list(SPAN_EXPORTER.get_finished_spans())

    return finished


async def test_a_message_continues_the_trace_of_the_change_that_sent_it(
    sessions: Sessions, rabbitmq_url: str, queue: str, spans: Spans
) -> None:
    with tracer.start_as_current_span("change") as change:
        async with sessions() as session, session.begin():
            await publish(session, "test.ping", Ping(number=1))

    await relay_once(sessions, rabbitmq_url)

    [message] = await take_all(rabbitmq_url, queue)
    [published] = _named(spans(), "publish test.ping")
    assert published.kind is SpanKind.PRODUCER
    assert _is_child(published, change.get_span_context())
    assert message.headers["traceparent"] == _traceparent(published)


async def test_a_publish_that_fails_is_an_error_and_the_next_one_a_span_of_its_own(
    sessions: Sessions, rabbitmq_url: str, spans: Spans
) -> None:
    """No queue is bound to the type, so RabbitMQ returns the message on each pass."""
    with tracer.start_as_current_span("change") as change:
        async with sessions() as session, session.begin():
            await publish(session, "test.unbound", Ping(number=1))

    for _ in range(2):
        await relay_once(sessions, rabbitmq_url)

    attempts = _named(spans(), "publish test.unbound")
    assert [attempt.status.status_code for attempt in attempts] == [StatusCode.ERROR] * 2
    assert all(_is_child(attempt, change.get_span_context()) for attempt in attempts)


async def test_a_job_runs_in_the_trace_of_the_work_that_queued_it(
    sessions: Sessions, spans: Spans
) -> None:
    now = datetime.now(UTC)
    with tracer.start_as_current_span("request") as request:
        async with sessions() as session, session.begin():
            await enqueue(session, "test.job", {}, now)
    current: list[SpanContext] = []

    async def handler(session: AsyncSession, payload: Payload, now: datetime) -> None:
        current.append(trace.get_current_span().get_span_context())

    ran = await run_next_job(sessions, {"test.job": handler}, now)

    [run] = _named(spans(), "run test.job")
    assert ran
    assert _is_child(run, request.get_span_context())
    assert current == [run.context]
    assert run.attributes is not None
    assert run.attributes["holdfast.job.attempt"] == 1


async def test_a_job_keeps_its_trace_but_no_baggage(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """Any caller upstream can set baggage, so it must not reach the stored rows and messages."""
    with tracer.start_as_current_span("request"):
        token = context.attach(baggage.set_baggage("added.by", "anyone"))
        try:
            async with sessions() as session, session.begin():
                await enqueue(session, "test.job", {}, datetime.now(UTC))
        finally:
            context.detach(token)

    [job] = await stored_jobs()
    assert job.trace_context is not None
    assert list(job.trace_context) == ["traceparent"]


async def test_a_job_queued_outside_any_trace_starts_one_of_its_own(
    sessions: Sessions, spans: Spans
) -> None:
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        await enqueue(session, "test.job", {}, now)

    async def handler(session: AsyncSession, payload: Payload, now: datetime) -> None:
        pass

    async with sessions() as session:
        # SQL NULL rather than JSON null, so that IS NULL finds jobs without a trace.
        stored_without_trace = await session.scalar(select(JobRecord.trace_context.is_(None)))
    await run_next_job(sessions, {"test.job": handler}, now)

    [run] = _named(spans(), "run test.job")
    assert stored_without_trace
    assert run.parent is None


async def test_a_failed_attempt_is_an_error_in_its_trace(sessions: Sessions, spans: Spans) -> None:
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        await enqueue(session, "test.job", {}, now)

    async def failing(session: AsyncSession, payload: Payload, now: datetime) -> None:
        raise ValueError("The test failed this job.")

    await run_next_job(sessions, {"test.job": failing}, now)

    [run] = _named(spans(), "run test.job")
    assert run.status.status_code is StatusCode.ERROR
    assert [event.name for event in run.events] == ["exception"]


async def test_a_retry_runs_in_the_trace_of_the_attempt_before_it(
    sessions: Sessions, spans: Spans
) -> None:
    now = datetime.now(UTC)
    with tracer.start_as_current_span("request") as request:
        async with sessions() as session, session.begin():
            await enqueue(session, "test.job", {}, now)
    attempts: list[datetime] = []

    async def fails_once(session: AsyncSession, payload: Payload, now: datetime) -> None:
        attempts.append(now)
        if len(attempts) == 1:
            raise ValueError("The test failed the first attempt.")

    await run_next_job(sessions, {"test.job": fails_once}, now)
    await run_next_job(sessions, {"test.job": fails_once}, now + timedelta(hours=1))

    runs = _named(spans(), "run test.job")
    assert [(run.attributes or {}).get("holdfast.job.attempt") for run in runs] == [1, 2]
    assert [run.status.status_code for run in runs] == [StatusCode.ERROR, StatusCode.UNSET]
    assert all(_is_child(run, request.get_span_context()) for run in runs)


async def test_a_cancelled_attempt_is_an_error_in_its_trace(
    sessions: Sessions, spans: Spans
) -> None:
    """Ctrl+C on Windows cancels the worker's task like this. The attempt rolls back."""
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        await enqueue(session, "test.job", {}, now)
    started = asyncio.Event()

    async def hangs(session: AsyncSession, payload: Payload, now: datetime) -> None:
        started.set()
        await asyncio.Event().wait()

    attempt = asyncio.create_task(run_next_job(sessions, {"test.job": hangs}, now))
    async with asyncio.timeout(WAIT_SECONDS):
        await started.wait()
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    [run] = _named(spans(), "run test.job")
    assert run.status.status_code is StatusCode.ERROR


async def test_an_attempt_whose_commit_fails_is_an_error_in_its_trace(
    sessions: Sessions, stored_jobs: StoredJobs, spans: Spans
) -> None:
    """The connection can drop at the commit, after the handler has succeeded."""
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        await enqueue(session, "test.job", {}, now)

    async def fails_at_commit(session: AsyncSession, payload: Payload, now: datetime) -> None:
        event.listen(session.sync_session, "before_commit", _fail_the_commit)

    with pytest.raises(OSError, match="The test failed the commit"):
        await run_next_job(sessions, {"test.job": fails_at_commit}, now)

    [run] = _named(spans(), "run test.job")
    [job] = await stored_jobs()
    assert run.status.status_code is StatusCode.ERROR
    assert (job.status, job.attempts) == (JobStatus.QUEUED, 0)


async def test_a_delivery_is_received_in_the_trace_its_headers_carry(
    sessions: Sessions, rabbitmq_url: str, queue: str, stored_jobs: StoredJobs, spans: Spans
) -> None:
    with tracer.start_as_current_span("publisher") as publisher:
        headers = tracing.current_context()
    envelope = Envelope(id=uuid4(), type="test.ping", time=datetime.now(UTC), data={"number": 1})
    await _deliver(rabbitmq_url, envelope.model_dump_json().encode(), headers)

    await _consume_until(rabbitmq_url, sessions, queue, lambda: has_jobs(stored_jobs))

    [received] = _named(spans(), "receive test.ping")
    [job] = await stored_jobs()
    assert received.kind is SpanKind.CONSUMER
    assert _is_child(received, publisher.get_span_context())
    assert job.trace_context == {"traceparent": _traceparent(received)}


async def test_an_unreadable_delivery_is_stored_in_the_trace_its_headers_carry(
    sessions: Sessions, rabbitmq_url: str, queue: str, stored_jobs: StoredJobs, spans: Spans
) -> None:
    """The dead job and its replays can then be traced to the work that sent the message."""
    with tracer.start_as_current_span("publisher") as publisher:
        headers = tracing.current_context()
    await _deliver(rabbitmq_url, b"not an envelope", headers)

    await _consume_until(rabbitmq_url, sessions, queue, lambda: has_jobs(stored_jobs))

    [received] = _named(spans(), "receive test.ping")
    [dead_job] = await stored_jobs()
    assert (dead_job.kind, dead_job.status) == (UNREADABLE, JobStatus.DEAD)
    assert received.status.status_code is StatusCode.ERROR
    assert _is_child(received, publisher.get_span_context())
    assert dead_job.trace_context == {"traceparent": _traceparent(received)}


async def test_a_delivery_whose_store_fails_to_commit_is_stored_by_the_next_attempt(
    sessions: Sessions,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    spans: Spans,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each attempt has a separate span, which is an error if its transaction does not commit."""
    receive = inbox.receive
    failed: list[bool] = []

    async def fails_to_commit_once(
        session: AsyncSession, body: bytes, sender: str | None, now: datetime
    ) -> None:
        await receive(session, body, sender, now)
        if not failed:
            failed.append(True)
            event.listen(session.sync_session, "before_commit", _fail_the_commit)

    monkeypatch.setattr(inbox, "receive", fails_to_commit_once)
    written = _SpanRecordingHandler()
    logging.getLogger(inbox.__name__).addHandler(written)
    with tracer.start_as_current_span("publisher") as publisher:
        headers = tracing.current_context()
    envelope = Envelope(id=uuid4(), type="test.ping", time=datetime.now(UTC), data={"number": 1})
    await _deliver(rabbitmq_url, envelope.model_dump_json().encode(), headers)

    try:
        await _consume_until(rabbitmq_url, sessions, queue, lambda: has_jobs(stored_jobs))
    finally:
        logging.getLogger(inbox.__name__).removeHandler(written)

    attempts = _named(spans(), "receive test.ping")
    assert [attempt.status.status_code for attempt in attempts] == [
        StatusCode.ERROR,
        StatusCode.UNSET,
    ]
    assert all(_is_child(attempt, publisher.get_span_context()) for attempt in attempts)
    assert len(await stored_jobs()) == 1
    # The failure is logged inside the span of its attempt, so the log line names the trace.
    assert written.records == [
        ("A delivery could not be stored; trying again shortly", attempts[0].context)
    ]


class _SpanRecordingHandler(logging.Handler):
    """Records the span that is current when each log record is written."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[str, SpanContext | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.getMessage(), trace.get_current_span().get_span_context()))


def _fail_the_commit(session: Session) -> None:
    """Raise for the commit of the transaction, but not for the release of a savepoint."""
    if not session.in_nested_transaction():
        raise OSError("The test failed the commit.")


def _named(spans: list[ReadableSpan], name: str) -> list[ReadableSpan]:
    return [span for span in spans if span.name == name]


def _is_child(span: ReadableSpan, parent: SpanContext) -> bool:
    return (
        span.parent is not None
        and span.parent.span_id == parent.span_id
        and span.parent.trace_id == parent.trace_id
    )


def _traceparent(span: ReadableSpan) -> str:
    """Return the W3C traceparent header that identifies the span."""
    named = span.get_span_context()
    assert named is not None
    return f"00-{named.trace_id:032x}-{named.span_id:016x}-{named.trace_flags:02x}"


async def _deliver(rabbitmq_url: str, body: bytes, headers: dict[str, str] | None) -> None:
    """Publish a test.ping message directly to the exchange, with the given headers."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await get_exchange(await connection.channel())
        message = Message(body, headers={**(headers or {})}, user_id=SENDER)
        await exchange.publish(message, routing_key="test.ping")


async def _consume_until(
    rabbitmq_url: str, sessions: Sessions, queue: str, condition: Callable[[], Awaitable[bool]]
) -> None:
    """Run the consumer on the test's queue until the condition holds."""
    stopping = asyncio.Event()
    async with await aio_pika.connect(rabbitmq_url) as connection:
        consumer = asyncio.create_task(consume(connection, sessions, queue, stopping))
        try:
            await eventually(condition)
        finally:
            stopping.set()
            await consumer
