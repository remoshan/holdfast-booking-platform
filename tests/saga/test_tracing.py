"""A booking traced end to end through the three services. Paying for it, the command to charge it,
the charge, its outcome, the confirmation and the email that tells its booker are spans of one
trace, each the child of the span that caused it; and a hold that runs out is part of the trace of
the request that made the booking, which names it. No request continues a trace its client names, a
health check leaves no span, and the API's lines about a booking or an unexpected error name the
trace of their request."""

import logging
from collections.abc import Callable, Iterator

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanContext, SpanKind, StatusCode

from holdfast.bookings.services import bookings as booking_service
from system import Booker, System

pytestmark = pytest.mark.anyio

type Spans = Callable[[], list[ReadableSpan]]

RECORDED = InMemorySpanExporter()
CLIENT_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
PAYMENT = [
    "publish bookings.charge_booking",
    "receive bookings.charge_booking",
    "run bookings.charge_booking",
    "publish payments.charge_succeeded",
    "receive payments.charge_succeeded",
    "run payments.charge_succeeded",
    "publish bookings.booking_confirmed",
    "receive bookings.booking_confirmed",
    "run bookings.booking_confirmed",
]
"""What paying sets off, in order: each span the child of the one before it, the request first."""


@pytest.fixture(scope="module", autouse=True)
def record_spans() -> None:
    """Record every span the process finishes, the services' included, since they all run here.
    OpenTelemetry lets a process set its tracer provider only once, so it stays for the rest of
    the run."""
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


class SpanOfEachRecord(logging.Handler):
    """Notes the span in hand as each record is written, the span a JSON log line names."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[str, SpanContext | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.getMessage(), trace.get_current_span().get_span_context()))


@pytest.fixture
def api_records() -> Iterator[SpanOfEachRecord]:
    """The records the API's routes write, each with the span in hand as it was written."""
    api = logging.getLogger("holdfast.bookings.api")
    written, level = SpanOfEachRecord(), api.level
    api.setLevel(logging.INFO)
    api.addHandler(written)
    yield written
    api.removeHandler(written)
    api.setLevel(level)


async def test_paying_for_a_booking_is_one_trace_from_the_request_to_the_email(
    system: System, booker: Booker, spans: Spans
) -> None:
    booking = await booker.book()

    await booker.pay(booking)
    await system.settle()

    finished = spans()
    [request] = [span for span in _requests_about(finished, booking) if span.name.endswith("/pay")]
    # A step that failed, such as a publish RabbitMQ was too slow to confirm, is tried again in
    # a span beside it: the chain runs through the steps that succeeded.
    succeeded = [span for span in finished if span.status.status_code is not StatusCode.ERROR]
    chain = [request]
    for name in PAYMENT:
        [child] = [span for span in succeeded if span.name == name and _is_child(span, chain[-1])]
        chain.append(child)
    assert len({_trace_id(span) for span in chain}) == 1
    assert await system.emails(booking) == ["confirmed"]


@pytest.mark.usefixtures("short_holds")
async def test_a_hold_that_runs_out_is_part_of_the_trace_of_its_booking(
    system: System, booker: Booker, spans: Spans
) -> None:
    booking = await booker.book()

    await system.until(booking, "expired", None)
    await system.settle()

    finished = spans()
    [request] = _requests_about(finished, booking)
    [expiry] = [span for span in finished if span.name == "run expire_hold"]
    assert _is_child(expiry, request)


async def test_a_request_continues_no_trace_that_its_client_names(
    booker: Booker, spans: Spans
) -> None:
    """Requests come from anywhere: continuing a client's trace would let it switch tracing off
    for all its request sets off, or send state of its own along into every service."""
    booking = await booker.book(
        {
            "traceparent": f"00-{CLIENT_TRACE_ID}-b7ad6b7169203331-01",
            "tracestate": "client=state",
            "baggage": "added.by=a-client",
        }
    )

    [request] = _requests_about(spans(), booking)
    assert request.parent is None
    assert f"{_trace_id(request):032x}" != CLIENT_TRACE_ID
    assert request.context is not None
    assert not request.context.trace_state


async def test_a_health_check_leaves_no_span(system: System, spans: Spans) -> None:
    """Health checks never stop, and would bury the rest."""
    await system.check_health()

    assert [span.name for span in spans() if span.kind is SpanKind.SERVER] == []


async def test_the_line_about_a_booking_names_the_trace_of_its_request(
    booker: Booker, spans: Spans, api_records: SpanOfEachRecord
) -> None:
    booking = await booker.book()

    [request] = _requests_about(spans(), booking)
    assert api_records.records == [(f"Booking {booking['id']} is held", request.get_span_context())]


async def test_an_unexpected_error_is_logged_in_the_trace_of_its_request(
    booker: Booker, spans: Spans, api_records: SpanOfEachRecord, monkeypatch: pytest.MonkeyPatch
) -> None:
    booking = await booker.book()

    async def fails(*_: object) -> None:
        raise RuntimeError("The test broke cancelling.")

    monkeypatch.setattr(booking_service, "cancel_booking", fails)
    # The test's client raises what the application raised, after its problem response.
    with pytest.raises(RuntimeError):
        await booker.ask_to_cancel(booking)

    [request] = [
        span for span in spans() if span.kind is SpanKind.SERVER and span.name.endswith("/cancel")
    ]
    assert ("An unexpected error ended the request", request.get_span_context()) in (
        api_records.records
    )


def _requests_about(spans: list[ReadableSpan], booking: dict[str, str]) -> list[ReadableSpan]:
    """The API's spans for the requests that made, paid for or cancelled the booking."""
    return [
        span
        for span in spans
        if span.kind is SpanKind.SERVER
        and span.attributes is not None
        and span.attributes.get("holdfast.booking.id") == booking["id"]
    ]


def _is_child(span: ReadableSpan, parent: ReadableSpan) -> bool:
    context = parent.get_span_context()
    return (
        span.parent is not None
        and context is not None
        and span.parent.span_id == context.span_id
        and span.parent.trace_id == context.trace_id
    )


def _trace_id(span: ReadableSpan) -> int:
    context = span.get_span_context()
    assert context is not None
    return context.trace_id
