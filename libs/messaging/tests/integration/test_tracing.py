"""Each message and each job carries the trace of the work that created it: publishing the message,
receiving it and running the job continue that trace, whenever and wherever they happen. Only the
trace travels, and a step that fails, cancelled ones included, is an error in it."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import aio_pika
import pytest
from aio_pika import Message
from aio_pika.abc import AbstractIncomingMessage
from opentelemetry import baggage, context, trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext, SpanKind, StatusCode
from pydantic import BaseModel
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import Session

from holdfast.messaging import inbox, tracing
from holdfast.messaging.envelope import Envelope
from holdfast.messaging.inbox import UNREADABLE, consume, declare_queue
from holdfast.messaging.jobs import Payload, enqueue, run_next_job
from holdfast.messaging.outbox import declare_exchange, publish, relay
from holdfast.messaging.records import JobRecord, JobStatus
from tests.support import StoredJobs, eventually

pytestmark = pytest.mark.anyio

type Sessions = async_sessionmaker[AsyncSession]
type Spans = Callable[[], list[ReadableSpan]]

RECORDED = InMemorySpanExporter()
tracer = trace.get_tracer("tests")


class Ping(BaseModel):
    number: int


@pytest.fixture(scope="module", autouse=True)
def record_spans() -> None:
    """Record every span the process finishes. OpenTelemetry lets a process set its tracer
    provider only once, so it stays for the rest of the run."""
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(RECORDED))
    trace.set_tracer_provider(provider)
    assert trace.get_tracer_provider() is provider, "A tracer provider was set before this one."


@pytest.fixture
def spans() -> Spans:
    """The spans finished during the test."""
    RECORDED.clear()

    def finished() -> list[ReadableSpan]:
        return list(RECORDED.get_finished_spans())

    return finished


async def test_a_message_continues_the_trace_of_the_change_that_sent_it(
    sessions: Sessions, rabbitmq_url: str, queue: str, spans: Spans
) -> None:
    with tracer.start_as_current_span("change") as change:
        async with sessions() as session, session.begin():
            await publish(session, "test.ping", Ping(number=1))
    await _bind(rabbitmq_url, queue, "test.ping")

    await _relay(sessions, rabbitmq_url)

    [message] = await _take_all(rabbitmq_url, queue)
    [published] = _named(spans(), "publish test.ping")
    assert published.kind is SpanKind.PRODUCER
    assert _is_child(published, change.get_span_context())
    assert message.headers["traceparent"] == _traceparent(published)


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


async def test_a_job_keeps_its_trace_and_none_of_the_baggage_beside_it(
    sessions: Sessions, stored_jobs: StoredJobs
) -> None:
    """Baggage is data that anyone upstream could add, so it must not travel on into every row and
    message after it."""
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
        # SQL NULL, not JSON's null, so that a query for jobs without a trace finds it.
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
    """As when its worker's task is cancelled, as Ctrl+C does on Windows: the attempt rolls back,
    and did not happen."""
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        await enqueue(session, "test.job", {}, now)
    started = asyncio.Event()

    async def hangs(session: AsyncSession, payload: Payload, now: datetime) -> None:
        started.set()
        await asyncio.Event().wait()

    attempt = asyncio.create_task(run_next_job(sessions, {"test.job": hangs}, now))
    async with asyncio.timeout(10):
        await started.wait()
    attempt.cancel()
    with pytest.raises(asyncio.CancelledError):
        await attempt

    [run] = _named(spans(), "run test.job")
    assert run.status.status_code is StatusCode.ERROR


async def test_an_attempt_whose_commit_fails_is_an_error_in_its_trace(
    sessions: Sessions, stored_jobs: StoredJobs, spans: Spans
) -> None:
    """As when the connection drops at the last moment: the attempt did not happen."""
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
        headers = tracing.current()
    envelope = Envelope(id=uuid4(), type="test.ping", time=datetime.now(UTC), data={"number": 1})
    await _bind(rabbitmq_url, queue, "test.ping")
    await _deliver(rabbitmq_url, envelope.model_dump_json().encode(), headers)

    await _consume_until(rabbitmq_url, sessions, queue, lambda: _has_jobs(stored_jobs))

    [received] = _named(spans(), "receive test.ping")
    [job] = await stored_jobs()
    assert received.kind is SpanKind.CONSUMER
    assert _is_child(received, publisher.get_span_context())
    assert job.trace_context == {"traceparent": _traceparent(received)}


async def test_an_unreadable_delivery_is_buried_in_the_trace_its_headers_carry(
    sessions: Sessions, rabbitmq_url: str, queue: str, stored_jobs: StoredJobs, spans: Spans
) -> None:
    """So that the dead job, and the delivery read again once it is requeued after a fix, can be
    traced back to the work that sent it."""
    with tracer.start_as_current_span("publisher") as publisher:
        headers = tracing.current()
    await _bind(rabbitmq_url, queue, "test.ping")
    await _deliver(rabbitmq_url, b"not an envelope", headers)

    await _consume_until(rabbitmq_url, sessions, queue, lambda: _has_jobs(stored_jobs))

    [received] = _named(spans(), "receive test.ping")
    [buried] = await stored_jobs()
    assert (buried.kind, buried.status) == (UNREADABLE, JobStatus.DEAD)
    assert received.status.status_code is StatusCode.ERROR
    assert _is_child(received, publisher.get_span_context())
    assert buried.trace_context == {"traceparent": _traceparent(received)}


async def test_a_delivery_whose_store_fails_to_commit_is_stored_by_the_next_attempt(
    sessions: Sessions,
    rabbitmq_url: str,
    queue: str,
    stored_jobs: StoredJobs,
    spans: Spans,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each attempt is a span of its own, an error until its transaction commits."""
    receive = inbox.receive
    failed: list[bool] = []

    async def fails_to_commit_once(session: AsyncSession, body: bytes, now: datetime) -> None:
        await receive(session, body, now)
        if not failed:
            failed.append(True)
            event.listen(session.sync_session, "before_commit", _fail_the_commit)

    monkeypatch.setattr(inbox, "receive", fails_to_commit_once)
    written = _SpanOfEachRecord()
    logging.getLogger(inbox.__name__).addHandler(written)
    with tracer.start_as_current_span("publisher") as publisher:
        headers = tracing.current()
    envelope = Envelope(id=uuid4(), type="test.ping", time=datetime.now(UTC), data={"number": 1})
    await _bind(rabbitmq_url, queue, "test.ping")
    await _deliver(rabbitmq_url, envelope.model_dump_json().encode(), headers)

    try:
        await _consume_until(rabbitmq_url, sessions, queue, lambda: _has_jobs(stored_jobs))
    finally:
        logging.getLogger(inbox.__name__).removeHandler(written)

    attempts = _named(spans(), "receive test.ping")
    assert [attempt.status.status_code for attempt in attempts] == [
        StatusCode.ERROR,
        StatusCode.UNSET,
    ]
    assert all(_is_child(attempt, publisher.get_span_context()) for attempt in attempts)
    assert len(await stored_jobs()) == 1
    # The failure is logged in the span of the attempt that failed, so its line names the trace.
    assert written.records == [
        ("A delivery could not be stored; trying again shortly", attempts[0].context)
    ]


class _SpanOfEachRecord(logging.Handler):
    """Notes the span in hand as each record is written, the span a JSON log line names."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[str, SpanContext | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.getMessage(), trace.get_current_span().get_span_context()))


def _fail_the_commit(session: Session) -> None:
    """Fail the transaction's own commit, not the release of a savepoint inside it."""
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
    """The W3C traceparent header that names the span as the parent of what follows it."""
    named = span.get_span_context()
    assert named is not None
    return f"00-{named.trace_id:032x}-{named.span_id:016x}-{named.trace_flags:02x}"


async def _relay(sessions: Sessions, rabbitmq_url: str) -> int:
    """One pass of the relay, on a connection of its own."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await declare_exchange(await connection.channel(on_return_raises=True))
        return await relay(sessions, exchange, asyncio.Event())


async def _bind(rabbitmq_url: str, queue: str, *message_types: str) -> None:
    async with await aio_pika.connect(rabbitmq_url) as connection:
        await declare_queue(await connection.channel(), queue, message_types)


async def _deliver(rabbitmq_url: str, body: bytes, headers: dict[str, str] | None) -> None:
    """Publish a test.ping straight to the exchange, carrying the headers given."""
    async with await aio_pika.connect(rabbitmq_url) as connection:
        exchange = await declare_exchange(await connection.channel())
        await exchange.publish(Message(body, headers={**(headers or {})}), routing_key="test.ping")


async def _consume_until(
    rabbitmq_url: str, sessions: Sessions, queue: str, condition: Callable[[], Awaitable[bool]]
) -> None:
    """Run the consumer of the test's queue until the condition holds."""
    stopping = asyncio.Event()
    async with await aio_pika.connect(rabbitmq_url) as connection:
        consumer = asyncio.create_task(
            consume(connection, sessions, queue, ["test.ping"], stopping)
        )
        try:
            await eventually(condition)
        finally:
            stopping.set()
            await consumer


async def _has_jobs(stored_jobs: StoredJobs) -> bool:
    return bool(await stored_jobs())


async def _take_all(rabbitmq_url: str, queue: str) -> list[AbstractIncomingMessage]:
    messages = []
    async with await aio_pika.connect(rabbitmq_url) as connection:
        declared = await (await connection.channel()).get_queue(queue)
        while (message := await declared.get(no_ack=True, fail=False)) is not None:
            messages.append(message)
    return messages
