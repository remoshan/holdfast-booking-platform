"""Configures logging for a service process: one JSON object per line on standard output.

A line logged in a span contains the trace id, so the lines of one request can be found across
all services, and its trace in Jaeger. The service name is read from the standard
OTEL_SERVICE_NAME variable, as it is for spans.
"""

import json
import logging
import logging.config
import os
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote

from opentelemetry import trace
from opentelemetry.sdk.environment_variables import OTEL_SERVICE_NAME

# The client address of the current request, for its log lines. The API sets it for each
# request. uvicorn runs each request in a fresh context (reset_contextvars), so the value
# cannot leak into another request.
CLIENT_ADDRESS: ContextVar[str] = ContextVar("client")


class JsonFormatter(logging.Formatter):
    """A formatter that writes a record as one line of JSON and omits fields without a value."""

    def __init__(self, service: str | None = None) -> None:
        super().__init__()
        self._service = service

    def format(self, record: logging.LogRecord) -> str:
        line = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        if self._service:
            line["service"] = self._service
        client = CLIENT_ADDRESS.get(None)
        if client is not None:
            line["client"] = client
        # A record is formatted synchronously, so the current span is the one it was logged in.
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            line["trace_id"] = trace.format_trace_id(span.trace_id)
            line["span_id"] = trace.format_span_id(span.span_id)
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line)


def normalise_access_path(record: logging.LogRecord) -> bool:
    """Normalise the percent-encoding of the path in a uvicorn access record.

    This is a logging filter that keeps every record. uvicorn logs the path as the client encoded
    it, so a login sent to /%61uth/login would not match staging's alerts on /auth. The @ of an
    email address is encoded as well, because staging redacts a path after its first percent sign.
    """
    match record.args:
        case (client, method, str(address), version, status):
            path, mark, query = address.partition("?")
            record.args = (client, method, quote(unquote(path)) + mark + query, version, status)
    return True


def logging_config() -> dict[str, Any]:
    """Return a dictConfig that writes every record of INFO and above to standard output as JSON.

    It replaces the root logger's handlers. It is a dictionary so that uvicorn can apply it in
    every process that it starts.
    """
    return {
        "version": 1,
        # Keeps the loggers that modules created at import.
        "disable_existing_loggers": False,
        "formatters": {"json": {"()": JsonFormatter, "service": os.environ.get(OTEL_SERVICE_NAME)}},
        "handlers": {
            "stdout": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "formatter": "json",
            }
        },
        "root": {"level": "INFO", "handlers": ["stdout"]},
        "loggers": {"uvicorn.access": {"filters": [normalise_access_path]}},
    }


def configure_logging() -> None:
    logging.config.dictConfig(logging_config())
