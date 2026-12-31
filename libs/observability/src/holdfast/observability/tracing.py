"""Configures where a service process sends its traces.

The standard OpenTelemetry variables decide: OTEL_EXPORTER_OTLP_ENDPOINT, such as
http://jaeger:4318, and OTEL_SERVICE_NAME, such as bookings-api. Without an endpoint, the
process keeps OpenTelemetry's default tracer, which records nothing, so tests and local runs
need no tracing backend.
"""

import os

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.propagators.textmap import (
    CarrierT,
    Getter,
    Setter,
    TextMapPropagator,
    default_getter,
    default_setter,
)
from opentelemetry.sdk.environment_variables import OTEL_EXPORTER_OTLP_ENDPOINT
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def configure_tracing() -> TracerProvider | None:
    """Send this process's spans to the configured OTLP endpoint, if there is one.

    Spans are sent in batches in the background. The returned provider sends the last ones when
    the process exits normally. Returns None without an endpoint.
    """
    provider = create_tracer_provider()
    if provider is not None:
        trace.set_tracer_provider(provider)
    return provider


def create_tracer_provider() -> TracerProvider | None:
    """Return a provider that sends spans to the OTLP endpoint, or None if none is configured."""
    if not os.environ.get(OTEL_EXPORTER_OTLP_ENDPOINT):
        return None
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


class NoOpPropagator(TextMapPropagator):
    """A propagator that reads and writes no trace context, so every request starts a new trace.

    OpenTelemetry's empty composite propagator is no substitute: its extract() returns None
    instead of a context, which makes starting the next span fail.
    """

    def extract(
        self,
        carrier: CarrierT,
        context: Context | None = None,
        getter: Getter[CarrierT] = default_getter,
    ) -> Context:
        return context if context is not None else Context()

    def inject(
        self,
        carrier: CarrierT,
        context: Context | None = None,
        setter: Setter[CarrierT] = default_setter,
    ) -> None:
        pass

    @property
    def fields(self) -> set[str]:
        return set()
