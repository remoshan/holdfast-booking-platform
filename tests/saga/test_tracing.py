"""Tests of the traces that span the three services.

A payment is one trace from the request to the email, and the expiry of a hold belongs to the
trace of the request that made the booking.
"""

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

SPAN_EXPORTER = InMemorySpanExporter()
CLIENT_TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
# The spans that a payment request causes, in order. Each is the child of the one before it,
# and the first is the child of the request.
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


class SpanRecordingHandler(logging.Handler):
    """Records the span that is current when each log record is written."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[tuple[str, SpanContext | None]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.getMessage(), trace.get_current_span().get_span_context()))


@pytest.fixture
def api_records() -> Iterator[SpanRecordingHandler]:
    """The log records of the API's routes, each with the span that was current."""
    api = logging.getLogger("holdfast.bookings.api")
    written, level = SpanRecordingHandler(), api.level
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
    # A failed step, such as a publish that RabbitMQ confirmed too late, is retried in a
    # sibling span. The chain follows the steps that succeeded.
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

    await system.wait_for_state(booking, "expired", None)
    await system.settle()

    finished = spans()
    [request] = _requests_about(finished, booking)
    [expiry] = [span for span in finished if span.name == "run expire_hold"]
    assert _is_child(expiry, request)


async def test_a_request_continues_no_trace_that_its_client_names(
    booker: Booker, spans: Spans
) -> None:
    """An untrusted client could use trace headers to disable sampling or to inject tracestate.

    Both would propagate to every service.
    """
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
    """The spans of frequent health checks would make the other traces hard to find."""
    await system.check_health()

    assert [span.name for span in spans() if span.kind is SpanKind.SERVER] == []


async def test_the_line_about_a_booking_names_the_trace_of_its_request(
    booker: Booker, spans: Spans, api_records: SpanRecordingHandler
) -> None:
    booking = await booker.book()

    [request] = _requests_about(spans(), booking)
    assert api_records.records == [(f"Booking {booking['id']} is held", request.get_span_context())]


async def test_an_unexpected_error_is_logged_in_the_trace_of_its_request(
    booker: Booker, spans: Spans, api_records: SpanRecordingHandler, monkeypatch: pytest.MonkeyPatch
) -> None:
    booking = await booker.book()

    async def fails(*_: object) -> None:
        raise RuntimeError("The test broke cancelling.")

    monkeypatch.setattr(booking_service, "cancel_booking", fails)
    # The test client re-raises the application's exception after the problem response.
    with pytest.raises(RuntimeError):
        await booker.ask_to_cancel(booking)

    [request] = [
        span for span in spans() if span.kind is SpanKind.SERVER and span.name.endswith("/cancel")
    ]
    assert ("An unexpected error ended the request", request.get_span_context()) in (
        api_records.records
    )


def _requests_about(spans: list[ReadableSpan], booking: dict[str, str]) -> list[ReadableSpan]:
    """Return the API's spans for the requests that made, paid for or cancelled the booking."""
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
