"""Unit tests of the JSON log format and the logging configuration."""

import contextvars
import json
import logging
import os
import subprocess
import sys
from datetime import UTC, datetime
from types import TracebackType

import pytest
from opentelemetry import trace
from opentelemetry.sdk.environment_variables import OTEL_SERVICE_NAME
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceFlags

from holdfast.observability.logs import (
    CLIENT_ADDRESS,
    JsonFormatter,
    normalise_access_path,
)

IN_A_SPAN = SpanContext(
    trace_id=0x0AF7651916CD43DD8448EB211C80319C,
    span_id=0xB7AD6B7169203331,
    is_remote=False,
    trace_flags=TraceFlags(TraceFlags.SAMPLED),
)
WRITTEN_AT = datetime(2026, 12, 8, 9, 30, tzinfo=UTC)


def test_a_line_written_in_a_span_names_its_trace_and_span() -> None:
    record = _record("Job %s (%s) succeeded", "01a2", "bookings.charge_booking")

    with trace.use_span(NonRecordingSpan(IN_A_SPAN)):
        line = JsonFormatter("payments-worker").format(record)

    assert json.loads(line) == {
        "time": "2026-12-08T09:30:00+00:00",
        "level": "INFO",
        "logger": "holdfast.test",
        "message": "Job 01a2 (bookings.charge_booking) succeeded",
        "service": "payments-worker",
        "trace_id": "0af7651916cd43dd8448eb211c80319c",
        "span_id": "b7ad6b7169203331",
    }


def test_a_line_written_outside_any_trace_names_none() -> None:
    line = JsonFormatter().format(_record("The worker is running"))

    assert set(json.loads(line)) == {"time", "level", "logger", "message"}


def test_a_line_written_while_a_request_is_served_names_its_client() -> None:
    def written_for_a_request() -> str:
        CLIENT_ADDRESS.set("203.0.113.7")
        return JsonFormatter().format(_record("Login failed"))

    line = contextvars.copy_context().run(written_for_a_request)

    assert json.loads(line)["client"] == "203.0.113.7"


def test_an_exception_is_written_with_its_traceback_on_the_same_line() -> None:
    try:
        raise ValueError("The test failed this job.")
    except ValueError:
        record = _record("Job failed", exc_info=sys.exc_info())

    line = JsonFormatter().format(record)

    assert "\n" not in line
    assert json.loads(line)["exception"].endswith("ValueError: The test failed this job.")


@pytest.mark.parametrize(
    ("sent", "written"),
    [
        ("/%61uth/login", "/auth/login"),
        ("/auth%2Flogin", "/auth/login"),
        ("/users/ada@example.com", "/users/ada%40example.com"),
        ("/auth/verify-email;token=Zk3", "/auth/verify-email%3Btoken%3DZk3"),
        ("/auth/verify-email%3Ftoken=Zk3", "/auth/verify-email%3Ftoken%3DZk3"),
        ("/auth/verify-email?token=Zk3%2D", "/auth/verify-email?token=Zk3%2D"),
    ],
)
def test_an_access_line_names_the_path_the_api_read(sent: str, written: str) -> None:
    record = _record('%s - "%s %s HTTP/%s" %d', "203.0.113.7:50000", "GET", sent, "1.1", 404)

    assert normalise_access_path(record)

    assert record.getMessage() == f'203.0.113.7:50000 - "GET {written} HTTP/1.1" 404'


def test_a_process_writes_a_line_of_json_for_each_record_to_standard_output() -> None:
    """Runs in a subprocess, because configure_logging() replaces the handlers of the process."""
    script = (
        "import logging\n"
        "from holdfast.observability.logs import configure_logging\n"
        # Created before the configuration, like the logger of an imported module.
        "early = logging.getLogger('holdfast.messaging.jobs')\n"
        "configure_logging()\n"
        "early.info('Job 01a2 (expire_hold) succeeded')\n"
        # An access line in uvicorn's format.
        "logging.getLogger('uvicorn.access').info(\n"
        "    '%s - \"%s %s HTTP/%s\" %d',\n"
        "    '203.0.113.7:50000', 'POST', '/%61uth/login', '1.1', 401)\n"
        "logging.getLogger('holdfast.test').debug('Below INFO, so never written.')\n"
    )

    # S603 does not apply: the command is this interpreter and the script above.
    process = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        env={**os.environ, OTEL_SERVICE_NAME: "bookings-api"},
        capture_output=True,
        text=True,
        check=True,
    )

    written = [json.loads(line) for line in process.stdout.splitlines()]
    assert [(line["service"], line["logger"], line["message"]) for line in written] == [
        ("bookings-api", "holdfast.messaging.jobs", "Job 01a2 (expire_hold) succeeded"),
        (
            "bookings-api",
            "uvicorn.access",
            '203.0.113.7:50000 - "POST /auth/login HTTP/1.1" 401',
        ),
    ]
    assert process.stderr == ""


def _record(
    message: str,
    *args: object,
    exc_info: tuple[type[BaseException], BaseException, TracebackType]
    | tuple[None, None, None]
    | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord("holdfast.test", logging.INFO, __file__, 1, message, args, exc_info)
    record.created = WRITTEN_AT.timestamp()
    return record
