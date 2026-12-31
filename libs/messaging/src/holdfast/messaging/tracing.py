"""Continues a trace through the outbox, RabbitMQ and the job queue.

Every outbox row and job stores the W3C Trace Context that is current when it is written.
Publishing the message, receiving it and running the job continue that trace, so everything
that a request causes is one trace across all services. Messages carry the context in their
AMQP headers, outside the envelope and therefore outside the contracts between the services.
"""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes

# W3C Trace Context headers, such as {"traceparent": "00-<trace id>-<span id>-01"}.
type TraceContext = dict[str, str]

_tracer = trace.get_tracer("holdfast.messaging")
# Not OpenTelemetry's global propagators, which by default also carry baggage: any upstream
# caller could add data that would then be copied into every row and message.
_propagator = TraceContextTextMapPropagator()


def current_context() -> TraceContext | None:
    """Return the current trace context for storage, or None outside a trace."""
    carrier: TraceContext = {}
    _propagator.inject(carrier)
    return carrier or None


@contextmanager
def span(
    name: str, parent: Mapping[str, str] | None, kind: SpanKind, attributes: Attributes
) -> Iterator[Span]:
    """Open a span that is current for the block, as a child of `parent` or as a new trace.

    An exception that leaves the block marks the span as an error. Without a tracer provider,
    the span records nothing, but the context of `parent` is passed on.
    """
    with _tracer.start_as_current_span(
        name, context=_propagator.extract(parent or {}), kind=kind, attributes=attributes
    ) as current_span:
        try:
            yield current_span
        except BaseException as error:
            # OpenTelemetry marks a span as an error only for an Exception. CancelledError is
            # not one, but the step has failed too: its task was cancelled, or aiormq gave up
            # on the publish.
            if not isinstance(error, Exception):
                current_span.set_status(StatusCode.ERROR, type(error).__name__)
            raise
