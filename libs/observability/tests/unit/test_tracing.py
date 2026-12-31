"""Unit tests of the tracer configuration and the propagator that ignores incoming traces."""

import pytest
from opentelemetry import baggage
from opentelemetry.context import Context
from opentelemetry.sdk.environment_variables import (
    OTEL_EXPORTER_OTLP_ENDPOINT,
    OTEL_SERVICE_NAME,
)
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from holdfast.observability.tracing import NoOpPropagator, create_tracer_provider

A_TRACE = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def test_a_process_whose_environment_names_no_endpoint_traces_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(OTEL_EXPORTER_OTLP_ENDPOINT, raising=False)

    assert create_tracer_provider() is None


def test_a_process_sends_its_spans_as_the_service_its_environment_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(OTEL_EXPORTER_OTLP_ENDPOINT, "http://jaeger:4318")
    monkeypatch.setenv(OTEL_SERVICE_NAME, "bookings-api")

    provider = create_tracer_provider()

    assert provider is not None
    try:
        assert provider.resource.attributes["service.name"] == "bookings-api"
    finally:
        provider.shutdown()


def test_the_no_op_propagator_reads_no_trace_and_writes_none() -> None:
    """The extracted context is empty but not None, so spans started with it begin new traces."""
    read = NoOpPropagator().extract({"traceparent": A_TRACE, "baggage": "added.by=anyone"})
    current = baggage.set_baggage(
        "added.by", "anyone", TraceContextTextMapPropagator().extract({"traceparent": A_TRACE})
    )
    written: dict[str, str] = {}
    NoOpPropagator().inject(written, current)

    assert read == Context()
    assert written == {}
