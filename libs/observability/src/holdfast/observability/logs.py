"""How a service process logs: one JSON object per line on standard output, each naming the trace
and span it was written in, so that the lines of a request's work, in every service, can be found
by its trace id, and the trace itself in Jaeger; and, in the API, the client whose request it was
written for.

The process names itself with the standard OTEL_SERVICE_NAME variable, as its spans do."""

import json
import logging
import logging.config
import os
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, unquote

from opentelemetry import trace

SERVICE = "OTEL_SERVICE_NAME"
CLIENT: ContextVar[str] = ContextVar("client")
"""The address of the client whose request is being served, which every line written meanwhile
names. The API sets it as each request starts; uvicorn runs each request in a context of its own,
so the value ends with its request."""


class JsonFormatter(logging.Formatter):
    """A record as one line of JSON: when, how severe, which logger, the message, the service, the
    client whose request it was written for, the trace and span it was written in, and the
    traceback of its exception, each of the last four if any."""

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
        client = CLIENT.get(None)
        if client is not None:
            line["client"] = client
        # Formatted where it was logged, so the span in hand is the one the record was written in.
        span = trace.get_current_span().get_span_context()
        if span.is_valid:
            line["trace_id"] = trace.format_trace_id(span.trace_id)
            line["span_id"] = trace.format_span_id(span.span_id)
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line)


def name_path_as_read(record: logging.LogRecord) -> bool:
    """A filter for uvicorn's access lines, which may show a path as its client encoded it. It
    writes the path that the API read instead, encoding all of it but letters, digits and _.-~/.
    So a login sent to /%61uth/login counts as one for staging's alerts, and an email address in a
    path has an encoded character, where staging cuts the path off (ADR-0025)."""
    match record.args:
        case (client, method, str(address), version, status):
            path, mark, query = address.partition("?")
            record.args = (client, method, quote(unquote(path)) + mark + query, version, status)
    return True


def logging_config() -> dict[str, Any]:
    """Every record of INFO and above, written to standard output as a line of JSON, in place of
    whatever handlers the process had: a configuration as `logging.config.dictConfig` takes it, so
    that uvicorn can apply it in every process it starts."""
    return {
        "version": 1,
        # The loggers that modules made as they were imported keep writing.
        "disable_existing_loggers": False,
        "formatters": {"json": {"()": JsonFormatter, "service": os.environ.get(SERVICE)}},
        "handlers": {
            "stdout": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "formatter": "json",
            }
        },
        "root": {"level": "INFO", "handlers": ["stdout"]},
        "loggers": {"uvicorn.access": {"filters": [name_path_as_read]}},
    }


def configure_logging() -> None:
    """Set up this process's logs as logging_config describes them."""
    logging.config.dictConfig(logging_config())
