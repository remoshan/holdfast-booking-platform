"""Where a service process sends its traces, as its environment says or nowhere, and a propagator
that continues no trace from outside."""

import pytest
from opentelemetry import baggage
from opentelemetry.context import Context
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from holdfast.observability.tracing import ENDPOINT, NoPropagation, tracer_provider

A_TRACE = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def test_a_process_whose_environment_names_no_endpoint_traces_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(ENDPOINT, raising=False)

    assert tracer_provider() is None


def test_a_process_sends_its_spans_as_the_service_its_environment_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ENDPOINT, "http://jaeger:4318")
    monkeypatch.setenv("OTEL_SERVICE_NAME", "bookings-api")

    provider = tracer_provider()

    assert provider is not None
    try:
        assert provider.resource.attributes["service.name"] == "bookings-api"
    finally:
        provider.shutdown()


def test_no_propagation_reads_no_trace_and_writes_none() -> None:
    """The context it reads is empty but usable: the spans after it start traces of their own."""
    read = NoPropagation().extract({"traceparent": A_TRACE, "baggage": "added.by=anyone"})
    in_hand = baggage.set_baggage(
        "added.by", "anyone", TraceContextTextMapPropagator().extract({"traceparent": A_TRACE})
    )
    written: dict[str, str] = {}
    NoPropagation().inject(written, in_hand)

    assert read == Context()
    assert written == {}
