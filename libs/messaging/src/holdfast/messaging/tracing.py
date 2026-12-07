"""How a message or a job carries the trace of the work that created it.

Each outbox row and each job stores the W3C Trace Context that is current when it is written, and
publishing the message, receiving it and running the job continue that trace, however much later
and in whichever process: everything a request sets off is one trace, such as a payment from the
request to its email, or a hold's expiry ten minutes after the request that made the booking. A
message carries the context in its AMQP headers, beside its envelope, so the contracts between the
services stay as they are. Only the trace's context travels, never baggage. Without a tracer
provider, spans record nothing, though a context that arrives is still passed on."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes

type TraceContext = dict[str, str]
"""A trace's context as W3C Trace Context headers, such as {"traceparent": "00-…-01"}."""

_tracer = trace.get_tracer("holdfast.messaging")
_propagator = TraceContextTextMapPropagator()
"""The trace's context alone. The process's global propagators also carry baggage: data that
anyone upstream could add, which would then travel in every row and message after it."""


def current() -> TraceContext | None:
    """The context of the trace in hand, to store with what it creates, or None outside one."""
    carrier: TraceContext = {}
    _propagator.inject(carrier)
    return carrier or None


@contextmanager
def span(
    name: str, parent: Mapping[str, str] | None, kind: SpanKind, attributes: Attributes
) -> Iterator[Span]:
    """A span that continues the trace `parent` carries, or starts one, current for the block. An
    exception that leaves the block makes it an error."""
    with _tracer.start_as_current_span(
        name, context=_propagator.extract(parent or {}), kind=kind, attributes=attributes
    ) as current_span:
        try:
            yield current_span
        except BaseException as error:
            # OpenTelemetry marks only Exceptions as errors, but a step cancelled midway, such as
            # a job whose worker's task is cancelled, or a publish whose confirm aiormq gave up
            # on, failed too.
            if not isinstance(error, Exception):
                current_span.set_status(StatusCode.ERROR, type(error).__name__)
            raise
