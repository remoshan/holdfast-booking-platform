"""Where a service process sends its traces: to the OTLP endpoint its environment names, as the
service its environment names, or nowhere if it names none.

The standard OpenTelemetry variables say so: OTEL_EXPORTER_OTLP_ENDPOINT, such as
http://jaeger:4318, and OTEL_SERVICE_NAME, such as bookings-api. Without an endpoint, a process
keeps OpenTelemetry's default tracer, which records nothing, so tests and local runs need no
tracing backend. A process that takes requests from outside can also refuse to continue the
traces they name, with NoPropagation."""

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
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

ENDPOINT = "OTEL_EXPORTER_OTLP_ENDPOINT"


def configure_tracing() -> TracerProvider | None:
    """Send this process's spans to the OTLP endpoint the environment names, if it names one, and
    return the provider that sends them, or None. They go in batches, in the background, and the
    provider sends the last as the process exits normally."""
    provider = tracer_provider()
    if provider is not None:
        trace.set_tracer_provider(provider)
    return provider


def tracer_provider() -> TracerProvider | None:
    """A tracer provider that sends spans to the OTLP endpoint the environment names, or None if
    it names none."""
    if not os.environ.get(ENDPOINT):
        return None
    provider = TracerProvider(resource=Resource.create())
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return provider


class NoPropagation(TextMapPropagator):
    """Reads no trace from what arrives and writes none into what leaves, so that every request
    starts a trace of its own. OpenTelemetry's own way to set no propagators, an empty composite,
    extracts no context at all, which breaks every span that follows."""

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
