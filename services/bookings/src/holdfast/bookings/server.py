"""Serves the API with uvicorn: `python -m holdfast.bookings.server`."""

import uvicorn

from holdfast.observability.logs import logging_config


def main() -> None:
    uvicorn.run(
        "holdfast.bookings.main:create_app",
        factory=True,
        # All interfaces of the container. Compose publishes the port only on the host's loopback,
        # and on staging not at all.
        host="0.0.0.0",  # noqa: S104
        port=8000,
        # uvicorn applies this in every process it starts, so that its own lines, including the
        # access log, are JSON like all others.
        log_config=logging_config(),
        # Runs each request in a fresh context. Otherwise a request on a reused connection could
        # inherit an earlier request's context, and its log lines outside the span would name the
        # wrong trace.
        reset_contextvars=True,
        # The Server header would only help an attacker choose which vulnerabilities to try.
        server_header=False,
    )


if __name__ == "__main__":
    main()
