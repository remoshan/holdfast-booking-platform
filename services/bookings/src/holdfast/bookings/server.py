"""The API's process: uvicorn serving the application, with logs set up as every service's are.

Run it with `python -m holdfast.bookings.server`.
"""

import uvicorn

from holdfast.observability.logs import logging_config


def main() -> None:
    uvicorn.run(
        "holdfast.bookings.main:create_app",
        factory=True,
        # Every interface of its container; Compose publishes the port on this machine only.
        host="0.0.0.0",  # noqa: S104
        port=8000,
        # Applied by uvicorn in each process it starts, so that its records, each request's
        # access line among them, are lines of JSON like every other record.
        log_config=logging_config(),
        # Each request starts in a context of its own. Otherwise a request on a reused connection
        # can start in a copy of an earlier one's, and lines written outside its span would name
        # the earlier request's trace.
        reset_contextvars=True,
        # Naming the server tells an attacker which flaws to try first, and a client nothing.
        server_header=False,
    )


if __name__ == "__main__":
    main()
