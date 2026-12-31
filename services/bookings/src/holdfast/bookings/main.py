"""Builds the FastAPI application and manages its tracing, database engine and rate limiter."""

import asyncio
from collections.abc import AsyncIterator, MutableMapping
from contextlib import asynccontextmanager
from datetime import timedelta
from importlib import metadata
from typing import Any

from fastapi import FastAPI
from opentelemetry import propagate
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from holdfast.bookings.api import (
    auth,
    bookings,
    documentation,
    health,
    locations,
    memberships,
    organisations,
    resources,
    users,
)
from holdfast.bookings.api.body_limit import BodyLimitMiddleware
from holdfast.bookings.api.errors import PROBLEM_HANDLERS, PROBLEM_RESPONSES
from holdfast.bookings.api.log_context import LogContextMiddleware
from holdfast.bookings.api.security_headers import SecurityHeadersMiddleware
from holdfast.bookings.core.config import ApiSettings
from holdfast.bookings.core.rate_limits import RateLimiter
from holdfast.observability.tracing import NoOpPropagator, configure_tracing

# In bytes. The largest legitimate body, a location with a week of opening hours, is about a
# kilobyte. Without a limit, a client could make the API buffer gigabytes before validation.
MAX_BODY_SIZE = 16 * 1024
# How long a request waits to connect to the database, or for a free connection from the pool.
DATABASE_WAIT = timedelta(seconds=5)
# Upper bound on each SQL statement, including the time it waits for locks.
STATEMENT_TIMEOUT = timedelta(seconds=10)


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    settings = settings or ApiSettings()
    tracer_provider = configure_tracing()
    # Ignore incoming trace headers: an untrusted client could use them to disable sampling or to
    # inject tracestate that would propagate to every service.
    propagate.set_global_textmap(NoOpPropagator())

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_async_engine(
            str(settings.database_url),
            # Keeps SQLAlchemy from listing the bound values, such as password hashes, in its
            # errors, which reach the log. A logged traceback can still quote some of them: the
            # DETAIL line of a constraint violation contains values of the row.
            hide_parameters=True,
            # While the database is unavailable or slow, these limits make a request fail within
            # seconds with a 503 that the client can retry.
            pool_timeout=DATABASE_WAIT.total_seconds(),
            connect_args={
                "timeout": DATABASE_WAIT.total_seconds(),
                # For a server that stops responding. Longer than STATEMENT_TIMEOUT, so that
                # Postgres normally cancels a slow statement first.
                "command_timeout": (STATEMENT_TIMEOUT + DATABASE_WAIT).total_seconds(),
                "server_settings": {
                    "statement_timeout": f"{STATEMENT_TIMEOUT // timedelta(milliseconds=1)}ms"
                },
            },
        )
        app.state.engine = engine
        app.state.sessions = async_sessionmaker(engine)
        rate_limiter = RateLimiter(str(settings.redis_url), settings.jwt_secret.get_secret_value())
        app.state.rate_limiter = rate_limiter
        yield
        await rate_limiter.close()
        await engine.dispose()
        if tracer_provider is not None:
            # uvicorn re-raises the shutdown signal after stopping, which can end the process before
            # the provider's atexit flush, so flush here.
            await asyncio.to_thread(tracer_provider.force_flush)

    app = FastAPI(
        title="Holdfast",
        summary="A multi-tenant booking platform for shared workspaces.",
        version=metadata.version("holdfast-bookings"),
        lifespan=lifespan,
        exception_handlers=PROBLEM_HANDLERS,
        responses=PROBLEM_RESPONSES,
        # Each request gets one span, whose trace its jobs and messages continue. FastAPI's extra
        # spans, such as those for resolving dependencies, would only clutter the trace.
        telemetry={"operation_spans": False, "exclude": _is_health_check},
        # The documentation router serves /docs with its own content security policy. Redoc is off,
        # because it would load more third-party code.
        docs_url=None,
        redoc_url=None,
    )
    app.add_middleware(BodyLimitMiddleware, max_size=MAX_BODY_SIZE)
    # Added after the body limit, and so outside it, to cover the limit's 413 responses too.
    app.add_middleware(SecurityHeadersMiddleware)
    # Added last, so it is the outermost: every log line of a request names the client.
    app.add_middleware(LogContextMiddleware)
    app.state.settings = settings
    for router in (
        health.router,
        documentation.router,
        auth.router,
        users.router,
        organisations.router,
        memberships.router,
        locations.router,
        resources.router,
        bookings.router,
    ):
        app.include_router(router)
    return app


def _is_health_check(scope: MutableMapping[str, Any]) -> bool:
    """Return whether the request is a health check.

    Health checks are not traced, because their number would make the other traces hard to find.
    """
    return bool(scope.get("path") == "/health")
